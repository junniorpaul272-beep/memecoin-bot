"""Pump.fun alert scanner. ALERTS ONLY: no wallet, no keys, no trading.
Runs once per trigger. Standard library only."""
import csv, html, json, os, time, urllib.error, urllib.request
from datetime import datetime, timezone

# ---- filters (edit these) ----
MIN_MC = 3_000           # USD, below this it is usually already dumped
MAX_MC = 10_000          # USD
MIN_CHG_5M = -20         # skip coins falling harder than this
MIN_VOL_24H = 1_000      # USD
MIN_AGE, MAX_AGE = 3, 30 # minutes
MIN_BUYERS_5M = 10
MAX_TOP10 = 30.0         # % excluding pool / bonding curve
MAX_DEV = 5.0            # %
TOP_N = 10
MAX_CHECKS = 25          # safety checks per run
FOLLOW = (5, 15, 60)     # minutes after alert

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
            "dev": num(report["creatorBalance"]) / supply * 100,
            "mintable": bool(report["token"].get("mintAuthority")),
            "freezable": bool(report["token"].get("freezeAuthority")),
        }
    except (KeyError, TypeError):
        return None


def passes_safety(s):
    return bool(s) and s["top10"] <= MAX_TOP10 and s["dev"] <= MAX_DEV and not s["mintable"] and not s["freezable"]


def dex_info(mints):
    """mint -> {mc, x}. DexScreener takes up to 30 addresses per call."""
    out = {}
    for i in range(0, len(mints), 30):
        for pair in get(DS + ",".join(mints[i:i + 30])) or []:
            mint = (pair.get("baseToken") or {}).get("address")
            if not mint:
                continue
            row = out.setdefault(mint, {"mc": 0, "x": None, "liq": -1})
            liq = num((pair.get("liquidity") or {}).get("usd"))
            if liq > row["liq"]:
                row["liq"] = liq
                row["mc"] = num(pair.get("marketCap")) or num(pair.get("fdv"))
            for s in (pair.get("info") or {}).get("socials") or []:
                url = str(s.get("url", ""))
                if s.get("type") == "twitter" and url.startswith("https://"):
                    row["x"] = url
    return out


def cautions(c):
    w = []
    if c["chg5"] >= 80:
        w.append("🚀 Vertical move. Don't chase, wait for a pullback")
    if c["chg5"] <= -20:
        w.append("🩸 Falling hard. Wait for a base")
    if c["age"] < 6:
        w.append("🐣 Very fresh, can die in seconds")
    if c["top10"] > 20:
        w.append("🐳 Top holders are heavy")
    if c["dev"] > 0:
        w.append("👨‍🍳 Dev still holds supply")
    if not c.get("x"):
        w.append("🔇 No X listed here, check the Pump page")
    return w


def block(i, c):
    mint = c["mint"]
    warn = cautions(c)
    links = [f'<a href="https://pump.fun/coin/{mint}">Pump</a>',
             f'<a href="https://dexscreener.com/solana/{mint}">Chart</a>',
             f'<a href="https://x.com/search?q={mint}&amp;f=live">X search</a>']
    if c.get("x"):
        links.append(f'<a href="{html.escape(c["x"])}">Their X</a>')
    lines = [
        f'{"🔴" if len(warn) >= 2 else "🟡"} <b>{i}. {html.escape(c["name"][:30])}</b>',
        f'💰 MC ${c["mc"] / 1000:.1f}K  |  📊 Vol ${c["vol24"] / 1000:.1f}K  |  ⏱ {c["age"]:.0f}m',
        f'🟢 {c["buyers"]} buyers  🔻 {c["sellers"]} sellers  |  5m {c["chg5"]:+.0f}%',
        f'👥 Top10 {c["top10"]:.0f}%  |  Dev {c["dev"]:.1f}%',
        *warn,
        "🔗 " + "  •  ".join(links),
        f"<code>{mint}</code>",
    ]
    return "\n".join(lines)


def messages(coins):
    head = f"🔎 <b>Trench Scan</b>: {len(coins)} coin(s) passed\n"
    foot = ("\n🧠 <i>Passing filters is not a buy signal. Check bundlers and dev sells in the app. "
            "Verify the address. Size small.</i>")
    out, cur = [], head
    for i, c in enumerate(coins, 1):
        b = "\n" + block(i, c) + "\n"
        if len(cur) + len(b) + len(foot) > 3900:
            out.append(cur)
            cur = ""
        cur += b
    out.append(cur + foot)
    return out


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


def handle_commands(ctl, now):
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
            w.writerow(["time_utc", "mint", "event", "minutes_after", "mc", "change_pct"])
        w.writerow(row)


def follow_up(state, now):
    due = {m: t for m, t in state.items()
           if any((now - t["at"]) / 60 >= f and str(f) not in t["done"] for f in FOLLOW)}
    if not due:
        return
    info = dex_info(list(due))
    stamp = datetime.now(timezone.utc).isoformat(timespec="seconds")
    for mint, t in due.items():
        mins = (now - t["at"]) / 60
        mc = info.get(mint, {}).get("mc", 0)
        for f in FOLLOW:
            if mins >= f and str(f) not in t["done"]:
                if not mc and mins < f + 10:
                    continue  # retry next run
                chg = f"{(mc / t['mc'] - 1) * 100:.1f}" if mc else ""
                log([stamp, mint, f"check_{f}m", f"{mins:.0f}", f"{mc:.0f}" if mc else "no_data", chg])
                t["done"].append(str(f))


def main():
    now = time.time()
    try:
        with open(STATE) as f:
            state = json.load(f)
    except (OSError, ValueError):
        state = {}

    watch = state.pop("_watch", {})  # pool address -> creation time
    ctl = state.pop("_ctl", {})
    handle_commands(ctl, now)
    follow_up(state, now)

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
    found = {c["mint"]: c for c in seen.values() if c["mint"] not in state and passes_market(c)}

    ranked = sorted(found.values(), key=lambda c: (c["buyers"] - c["sellers"], c["vol24"]), reverse=True)
    good = []
    for c in ranked[:MAX_CHECKS]:
        s = safety(get(RC.format(c["mint"]), tries=1) or {}, c["pool"])
        if any(g["name"].lower() == c["name"].lower() for g in good):
            continue  # copycat ticker: keep only the strongest
        if not passes_safety(s):
            print("rejected", c["mint"][:6], s or "unverified")
        else:
            good.append({**c, **s})
        if len(good) == TOP_N:
            break
        time.sleep(1)

    print(f"sources ok {got}/{len(urls)} | market pass {len(found)} | safety pass {len(good)}")

    if good:
        info = dex_info([c["mint"] for c in good])
        for c in good:
            c["x"] = info.get(c["mint"], {}).get("x")
        muted = is_quiet(ctl, now)
        if muted or all([send(m) for m in messages(good)]):
            stamp = datetime.now(timezone.utc).isoformat(timespec="seconds")
            for c in good:
                state[c["mint"]] = {"at": now, "mc": c["mc"], "done": []}
                log([stamp, c["mint"], "alert_muted" if muted else "alert", "0", f"{c['mc']:.0f}", ""])

    state = {m: t for m, t in state.items() if now - t["at"] < 86_400}
    state["_watch"] = watch
    state["_ctl"] = ctl
    with open(STATE, "w") as f:
        json.dump(state, f)

    if got == 0:
        raise SystemExit("no data source reachable")


if __name__ == "__main__":
    main()
