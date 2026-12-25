"""Pump.fun mini agency. PAPER CALLS AND ALERTS ONLY: no wallet, no keys, no trading.
Scout finds coins, Risk rates them, Planner sets the entry, Tracker follows every
call, Reviewer grades it after an hour. Plain rules, no AI. Standard library only."""
import csv, difflib, html, json, os, time, urllib.error, urllib.parse, urllib.request
from datetime import datetime, timezone

# ---- Scout filters (edit these) ----
MIN_MC = 2_000           # USD
MAX_MC = 10_000          # USD
MIN_CHG_5M = -20         # skip coins falling harder than this
MIN_VOL_24H = 3_000      # USD; lower-volume coins stay watched until they reach it
MIN_HOLDERS = 10
MIN_AGE, MAX_AGE = 3, 30 # minutes
MIN_BUYERS_5M = 10
MAX_TOP10 = 30.0         # % excluding pool / bonding curve
MAX_DEV = 5.0            # %
MAX_CHECKS = 15          # safety checks per run
MAX_NEW = 3              # new calls per run
MAX_OPEN = 8             # coins watched or held at once

# ---- Planner / Tracker rules ----
PULLBACK = 0.15          # wait for this dip from the high
BOUNCE = 0.08            # then this turn up, with more buys than sells
INVALID = 0.60           # drop the idea below this share of the call MC
WAIT_MIN = 20            # give up on an entry after this
PENALTY = 1.10           # paper entry is 10% worse than seen
FEES = 0.034             # rough round-trip fees
STOP, HALF_AT, TRAIL = 0.30, 0.50, 0.30
HOLD_MIN, REVIEW_MIN = 30, 60

STATE, LOG = "state.json", "log.csv"
GT = "https://api.geckoterminal.com/api/v2/networks/solana"
DS = "https://api.dexscreener.com/tokens/v1/solana/"
RC = "https://api.rugcheck.xyz/v1/tokens/{}/report"


_last_gt = 0.0


def get(url, tries=2):
    global _last_gt
    for i in range(tries):
        if "geckoterminal" in url:  # keyless limit is about 10 calls a minute
            time.sleep(max(0, 7 - (time.time() - _last_gt)))
            _last_gt = time.time()
        try:
            req = urllib.request.Request(url, headers={"Accept": "application/json", "User-Agent": "alert-scanner/1.0"})
            with urllib.request.urlopen(req, timeout=15) as r:
                return json.load(r)
        except (urllib.error.URLError, TimeoutError, ValueError) as e:
            print("fetch failed:", e, "|", url.split("?")[0].split("/bot")[0][:90])
            if i + 1 < tries:
                time.sleep(20 if getattr(e, "code", 0) == 429 else 3)
    return None


def num(x):
    try:
        return float(x)
    except (TypeError, ValueError):
        return 0.0


def parse_pool(p, now):
    try:
        a, rel = p["attributes"], p["relationships"]
        mint = rel["base_token"]["data"]["id"].split("_", 1)[1]
        dex = rel["dex"]["data"]["id"]
        born = datetime.fromisoformat(a["pool_created_at"].replace("Z", "+00:00")).timestamp()
        tx = a["transactions"]["m5"]
        return {
            "mint": mint, "dex": dex, "pool": a["address"],
            "name": a["name"].split(" / ")[0],
            "mc": num(a.get("market_cap_usd")) or num(a.get("fdv_usd")),
            "vol24": num(a["volume_usd"].get("h24")),
            "age": (now - born) / 60,
            "buyers": int(num(tx.get("buyers"))), "sellers": int(num(tx.get("sellers"))),
            "chg5": num(a["price_change_percentage"].get("m5")),
        }
    except (KeyError, TypeError, ValueError, IndexError):
        return None


def passes_market(c):
    return (
        (c["dex"] in ("pump-fun", "pumpswap") or c["mint"].endswith("pump"))
        and MIN_MC <= c["mc"] <= MAX_MC
        and c["chg5"] > MIN_CHG_5M
        and c["vol24"] >= MIN_VOL_24H
        and MIN_AGE <= c["age"] <= MAX_AGE
        and c["buyers"] >= MIN_BUYERS_5M
        and c["buyers"] > c["sellers"]
    )


def funnel(coins):
    """How many coins survive each filter in turn, to show what is blocking."""
    steps = [("pump", lambda c: c["dex"] in ("pump-fun", "pumpswap") or c["mint"].endswith("pump")),
             (f"age{MIN_AGE}-{MAX_AGE}m", lambda c: MIN_AGE <= c["age"] <= MAX_AGE),
             ("mc", lambda c: MIN_MC <= c["mc"] <= MAX_MC),
             ("notfalling", lambda c: c["chg5"] > MIN_CHG_5M),
             ("vol", lambda c: c["vol24"] >= MIN_VOL_24H),
             ("buyers", lambda c: c["buyers"] >= MIN_BUYERS_5M and c["buyers"] > c["sellers"])]
    left, parts = list(coins), [f"seen {len(coins)}"]
    for name, ok in steps:
        left = [c for c in left if ok(c)]
        parts.append(f"{name} {len(left)}")
    return " > ".join(parts)


def safety(report, pool):
    """Return dict of top10/dev %, or None if it cannot be verified."""
    try:
        supply = num(report["token"]["supply"])
        holders = report["topHolders"]
        if supply <= 0 or not holders:
            return None
        skip = {pool}
        for addr, info in (report.get("knownAccounts") or {}).items():
            if (info or {}).get("type") == "AMM":
                skip.add(addr)
        for m in report.get("markets") or []:
            skip.add(m.get("pubkey"))
        pcts = sorted((num(h.get("pct")) for h in holders
                       if h.get("owner") not in skip and h.get("address") not in skip), reverse=True)
        if report.get("creatorBalance") is None:
            return None
        return {
            "top10": sum(pcts[:10]),
            "holders": int(num(report.get("totalHolders")) or len(pcts)),
            "dev": num(report["creatorBalance"]) / supply * 100,
            "mintable": bool(report["token"].get("mintAuthority")),
            "freezable": bool(report["token"].get("freezeAuthority")),
        }
    except (KeyError, TypeError):
        return None


def passes_safety(s):
    return bool(s) and s["holders"] >= MIN_HOLDERS and s["top10"] <= MAX_TOP10 and s["dev"] <= MAX_DEV and not s["mintable"] and not s["freezable"]


def dex_info(mints):
    """mint -> {mc, x}. DexScreener takes up to 30 addresses per call."""
    out = {}
    for i in range(0, len(mints), 30):
        for pair in get(DS + ",".join(mints[i:i + 30])) or []:
            mint = (pair.get("baseToken") or {}).get("address")
            if not mint:
                continue
            row = out.setdefault(mint, {"mc": 0, "x": None, "liq": -1, "buys": 0, "sells": 0})
            liq = num((pair.get("liquidity") or {}).get("usd"))
            if liq > row["liq"]:
                row["liq"] = liq
                row["mc"] = num(pair.get("marketCap")) or num(pair.get("fdv"))
                m5 = (pair.get("txns") or {}).get("m5") or {}
                row["buys"], row["sells"] = num(m5.get("buys")), num(m5.get("sells"))
            for s in (pair.get("info") or {}).get("socials") or []:
                url = str(s.get("url", ""))
                if s.get("type") == "twitter" and url.startswith("https://"):
                    row["x"] = url
    return out


SEARCH = "https://api.dexscreener.com/latest/dex/search?q="
ORIGINAL_MC = 20_000     # an older coin this big with the same name is "the original"


def norm(name):
    return "".join(ch for ch in name.lower() if ch.isalnum())


def lookalike(name, names):
    """An earlier call whose name is nearly the same, or contains it."""
    n = norm(name)
    for old in names:
        if len(n) >= 4 and len(old) >= 4 and (n in old or old in n
                                              or difflib.SequenceMatcher(None, n, old).ratio() >= 0.8):
            return old
    return None


def copy_check(c, now):
    """Return (skip, note) based on older Solana coins using the same name."""
    data = get(SEARCH + urllib.parse.quote(c["name"]), tries=1)
    if not isinstance(data, dict):
        return False, "copy check unavailable"
    born, note = (now - c["age"] * 60) * 1000, None
    for pair in data.get("pairs") or []:
        base = pair.get("baseToken") or {}
        if pair.get("chainId") != "solana" or base.get("address") == c["mint"]:
            continue
        if norm(c["name"]) not in (norm(str(base.get("name", ""))), norm(str(base.get("symbol", "")))):
            continue
        made = num(pair.get("pairCreatedAt"))
        if made and made < born - 300_000:
            if (num(pair.get("marketCap")) or num(pair.get("fdv"))) >= ORIGINAL_MC:
                return True, "copy of a bigger, older coin"
            note = "name used before"
    return False, note


def k(mc):
    return f"${mc / 1000:.1f}K"


def risk(c):
    """Risk agent. Nothing here is ever low risk."""
    checks = [
        (c["mc"] < 3000, "tiny market cap", 1),
        (c["age"] < 6, "very fresh", 1),
        (c["chg5"] >= 80, "vertical move", 2),
        (c["chg5"] < 0, "already slipping", 1),
        (c["top10"] > 20, "heavy top holders", 1),
        (c["top10"] < 5, "early buyers may have left", 1),
        (c["dev"] > 0, "dev still holds", 1),
        (c["buyers"] < c["sellers"] * 1.3, "weak buyer lead", 1),
        (not c.get("x"), "no X listed here", 1),
        (bool(c.get("copy")), c.get("copy"), 2),
    ]
    hits = [(why, pts) for flag, why, pts in checks if flag]
    score = sum(p for _, p in hits)
    label = "⚠️ High" if score <= 2 else "🔥 Very high" if score <= 4 else "☠️ Extreme"
    return label, ", ".join(w for w, _ in hits) or "normal trench risk"


def links(mint, x=None):
    out = [f'<a href="https://pump.fun/coin/{mint}">Pump</a>',
           f'<a href="https://dexscreener.com/solana/{mint}">Chart</a>',
           f'<a href="https://x.com/search?q={mint}&amp;f=live">X search</a>']
    if x:
        out.append(f'<a href="{html.escape(x)}">Their X</a>')
    return "🔗 " + "  •  ".join(out)


def call_card(c):
    """Planner: say what it wants to see before any entry."""
    label, why = risk(c)
    return "\n".join([
        f'🕵️ <b>NEW CALL: {html.escape(c["name"][:30])}</b>  (not a buy yet)',
        f'💰 MC {k(c["mc"])}  |  ⏱ {c["age"]:.0f}m  |  5m {c["chg5"]:+.0f}%',
        f'🟢 {c["buyers"]} buyers  🔻 {c["sellers"]} sellers  |  👥 {c["holders"]} holders, Top10 {c["top10"]:.0f}%',
        f"{label}: {why}",
        f'🎯 Waiting for: dip to about {k(c["mc"] * (1 - PULLBACK))} or lower, then +{BOUNCE:.0%} off the low with more buys than sells',
        f'❌ Dropped if it falls under {k(c["mc"] * INVALID)}',
        links(c["mint"], c.get("x")),
        f'<code>{c["mint"]}</code>',
    ])


def new_call(c, now):
    mc = c["mc"]
    return {"name": c["name"][:30], "at": now, "mc0": mc, "last": mc, "status": "watch",
            "high": mc, "pull": None, "top": mc, "low": mc,
            "min": mc, "min_t": 0, "best": [0, mc, 0, mc, 0]}  # gain, in, min, out, min


def track(t, mc, buys, sells, now):
    """Tracker: update one call with a fresh price. Returns alert text or None."""
    mins = (now - t["at"]) / 60
    name = html.escape(t["name"])
    t["last"], t["top"], t["low"] = mc, max(t["top"], mc), min(t["low"], mc)
    if mc < t["min"]:
        t["min"], t["min_t"] = mc, mins
    if mc / t["min"] - 1 > t["best"][0]:
        t["best"] = [mc / t["min"] - 1, t["min"], t["min_t"], mc, mins]

    if t["status"] == "watch":
        if mc < t["mc0"] * INVALID:
            t["status"] = "dropped"
            return f"❌ <b>{name}</b> dropped at {k(mc)} before any entry. Leave it."
        if mins > WAIT_MIN:
            t["status"] = "no_entry"
            return None
        if mc > t["high"]:
            t["high"], t["pull"] = mc, None
        elif t["pull"] and mc >= t["pull"] * (1 + BOUNCE) and buys > sells:
            t.update(status="in", entry=mc * PENALTY, entry_at=now, peak=mc, half=None)
            return (f"✅ <b>ENTRY setup: {name}</b> at {k(mc)}\n"
                    f"Paper entry {k(t['entry'])} | stop {k(t['entry'] * (1 - STOP))} | half at {k(t['entry'] * (1 + HALF_AT))}\n"
                    "⚠️ Check bundlers and dev sells before copying it.")
        elif mc <= t["high"] * (1 - PULLBACK):
            t["pull"] = min(t["pull"] or mc, mc)
        return None

    if t["status"] != "in":
        return None
    entry = t["entry"]
    t["peak"] = max(t["peak"], mc)
    if not t["half"] and mc >= entry * (1 + HALF_AT):
        t["half"] = mc
        return f"💰 <b>TAKE HALF: {name}</b> at {k(mc)}. Stop on the rest moves to {k(entry)}."
    why = None
    if mc <= (entry if t["half"] else entry * (1 - STOP)):
        why = "stop hit"
    elif t["half"] and mc <= t["peak"] * (1 - TRAIL):
        why = f"fell {TRAIL:.0%} from its peak"
    elif (now - t["entry_at"]) / 60 >= HOLD_MIN:
        why = "time is up"
    if why:
        return close(t, mc, why)
    return None


def close(t, mc, why):
    move = mc / t["entry"] - 1
    if t["half"]:
        move = 0.5 * (t["half"] / t["entry"] - 1) + 0.5 * move
    t["status"], t["result"] = "closed", move - FEES
    icon = "🟢" if t["result"] > 0 else "🔴"
    return f"{icon} <b>EXIT: {html.escape(t['name'])}</b> at {k(mc)} ({why}). Paper result {t['result']:+.0%} after fees."


def scorecard(results):
    """Reviewer's running totals."""
    if not results:
        return "📒 No finished calls yet."
    trades = [r["result"] for r in results if r["result"] is not None]
    ran = sum(r["ran"] >= 0.5 for r in results)
    lines = [f"📒 <b>Scorecard</b> (last {len(results)} calls)",
             f"🚀 Ran +50% or more after the call: {ran}",
             f"🎯 Paper entries: {len(trades)}"]
    if trades:
        lines += [f"✅ Winners: {sum(t > 0 for t in trades)}/{len(trades)}",
                  f"📊 Average: {sum(trades) / len(trades):+.0%}  |  $1 per entry: ${sum(trades):+.2f}"]
    if len(trades) < 50:
        lines.append("⏳ Fewer than 50 entries: too early to trust it.")
    return "\n".join(lines)


def review(t):
    ran = t["top"] / t["mc0"] - 1
    gain, lo, lo_t, hi, hi_t = t["best"]
    lines = [f"🧾 <b>Review: {html.escape(t['name'])}</b>",
             f"Called {k(t['mc0'])} | high {k(t['top'])} ({ran:+.0%}) | low {k(t['low'])} | now {k(t['last'])}"]
    if gain > 0.05:
        lines.append(f"🔭 Hindsight: in {k(lo)} at {lo_t:.0f}m, out {k(hi)} at {hi_t:.0f}m ({gain:+.0%})")
    else:
        lines.append("🔭 Hindsight: there was no good entry. Skipping was right.")
    if t.get("result") is None:
        lines.append("🤷 No entry taken" + (" (it ran without pulling back)" if ran >= 0.5 else ""))
    else:
        lines.append(f"📝 Our paper result: {t['result']:+.0%}")
    return "\n".join(lines), {"ran": ran, "result": t.get("result")}


def pack(blocks):
    """Join alerts into as few Telegram messages as possible."""
    out, cur = [], ""
    for b in blocks:
        if cur and len(cur) + len(b) > 3500:
            out.append(cur)
            cur = ""
        cur += ("\n\n" if cur else "") + b
    return out + ([cur] if cur else [])


def send(text):
    token, chat = os.environ["TELEGRAM_TOKEN"], os.environ["TELEGRAM_CHAT_ID"]
    data = json.dumps({"chat_id": chat, "text": text, "parse_mode": "HTML",
                       "disable_web_page_preview": True}).encode()
    req = urllib.request.Request(f"https://api.telegram.org/bot{token}/sendMessage", data=data,
                                 headers={"Content-Type": "application/json"})
    try:
        urllib.request.urlopen(req, timeout=15).close()
        return True
    except urllib.error.URLError as e:
        print("telegram failed:", getattr(e, "code", ""), getattr(e, "reason", ""))
        return False


def quiet_status(until, now):
    if until == -1:
        return "🔕 Quiet until you send /resume"
    if until > now:
        return f"🔕 Quiet for about {max(1, round((until - now) / 60))} more min"
    return "🔔 Alerts are on"


def handle_commands(ctl, now, calls, results):
    """Read Telegram commands sent since the last run. Only your chat is obeyed."""
    token, chat = os.environ.get("TELEGRAM_TOKEN"), str(os.environ.get("TELEGRAM_CHAT_ID"))
    data = get(f"https://api.telegram.org/bot{token}/getUpdates?offset={ctl.get('offset', 0)}&timeout=0", tries=1)
    reply = None
    for u in (data.get("result", []) if isinstance(data, dict) else []):
        ctl["offset"] = u["update_id"] + 1
        msg = u.get("message") or u.get("channel_post") or {}
        words = str(msg.get("text", "")).lower().split()
        if str((msg.get("chat") or {}).get("id")) != chat or not words:
            continue
        cmd = words[0].split("@")[0]
        sent = msg.get("date", now)  # timed from when you sent it
        if cmd == "/quiet":
            arg = "".join(words[1:])
            unit = {"m": 60, "h": 3600, "d": 86400}.get(arg[-1:])
            if not arg:
                ctl["quiet_until"] = -1
            elif unit and arg[:-1].isdecimal() and 0 < int(arg[:-1]) <= 999:
                ctl["quiet_until"] = sent + int(arg[:-1]) * unit
            else:
                reply = "⚠️ Use /quiet, /quiet 30m, /quiet 2h or /quiet 1d"
                continue
            reply = quiet_status(ctl["quiet_until"], now)
        elif cmd in ("/resume", "/cancel"):
            ctl["quiet_until"] = 0
            reply = "🔔 Alerts are back on"
        elif cmd == "/report":
            reply = scorecard(results)
        elif cmd == "/open":
            rows = [f"• {html.escape(t['name'])}: {t['status']} | called {k(t['mc0'])}, now {k(t['last'])}"
                    for t in calls.values() if t["status"] in ("watch", "in")]
            reply = "👀 <b>Open calls</b>\n" + "\n".join(rows) if rows else "👀 Nothing open right now."
        elif cmd == "/status":
            reply = quiet_status(ctl.get("quiet_until", 0), now)
    if reply:
        send(reply)


def is_quiet(ctl, now):
    until = ctl.get("quiet_until", 0)
    return until == -1 or until > now


def log(row):
    new = not os.path.exists(LOG)
    with open(LOG, "a", newline="") as f:
        w = csv.writer(f)
        if new:
            w.writerow(["time_utc", "mint", "event", "minutes_after", "mc", "pct", "details"])
        w.writerow(row)


def stamp():
    return datetime.now(timezone.utc).isoformat(timespec="seconds")


def follow_calls(calls, results, now):
    """Run the Tracker on every call, then the Reviewer on finished ones."""
    if not calls:
        return []
    info = dex_info(list(calls))
    alerts = []
    for mint, t in list(calls.items()):
        d = info.get(mint) or {}
        mins = (now - t["at"]) / 60
        if d.get("mc"):
            note = track(t, d["mc"], d["buys"], d["sells"], now)
            if note:
                alerts.append(note + "\n" + links(mint))
                log([stamp(), mint, t["status"], f"{mins:.0f}", f"{d['mc']:.0f}",
                     f"{t['result'] * 100:.1f}" if t.get("result") is not None else ""])
        if mins >= REVIEW_MIN:
            if t["status"] == "in":  # price feed went missing
                alerts.append(close(t, t["last"], "no fresh data, last known price"))
            text, row = review(t)
            results.append(row)
            alerts.append(text)
            details = {"name": t["name"], "mc0": t["mc0"], "high": t["top"], "low": t["low"], "status": t["status"],
                       "result": t.get("result"), "best": t["best"], **t.get("info", {})}
            log([stamp(), mint, "review", f"{mins:.0f}", f"{t['last']:.0f}", f"{row['ran'] * 100:.1f}", json.dumps(details)])
            del calls[mint]
    return alerts


def main():
    now = time.time()
    try:
        with open(STATE) as f:
            state = json.load(f)
    except (OSError, ValueError):
        state = {}

    watch = state.get("_watch", {})  # pool address -> creation time
    ctl = state.get("_ctl", {})
    calls = state.get("_calls", {})
    results = state.get("_results", [])
    done = state.get("_seen", {})  # every coin ever called, never flagged again
    past = state.get("_names", [])
    handle_commands(ctl, now, calls, results)
    alerts = follow_calls(calls, results, now)
    del results[:-3000]

    urls = [f"{GT}/new_pools?page={p}" for p in (1, 2)]
    seen, got = {}, 0
    # Newest coins are too young to pass, so remember them and re-check once old enough.
    ripe = [a for a, born in watch.items() if MIN_AGE <= (now - born) / 60 <= MAX_AGE]
    ripe.sort(key=lambda a: watch[a], reverse=True)
    for i in range(0, min(len(ripe), 90), 30):
        data = get(f"{GT}/pools/multi/" + ",".join(ripe[i:i + 30]))
        for p in (data or {}).get("data", []):
            c = parse_pool(p, now)
            if c:
                seen[c["pool"]] = c

    for u in urls:
        data = get(u)
        if not data:
            continue
        got += 1
        for p in data.get("data", []):
            c = parse_pool(p, now)
            if c:
                seen.setdefault(c["pool"], c)

    print("ripe to re-check:", len(ripe))
    for c in seen.values():
        born = now - c["age"] * 60
        if c["mint"].endswith("pump") or c["dex"] in ("pump-fun", "pumpswap"):
            watch[c["pool"]] = born
    watch = dict(sorted(((a, t) for a, t in watch.items() if (now - t) / 60 <= MAX_AGE),
                        key=lambda kv: kv[1], reverse=True)[:600])

    print(funnel(list(seen.values())), "| watching", len(watch))
    found = {c["mint"]: c for c in seen.values() if c["mint"] not in done and passes_market(c)}

    ranked = sorted(found.values(), key=lambda c: (c["buyers"] - c["sellers"], c["vol24"]), reverse=True)
    live = [t for t in calls.values() if t["status"] in ("watch", "in")]
    room = max(0, min(MAX_NEW, MAX_OPEN - len(live)))
    names = set(past)
    good = []
    for c in ranked[:MAX_CHECKS]:
        if len(good) >= room:
            break
        key = norm(c["name"]) or c["mint"]
        if key in names:
            continue  # same name already called
        skip, note = copy_check(c, now)
        if skip:
            print("copycat", c["mint"][:6], note)
            continue
        sf = safety(get(RC.format(c["mint"]), tries=1) or {}, c["pool"])
        if not passes_safety(sf):
            print("rejected", c["mint"][:6], sf or "unverified")
        else:
            like = lookalike(c["name"], names)
            good.append({**c, **sf, "copy": note or ("looks like an earlier call" if like else None)})
            names.add(key)
        time.sleep(1)

    print(f"sources ok {got}/{len(urls)} | market pass {len(found)} | new calls {len(good)} | open {len(live)}")

    if good:
        info = dex_info([c["mint"] for c in good])
        for c in good:
            c["x"] = info.get(c["mint"], {}).get("x")
            alerts.append(call_card(c))
            calls[c["mint"]] = new_call(c, now)
            # snapshot of what we knew at call time, for next week's review
            calls[c["mint"]]["info"] = {key: (round(c[key], 2) if isinstance(c[key], float) else c[key]) for key in
                                        ("vol24", "age", "buyers", "sellers", "chg5", "top10", "dev", "holders", "copy")}
            calls[c["mint"]]["info"].update(risk=risk(c)[0], x=bool(c.get("x")))
            past.append(norm(c["name"]) or c["mint"])
            done[c["mint"]] = now
            log([stamp(), c["mint"], "call", "0", f"{c['mc']:.0f}", "", c["name"]])

    if alerts and not is_quiet(ctl, now):
        for m in pack(alerts):
            send(m)

    state = {"_watch": watch, "_ctl": ctl, "_calls": calls, "_results": results, "_seen": done, "_names": past}
    with open(STATE, "w") as f:
        json.dump(state, f)

    if got == 0:
        raise SystemExit("no data source reachable")


if __name__ == "__main__":
    main()
