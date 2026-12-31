"""Pump.fun mini agency. PAPER CALLS AND ALERTS ONLY: no wallet, no keys, no trading.
Scout finds coins, Risk rates them, Planner sets the entry, Tracker follows every
call, Reviewer grades it later. Three levels. Plain rules, no AI. Standard library only."""
import contextlib, csv, difflib, html, http.client, io, json, os, sys, time, urllib.error, urllib.parse, urllib.request
from datetime import datetime, timezone

import traders

# ---- Levels (edit these). Age, wait, hold and review are in minutes, money in USD ----
LEVELS = {
    1: dict(tag="🔴 L1 TRENCHES",
            mc=(2_000, 10_000), age=(3, 30), vol=3_000, holders=10, buyers=10, liq=0,
            new=2, open=6,
            pullback=0.15, bounce=0.08, invalid=0.60, wait=20, penalty=1.10,
            stop=0.30, half=0.50, trail=0.30, hold=30, review=60),
    2: dict(tag="🟡 L2 INTERMEDIATE",
            mc=(10_000, 100_000), age=(10, 1_440), vol=15_000, holders=100, buyers=20, liq=5_000,
            new=1, open=5,
            pullback=0.12, bounce=0.06, invalid=0.70, wait=60, penalty=1.04,
            stop=0.20, half=0.35, trail=0.20, hold=180, review=250),
    3: dict(tag="🟢 L3 LOWER RISK (not safe)",
            mc=(100_000, 3_000_000), age=(360, 10 ** 9), vol=100_000, holders=500, buyers=10, liq=30_000,
            new=1, open=5,
            pullback=0.08, bounce=0.04, invalid=0.80, wait=240, penalty=1.02,
            stop=0.12, half=0.20, trail=0.12, hold=720, review=1_440),
}
MIN_CHG_5M = -20         # skip coins falling harder than this
MAX_TOP10 = 30.0         # % excluding pool / bonding curve
MAX_DEV = 5.0            # %
SERIAL_MIN = 5           # skip devs with this many earlier coins...
SERIAL_DEAD = 0.8        # ...if this share of them is now under DEAD_MC
DEAD_MC = 5_000
MIN_LP_LOCKED = 50.0     # % for L2 and L3, only when the figure is available
MAX_CHECKS = 8           # safety checks per level per run
FEES = 0.034             # rough round-trip fees
NEW_MAX_AGE = LEVELS[1]["age"][1]  # how long new coins stay on the watchlist

STATE, LOG = "state.json", "log.csv"
GT = "https://api.geckoterminal.com/api/v2/networks/solana"
DS = "https://api.dexscreener.com/tokens/v1/solana/"
RC = "https://api.rugcheck.xyz/v1/tokens/{}/report"


_last_gt = 0.0

# ---- Solana Tracker (optional). Free plan: 2,500 requests a month, so be stingy ----
ST_URL = "https://data.solanatracker.io/tokens/{}"
ST_DAY, ST_MONTH = 60, 2_300          # our own caps, kept under the plan's limit
ST_CACHE_HOURS = 6                    # never ask about the same coin twice within this
ST_LIMITS = {"bundlers": 20, "snipers": 20, "insiders": 10}   # max % of supply
TRACKER = {}                          # usage and cache, saved in state.json


def st_fetch(mint, key):
    req = urllib.request.Request(ST_URL.format(mint), headers={"x-api-key": key, "Accept": "application/json",
                                                               "User-Agent": "alert-scanner/1.0"})
    with urllib.request.urlopen(req, timeout=10) as r:
        return json.load(r)


def bundle_check(mint, now=None):
    """Bundler / sniper / insider share, or None if unavailable. Never raises."""
    key = os.environ.get("SOLANATRACKER_KEY")
    if not key:
        return None
    try:
        now = now or time.time()
        day = datetime.fromtimestamp(now, timezone.utc).strftime("%Y-%m-%d")
        if TRACKER.get("day") != day:
            TRACKER.update(day=day, used_day=0)
        if TRACKER.get("month") != day[:7]:
            TRACKER.update(month=day[:7], used_month=0)
        cache = TRACKER.setdefault("cache", {})
        for m in [m for m, v in cache.items() if now - v["at"] > ST_CACHE_HOURS * 3600]:
            del cache[m]
        if mint in cache:
            return cache[mint]["data"]
        if (now < TRACKER.get("pause", 0) or TRACKER["used_day"] >= ST_DAY
                or TRACKER["used_month"] >= ST_MONTH):
            return None
        TRACKER["used_day"] += 1          # counted even if it fails
        TRACKER["used_month"] += 1
        time.sleep(0.4)
        risk_data = (st_fetch(mint, key) or {}).get("risk") or {}
        data = {}
        for name in ST_LIMITS:
            pct = (risk_data.get(name) or {}).get("totalPercentage")
            if pct is not None:
                data[name] = round(num(pct), 1)
        if risk_data.get("rugged"):
            data["rugged"] = True
        data = data or None
        cache[mint] = {"at": now, "data": data}
        return data
    except Exception as e:                # a failed request must not fail the run
        code = getattr(e, "code", 0)
        if code in (401, 403, 429):       # bad key or out of requests: stop asking for a while
            TRACKER["pause"] = now + 6 * 3600
        print("tracker unavailable:", type(e).__name__, code or "")
        return None


def bundle_fail(data):
    """Reason to skip, or None. No data is never a reason to skip."""
    if not data:
        return None
    if data.get("rugged"):
        return "flagged as rugged"
    over = [f"{n} {data[n]:.0f}%" for n, limit in ST_LIMITS.items() if data.get(n, 0) > limit]
    return ", ".join(over) or None


def bundle_line(data):
    if not os.environ.get("SOLANATRACKER_KEY"):
        return []
    shown = [f"{n.capitalize()} {data[n]:.0f}%" for n in ST_LIMITS if data and n in data]
    return ["🧩 " + "  •  ".join(shown)] if shown else ["🧩 Bundle check unavailable, check in the app"]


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
        except (OSError, http.client.HTTPException, ValueError) as e:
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
            "buys": int(num(tx.get("buys"))), "sells": int(num(tx.get("sells"))),
            "chg5": num(a["price_change_percentage"].get("m5")),
            "chg1h": num(a["price_change_percentage"].get("h1")),
            "liq": num(a.get("reserve_in_usd")),
        }
    except (KeyError, TypeError, ValueError, IndexError):
        return None


def market_steps(lvl):
    r = LEVELS[lvl]
    steps = [("pump", lambda c: c["dex"] in ("pump-fun", "pumpswap") or c["mint"].endswith("pump")),
             ("age", lambda c: r["age"][0] <= c["age"] <= r["age"][1]),
             ("mc", lambda c: r["mc"][0] <= c["mc"] <= r["mc"][1]),
             ("notfalling", lambda c: c["chg5"] > MIN_CHG_5M and (lvl < 3 or c["chg1h"] > MIN_CHG_5M)),
             ("vol", lambda c: c["vol24"] >= r["vol"]),
             ("liq", lambda c: c["liq"] >= r["liq"]),
             ("buyers", lambda c: c["buyers"] >= r["buyers"] and c["buyers"] > c["sellers"])]
    return steps


def passes_market(c, lvl):
    return all(ok(c) for _, ok in market_steps(lvl))


def funnel(coins, lvl):
    """How many coins survive each filter in turn, to show what is blocking."""
    left, parts = list(coins), [f"L{lvl}: seen {len(coins)}"]
    for name, ok in market_steps(lvl):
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
            skip.update(m.get(key) for key in ("pubkey", "liquidityAAccount", "liquidityBAccount") if m.get(key))
        pcts = sorted((num(h.get("pct")) for h in holders
                       if h.get("owner") not in skip and h.get("address") not in skip), reverse=True)
        if report.get("creatorBalance") is None:
            return None
        return {
            "top10": sum(pcts[:10]),
            "single": pcts[0] if pcts else 0,
            "holders": int(num(report.get("totalHolders")) or len(pcts)),
            "dev": num(report["creatorBalance"]) / supply * 100,
            "mintable": bool(report["token"].get("mintAuthority")),
            "freezable": bool(report["token"].get("freezeAuthority")),
        }
    except (KeyError, TypeError):
        return None


def passes_safety(s, lvl):
    return bool(s) and s["holders"] >= LEVELS[lvl]["holders"] and s["top10"] <= MAX_TOP10 and s["dev"] <= MAX_DEV and not s["mintable"] and not s["freezable"]


def dex_info(mints):
    """mint -> {mc, x}. DexScreener takes up to 30 addresses per call."""
    out = {}
    for i in range(0, len(mints), 30):
        for pair in get(DS + ",".join(mints[i:i + 30])) or []:
            mint = (pair.get("baseToken") or {}).get("address")
            if not mint:
                continue
            row = out.setdefault(mint, {"mc": 0, "x": None, "liq": -1, "buys": 0, "sells": 0,
                                        "vol24": 0, "tx24": 0, "born": 0, "pool": None, "sol": 0})
            liq = num((pair.get("liquidity") or {}).get("usd"))
            if liq > row["liq"]:
                row["liq"] = liq
                row["mc"] = num(pair.get("marketCap")) or num(pair.get("fdv"))
                m5 = (pair.get("txns") or {}).get("m5") or {}
                row["buys"], row["sells"] = num(m5.get("buys")), num(m5.get("sells"))
                day = (pair.get("txns") or {}).get("h24") or {}
                row["tx24"] = num(day.get("buys")) + num(day.get("sells"))
                row["vol24"] = num((pair.get("volume") or {}).get("h24"))
                row["born"] = num(pair.get("pairCreatedAt")) / 1000
                row["pool"] = pair.get("pairAddress")
                native = num(pair.get("priceNative"))
                if native and (pair.get("quoteToken") or {}).get("symbol") == "SOL":
                    row["sol"] = num(pair.get("priceUsd")) / native
            for s in (pair.get("info") or {}).get("socials") or []:
                url = str(s.get("url", ""))
                if s.get("type") == "twitter" and url.startswith("https://"):
                    row["x"] = url
    return out


# ---- Ideas merged from the second scanner: prove it first, then look for fakery ----
CONFIRM_S = 300          # a coin must still qualify 5 minutes after first being spotted
FELL_APART = 0.75        # ...without falling below this share of that first price
MAX_PUMP_5M = 80         # % : don't chase a vertical candle
MAX_SINGLE = 6.0         # % : warning only
DEEP_PER_RUN = 4         # most coins to inspect in depth per run (each costs requests)
TIME_BUDGET = 170        # seconds: stop starting new deep checks after this
REJECT_MARKS = (30, 120)


def wash_check(trades):
    """trades = [(wallet, 'buy'|'sell', usd)]. Returns (reasons, note)."""
    trades = [t for t in trades if t[2] >= 1]
    if len(trades) < 80:
        return [], "too few trades to judge"
    total = sum(t[2] for t in trades)
    wallets, sizes = {}, {}
    for wallet, kind, usd in trades:
        wallets.setdefault(wallet, [0.0, 0.0])[kind == "sell"] += usd
        sizes[round(usd)] = sizes.get(round(usd), 0) + 1
    unique = len(wallets) / len(trades)
    top5 = sum(sorted((b + x for b, x in wallets.values()), reverse=True)[:5]) / total
    loop = sum(b + x for b, x in wallets.values() if b and x and min(b, x) / max(b, x) > 0.8) / total
    same = sum(n for n in sizes.values() if n >= 8) / len(trades)
    fails = []
    if unique < 0.35: fails.append(f"few different wallets ({unique:.0%})")
    if top5 > 0.35: fails.append(f"5 wallets made {top5:.0%} of volume")
    if loop > 0.30: fails.append(f"round-trip trading {loop:.0%}")
    if same > 0.25: fails.append(f"copy-paste trade sizes {same:.0%}")
    return fails, f"{len(wallets)} wallets in the last {len(trades)} trades"


def chart_check(candles):
    """candles = [time, o, h, l, c, volume], any order. Returns reasons."""
    rows = sorted(x for x in candles if len(x) >= 6)
    if len(rows) < 6:
        return []
    high = max(x[2] for x in rows)
    drop = 1 - rows[-1][4] / high if high else 0
    ups = [max(x[4] - x[1], 0) for x in rows]
    recent = rows[-20:]
    fails = []
    if drop > 0.45: fails.append(f"already {drop:.0%} under its high")
    if sum(ups) and max(ups) / sum(ups) > 0.5: fails.append("one candle made the move")
    if len(recent) >= 10:
        if sum(x[4] > x[1] for x in recent) / len(recent) > 0.85:
            fails.append("staircase of green candles")
        if sum((x[2] - x[3]) <= 1.05 * abs(x[4] - x[1]) for x in recent) / len(recent) > 0.8:
            fails.append("candles with no wicks")
    return fails


def pool_trades(pool):
    data = get(f"{GT}/pools/{pool}/trades", tries=1)
    try:
        return [(a["tx_from_address"], a["kind"], num(a["volume_in_usd"]))
                for a in (x["attributes"] for x in data["data"])]
    except (KeyError, TypeError):
        return None


def fake_check(pool):
    """(reasons, note). Missing data never blocks a coin, it is only noted."""
    trades = pool_trades(pool)
    fails, note = wash_check(trades) if trades is not None else ([], "trades unavailable")
    data = get(f"{GT}/pools/{pool}/ohlcv/minute?aggregate=1&limit=60", tries=1)
    try:
        fails += chart_check(data["data"]["attributes"]["ohlcv_list"])
    except (KeyError, TypeError, IndexError):
        note += ", chart unavailable"
    return fails, note


def reject(rejects, c, why, now):
    """Remember a skipped coin so we can see whether skipping it was right."""
    if c["mint"] not in rejects and len(rejects) < 120:
        rejects[c["mint"]] = {"at": now, "mc0": c["mc"], "why": why, "marks": {}}


def tally(stats, group, mark, change):
    stats.setdefault(group, {}).setdefault(mark, []).append(change)
    del stats[group][mark][:-400]


def follow_rejects(rejects, stats, now):
    if not rejects:
        return
    info = dex_info(list(rejects))
    for mint, r in list(rejects.items()):
        mins, mc = (now - r["at"]) / 60, (info.get(mint) or {}).get("mc")
        if mc and mc > r["mc0"] * 50:       # bad price data
            mc = None
        for m in REJECT_MARKS:
            if mins >= m and str(m) not in r["marks"] and (mc or mins >= m + 10):
                r["marks"][str(m)] = round((mc / r["mc0"] - 1) * 100, 1) if mc else None
                tally(stats, r["why"], str(m), r["marks"][str(m)])
        if str(REJECT_MARKS[-1]) in r["marks"]:
            log([stamp(), mint, "reject", f"{mins:.0f}", "", "", json.dumps({"why": r["why"], "change_at": r["marks"]})])
            del rejects[mint]


def filter_report(stats):
    """Did the coins we skipped do worse than the ones we called?"""
    lines = ["🧪 <b>Filter check</b> (typical change after spotting)"]
    for group in sorted(stats, key=lambda g: (g != "called", g)):
        for mark in ("30", "120"):
            values = stats[group].get(mark, [])
            known = sorted(v for v in values if v is not None)
            if not known:
                continue
            lines.append(f"• {group}, {mark}m: <b>{known[len(known) // 2]:+.0f}%</b> "
                         f"(n={len(known)}, no price {len(values) - len(known)})")
    if len(lines) == 1:
        return lines[0] + "\nNothing to compare yet. Give it a few hours."
    return "\n".join(lines) + "\nSmall n means nothing. Look for 50+ in a group."


def daily_text(results, bank, stats):
    return "\n\n".join(["🗓 <b>Daily report</b>", scorecard(results), traders.summary(bank), filter_report(stats)])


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
            if (num(pair.get("marketCap")) or num(pair.get("fdv"))) >= max(ORIGINAL_MC, c.get("mc", 0)):
                return True, "copy of a bigger, older coin"
            note = "name used before"
    return False, note


def dev_history(report, mint):
    """(earlier coins, how many are now dead) or None if there is no record."""
    tokens = (report or {}).get("creatorTokens")
    if not isinstance(tokens, list):
        return None
    old = [t for t in tokens if isinstance(t, dict) and t.get("mint") != mint]
    return len(old), sum(num(t.get("marketCap")) < DEAD_MC for t in old)


def lp_status(report, pool):
    """'curve' (no LP yet), a locked/burned percentage, or None if unknown."""
    for m in (report or {}).get("markets") or []:
        if not isinstance(m, dict) or m.get("pubkey") != pool:
            continue
        kind = str(m.get("marketType", "")).lower()
        if kind in ("pump_fun", "pumpfun"):
            return "curve"
        pct = (m.get("lp") or {}).get("lpLockedPct")
        return None if pct is None else num(pct)
    return None


def trap_reason(c):
    """Why a coin is skipped as a likely trap, or None."""
    d = c["devhist"]
    if d and d[0] >= SERIAL_MIN and d[1] / d[0] >= SERIAL_DEAD:
        return f"serial launcher: {d[1]} of {d[0]} earlier coins dead"
    lp = c["lp"]
    if c["lvl"] > 1 and isinstance(lp, float) and lp < MIN_LP_LOCKED:
        return f"liquidity only {lp:.0f}% locked"
    return None


def trap_lines(c):
    d, lp = c["devhist"], c["lp"]
    if d is None:
        dev = "no history found"
    elif d[0] == 0:
        dev = "no earlier coins on record"
    else:
        dev = f"{d[0]} earlier coin(s), {d[1]} now dead"
    if lp == "curve":
        pool = "still on Pump curve"
    elif lp is None:
        pool = "lock not verified"
    else:
        pool = f"{lp:.0f}% locked or burned"
    return [f"👨‍🍳 Dev: {dev}", f"🔒 Liquidity: {pool}"]


def k(mc):
    """$950, $4.0K, $1.44M"""
    if mc >= 999_950:
        return f"${mc / 1_000_000:.2f}M"
    return f"${mc / 1000:.1f}K" if mc >= 1000 else f"${mc:.0f}"


def risk(c):
    """Risk agent. Nothing here is ever low risk."""
    checks = [
        (c["mc"] < 3000, "tiny market cap", 1),
        (c["lvl"] == 1, "trench size", 1),
        (c["age"] < 6, "very fresh", 1),
        (c["chg5"] >= 80, "vertical move", 2),
        (c["chg5"] < 0, "already slipping", 1),
        (c["top10"] > 20, "heavy top holders", 1),
        (c.get("single", 0) > MAX_SINGLE, "one wallet holds a big share", 1),
        (c["lvl"] == 1 and c["top10"] < 5, "early buyers may have left", 1),
        (c["dev"] > 0, "dev still holds", 1),
        (c["buyers"] < c["sellers"] * 1.3, "weak buyer lead", 1),
        (not c.get("x"), "no X listed here", 1),
        (bool(c.get("copy")), c.get("copy"), 2),
    ]
    hits = [(why, pts) for flag, why, pts in checks if flag]
    score = sum(p for _, p in hits)
    label = "⚠️ High" if score <= 2 else "🔥 Very high" if score <= 4 else "☠️ Extreme"
    return label, ", ".join(w for w, _ in hits) or "usual memecoin risk"


def links(mint, x=None):
    out = [f'<a href="https://pump.fun/coin/{mint}">Pump</a>',
           f'<a href="https://dexscreener.com/solana/{mint}">Chart</a>',
           f'<a href="https://x.com/search?q={mint}&amp;f=live">X search</a>']
    if x:
        out.append(f'<a href="{html.escape(x)}">Their X</a>')
    return "🔗 " + "  •  ".join(out)


def age_text(mins):
    if mins < 90:
        return f"{mins:.0f}m"
    return f"{mins / 60:.0f}h" if mins < 2880 else f"{mins / 1440:.0f}d"


# Obvious from the level, or unreliable (X links are often missed), so not shown.
HIDDEN = ("trench size", "no X listed here", "usual memecoin risk")


def call_card(c):
    """Planner: say what it wants to see before any entry."""
    r = LEVELS[c["lvl"]]
    warns = [w for w in risk(c)[1].split(", ") if w not in HIDDEN]
    lines = [
        f'{r["tag"]}',
        f'🕵️ <b>{html.escape(c["name"][:30])}</b>  •  watch only',
        "",
        f'💰 Market cap: <b>{k(c["mc"])}</b>',
        f'⏱ Age: {age_text(c["age"])}   📈 5m: {c["chg5"]:+.0f}%',
        f'🟢 {c["buyers"]} buyers   🔻 {c["sellers"]} sellers',
        f'👥 {c["holders"]} holders   🐳 Top 10: {c["top10"]:.0f}%',
        *trap_lines(c),
        *bundle_line(c.get("bundle")),
        *([f'🧼 {c["wash"]}'] if c.get("wash") else []),
    ]
    if warns:
        lines += ["", "⚠️ " + ", ".join(warns).capitalize()]
    lines += [
        "",
        "🎯 <b>Entry needs</b>",
        f'• Dip to {k(c["mc"] * (1 - r["pullback"]))} or lower',
        f'• Then +{r["bounce"]:.0%} bounce, more buys than sells',
        f'• Drop it under {k(c["mc"] * r["invalid"])}',
        "",
        "📐 <b>If entered</b>",
        f'• Stop -{r["stop"]:.0%}   • Half at +{r["half"]:.0%}',
        f'• Max hold {age_text(r["hold"])}',
        "",
        links(c["mint"], c.get("x")),
        "",
        f'<code>{c["mint"]}</code>',
    ]
    return "\n".join(lines)


def new_call(c, now):
    mc = c["mc"]
    return {"name": c["name"][:30], "lvl": c["lvl"], "at": now, "mc0": mc, "last": mc, "status": "watch",
            "high": mc, "pull": None, "top": mc, "low": mc,
            "min": mc, "min_t": 0, "best": [0, mc, 0, mc, 0]}  # gain, in, min, out, min


def track(t, mc, buys, sells, now):
    """Tracker: update one call with a fresh price. Returns alert text or None."""
    r = {**LEVELS[t.get("lvl", 1)], **t.get("rules", {})}
    mins = (now - t["at"]) / 60
    if mc > t["last"] * 20:  # impossible jump: bad price data
        return None
    name = f'{html.escape(t["name"])} (L{t.get("lvl", 1)})'
    t["last"], t["top"], t["low"] = mc, max(t["top"], mc), min(t["low"], mc)
    if mc < t["min"]:
        t["min"], t["min_t"] = mc, mins
    if mc / t["min"] - 1 > t["best"][0]:
        t["best"] = [mc / t["min"] - 1, t["min"], t["min_t"], mc, mins]

    if t["status"] == "watch":
        if mc < t["mc0"] * r["invalid"]:
            t["status"] = "dropped"
            return f"❌ <b>{name}</b> dropped at {k(mc)} before any entry. Leave it."
        if mins > r["wait"]:
            t["status"] = "no_entry"
            return None
        if mc > t["high"]:
            t["high"], t["pull"] = mc, None
        elif t["pull"] and mc >= t["pull"] * (1 + r["bounce"]) and buys > sells:
            t.update(status="in", entry=mc * r["penalty"], entry_at=now, peak=mc, half=None)
            return (f"✅ <b>ENTRY SETUP</b>\n<b>{name}</b> at {k(mc)}\n\n"
                    f"📝 Paper entry: {k(t['entry'])}\n"
                    f"🛑 Stop: {k(t['entry'] * (1 - r['stop']))}\n"
                    f"💰 Half at: {k(t['entry'] * (1 + r['half']))}\n\n"
                    "⚠️ Check bundlers and dev sells first.")
        elif mc <= t["high"] * (1 - r["pullback"]):
            t["pull"] = min(t["pull"] or mc, mc)
        return None

    if t["status"] != "in":
        return None
    entry = t["entry"]
    t["peak"] = max(t["peak"], mc)
    if not t["half"] and mc >= entry * (1 + r["half"]):
        t["half"] = mc
        return f"💰 <b>TAKE HALF</b>\n<b>{name}</b> at {k(mc)}\n\n🛑 Stop on the rest: {k(entry)}"
    why = None
    if mc <= (entry if t["half"] else entry * (1 - r["stop"])):
        why = "stop hit"
    elif t["half"] and mc <= t["peak"] * (1 - r["trail"]):
        why = f"fell {r['trail']:.0%} from its peak"
    elif (now - t["entry_at"]) / 60 >= r["hold"]:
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
    return (f"{icon} <b>EXIT</b>\n<b>{html.escape(t['name'])}</b> at {k(mc)}\n\n"
            f"Reason: {why}\nPaper result: <b>{t['result']:+.0%}</b> after fees")


def scorecard(results):
    """Reviewer's running totals, one block per level."""
    if not results:
        return "📒 No finished calls yet."
    lines = ["📒 <b>Scorecard</b>"]
    for lvl, r in LEVELS.items():
        rows = [x for x in results if x.get("lvl", 1) == lvl]
        lines.append(f"\n{r['tag']}")
        if not rows:
            lines.append("No finished calls yet.")
            continue
        trades = [x["result"] for x in rows if x["result"] is not None]
        lines.append(f"Calls {len(rows)} | ran +50%: {sum(x['ran'] >= 0.5 for x in rows)} | entries {len(trades)}")
        if trades:
            lines.append(f"✅ Winners {sum(t > 0 for t in trades)}/{len(trades)} | avg {sum(trades) / len(trades):+.0%} | $1 each: ${sum(trades):+.2f}")
        if len(trades) < 50:
            lines.append("⏳ Under 50 entries: too early to trust.")
    return "\n".join(lines)


def review(t):
    ran = t["top"] / t["mc0"] - 1
    gain, lo, lo_t, hi, hi_t = t["best"]
    lines = [f"🧾 <b>REVIEW</b>\n<b>{html.escape(t['name'])}</b> (L{t.get('lvl', 1)})", "",
             f"Called: {k(t['mc0'])}", f"High: {k(t['top'])} ({ran:+.0%})",
             f"Low: {k(t['low'])}", f"Now: {k(t['last'])}", ""]
    if gain > 0.05:
        lines.append(f"🔭 Hindsight: in {k(lo)} at {age_text(lo_t)}, out {k(hi)} at {age_text(hi_t)} ({gain:+.0%})")
    else:
        lines.append("🔭 Hindsight: there was no good entry. Skipping was right.")
    if t.get("result") is None:
        lines.append("🤷 No entry taken" + (" (it ran without pulling back)" if ran >= 0.5 else ""))
    else:
        lines.append(f"📝 Our paper result: {t['result']:+.0%}")
    return "\n".join(lines), {"ran": ran, "result": t.get("result"), "lvl": t.get("lvl", 1)}


def pack(blocks):
    """Join alerts into as few Telegram messages as possible."""
    out, cur = [], ""
    for b in blocks:
        if cur and len(cur) + len(b) > 3500:
            out.append(cur)
            cur = ""
        cur += ("\n\n➖➖➖➖➖➖\n\n" if cur else "") + b
    return out + ([cur] if cur else [])


def send(text, buttons=None):
    token, chat = os.environ["TELEGRAM_TOKEN"], os.environ["TELEGRAM_CHAT_ID"]
    body = {"chat_id": chat, "text": text, "parse_mode": "HTML", "disable_web_page_preview": True}
    if buttons:
        body["reply_markup"] = {"inline_keyboard": buttons}
    data = json.dumps(body).encode()
    req = urllib.request.Request(f"https://api.telegram.org/bot{token}/sendMessage", data=data,
                                 headers={"Content-Type": "application/json"})
    try:
        urllib.request.urlopen(req, timeout=15).close()
        return True
    except (OSError, http.client.HTTPException) as e:
        print("telegram failed:", type(e).__name__, getattr(e, "code", ""))
        return False


def quiet_status(until, now):
    if until == -1:
        return "🔕 Quiet until you send /resume"
    if until > now:
        return f"🔕 Quiet for about {max(1, round((until - now) / 60))} more min"
    return "🔔 Alerts are on"


# command or button key -> levels to send
CHOICES = {"all": [1, 2, 3], "l1": [1], "l2": [2], "l3": [3], "l12": [1, 2], "l13": [1, 3], "l23": [2, 3]}


def levels_text(sel):
    names = " + ".join(f"L{n}" for n in sel)
    return f"🎚 Sending: <b>{'all levels' if len(sel) == 3 else names + ' only'}</b>"


def level_buttons():
    b = lambda label, key: {"text": label, "callback_data": "lv:" + key}
    return [[b("🔴 L1", "l1"), b("🟡 L2", "l2"), b("🟢 L3", "l3")],
            [b("L1 + L2", "l12"), b("L1 + L3", "l13"), b("L2 + L3", "l23")],
            [b("✅ All levels", "all")]]


def handle_commands(ctl, now, calls, results, stats=None):
    """Read Telegram commands sent since the last run. Only your chat is obeyed."""
    token, chat = os.environ.get("TELEGRAM_TOKEN"), str(os.environ.get("TELEGRAM_CHAT_ID"))
    data = get(f"https://api.telegram.org/bot{token}/getUpdates?offset={ctl.get('offset', 0)}&timeout=0", tries=1)
    reply = None
    for u in (data.get("result", []) if isinstance(data, dict) else []):
        ctl["offset"] = u["update_id"] + 1
        press = u.get("callback_query")
        if press:  # a level button was tapped
            msg = dict(press.get("message") or {}, date=now)
            key = str(press.get("data", "")).removeprefix("lv:")
            words = ["/" + key] if key in CHOICES else []
            get(f"https://api.telegram.org/bot{token}/answerCallbackQuery?callback_query_id={press.get('id')}", tries=1)
        else:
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
        elif cmd == "/levels":
            send(levels_text(ctl.get("levels", [1, 2, 3])) + "\nPick what to receive:", level_buttons())
        elif cmd[1:] in CHOICES:
            ctl["levels"] = CHOICES[cmd[1:]]
            reply = levels_text(ctl["levels"])
        elif cmd == "/bank":
            reply = traders.summary(ctl.get("_bank") or traders.new_bank())
        elif cmd == "/bankreset":
            ctl["_reset"] = True
            reply = "🏦 Banks reset to $30, $50 and $100"
        elif cmd == "/report":
            reply = scorecard(results)
        elif cmd == "/filters":
            reply = filter_report(stats or {})
        elif cmd == "/daily":
            reply = daily_text(results, ctl.get("_bank") or traders.new_bank(), stats or {})
        elif cmd == "/open":
            rows = [f"• L{t.get('lvl', 1)} {html.escape(t['name'])}: {t['status']} | called {k(t['mc0'])}, now {k(t['last'])}"
                    for t in calls.values() if t["status"] in ("watch", "in")]
            reply = "👀 <b>Open calls</b>\n" + "\n".join(rows) if rows else "👀 Nothing open right now."
        elif cmd == "/status":
            reply = quiet_status(ctl.get("quiet_until", 0), now) + "\n" + levels_text(ctl.get("levels", [1, 2, 3]))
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


# ---- Silent experiment: records only, never alerts or filters ----
MARKS = (10, 30, 120)    # minutes after the call
DEEP = dict(pullback=0.30, invalid=0.40, wait=120)  # "wait for a 30% dip" test entry
HOLDER_LOOKUPS = 6       # per run


def new_shadow(c, now):
    deep = new_call(c, now)
    deep["rules"] = DEEP
    return {"at": now, "mc0": c["mc"], "lvl": c["lvl"], "h0": c["holders"],
            "bpb": round(c["buys"] / c["buyers"], 2) if c["buyers"] else None,
            "marks": {}, "holders": {}, "deep": deep, "depth": None}


def shadow_step(shadow, now, stats=None):
    if not shadow:
        return
    info = dex_info(list(shadow))
    lookups = 0
    for mint, s in list(shadow.items()):
        mins = (now - s["at"]) / 60
        d = info.get(mint) or {}
        deep = s["deep"]
        if d.get("mc"):
            before = deep["status"]
            track(deep, d["mc"], d["buys"], d["sells"], now)
            if before == "watch" and deep["status"] == "in" and deep["pull"]:
                s["depth"] = round(1 - deep["pull"] / deep["high"], 2)
        for m in MARKS:
            key = str(m)
            if mins >= m and key not in s["marks"] and (d.get("mc") or mins >= m + 10):
                # [change since call in %, actual minute]; None means no price
                s["marks"][key] = [round((d["mc"] / s["mc0"] - 1) * 100, 1) if d.get("mc") else None, round(mins)]
                if m < 120 and lookups < HOLDER_LOOKUPS:
                    lookups += 1
                    report = get(RC.format(mint), tries=1) or {}
                    s["holders"][key] = int(num(report.get("totalHolders"))) or None
        if "120" in s["marks"]:
            open_at_end = deep["status"] == "in"
            if open_at_end:
                close(deep, deep["last"], "experiment ended")
            if stats is not None:
                for m in ("30", "120"):
                    if m in s["marks"]:
                        tally(stats, "called", m, s["marks"][m][0])
            out = {"lvl": s["lvl"], "buys_per_buyer": s["bpb"], "holders_call": s["h0"],
                   "holders_10_30": s["holders"], "change_at": s["marks"],
                   "deep_status": deep["status"], "deep_result": deep.get("result"),
                   "deep_dip": s["depth"], "open_at_end": open_at_end}
            log([stamp(), mint, "shadow", f"{mins:.0f}", f"{deep['last']:.0f}", "", json.dumps(out)])
            del shadow[mint]


def follow_calls(calls, results, now):
    """Run the Tracker on every call, then the Reviewer on finished ones."""
    if not calls:
        return []
    info = dex_info(list(calls))
    alerts = []
    for mint, t in list(calls.items()):
        d = info.get(mint) or {}
        mins = (now - t["at"]) / 60
        first = len(alerts)
        if d.get("mc"):
            note = track(t, d["mc"], d["buys"], d["sells"], now)
            if note:
                alerts.append(note + "\n\n" + links(mint))
                log([stamp(), mint, t["status"], f"{mins:.0f}", f"{d['mc']:.0f}",
                     f"{t['result'] * 100:.1f}" if t.get("result") is not None else ""])
        if mins >= LEVELS[t.get("lvl", 1)]["review"]:
            if t["status"] == "in":  # price feed went missing
                alerts.append(close(t, t["last"], "no fresh data, last known price"))
            text, row = review(t)
            results.append(row)
            alerts.append(text)
            details = {"name": t["name"], "lvl": t.get("lvl", 1), "mc0": t["mc0"], "high": t["top"], "low": t["low"], "status": t["status"],
                       "result": t.get("result"), "best": t["best"], **t.get("info", {})}
            log([stamp(), mint, "review", f"{mins:.0f}", f"{t['last']:.0f}", f"{row['ran'] * 100:.1f}", json.dumps(details)])
            del calls[mint]
        if not t.get("shown", True):  # you never received this call
            del alerts[first:]
    return alerts


def main():
    now = time.time()
    try:
        with open(STATE) as f:
            state = json.load(f)
    except FileNotFoundError:
        state = {}
    except ValueError:
        raise SystemExit("state.json is damaged: restore an older copy from the repo history")

    watch = state.get("_watch", {})  # pool address -> creation time
    ctl = state.get("_ctl", {})
    calls = state.get("_calls", {})
    results = state.get("_results", [])
    done = state.get("_seen", {})  # every coin ever called, never flagged again
    past = state.get("_names", [])
    ctl["_bank"] = state.get("_bank")
    TRACKER.clear()
    TRACKER.update(state.get("_tracker", {}))
    pending = state.get("_pending", {})     # spotted, waiting to prove themselves
    rejects = state.get("_rejects", {})
    stats = state.get("_stats", {})
    started = time.time()
    handle_commands(ctl, now, calls, results, stats)
    alerts = follow_calls(calls, results, now)
    shadow = state.get("_shadow", {})
    try:
        shadow_step(shadow, now, stats)
    except Exception as e:  # the experiment must never stop real alerts
        print("experiment error:", type(e).__name__, e)
    del results[:-3000]
    try:
        follow_rejects(rejects, stats, now)
    except Exception as e:
        print("filter check error:", type(e).__name__, e)
    pending = {m: v for m, v in pending.items() if now - v["at"] < 1_800}

    # New coins feed Level 1. Trending and exchange lists find the bigger ones for Levels 2 and 3.
    urls = [f"{GT}/new_pools?page={p}" for p in (1, 2)]
    urls += [f"{GT}/trending_pools?page=1",
             f"{GT}/dexes/{'pumpswap' if int(now // 120) % 2 else 'pump-fun'}/pools?page=1"]
    seen, got = {}, 0
    # Newest coins are too young to pass, so remember them and re-check once old enough.
    ripe = [a for a, born in watch.items() if LEVELS[1]["age"][0] <= (now - born) / 60 <= NEW_MAX_AGE]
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
    watch = dict(sorted(((a, t) for a, t in watch.items() if (now - t) / 60 <= NEW_MAX_AGE),
                        key=lambda kv: kv[1], reverse=True)[:600])

    pools = list(seen.values())
    for lvl in LEVELS:
        print(funnel(pools, lvl))
    print("watching", len(watch))

    live = [t for t in calls.values() if t["status"] in ("watch", "in")]
    names = set(past)
    good, picked, inspected = [], set(), 0
    for lvl, r in LEVELS.items():
        found = {c["mint"]: c for c in pools
                 if c["mint"] not in done and c["mint"] not in picked and passes_market(c, lvl)}
        ranked = sorted(found.values(), key=lambda c: (c["buyers"] - c["sellers"], c["vol24"]), reverse=True)
        open_now = sum(t.get("lvl", 1) == lvl for t in live)
        room = max(0, min(r["new"], r["open"] - open_now))
        added = 0
        for c in ranked[:MAX_CHECKS]:
            key = norm(c["name"]) or c["mint"]
            if key in names:
                continue  # same name already called
            if CONFIRM_S:
                first = pending.get(c["mint"])
                if not first:
                    pending[c["mint"]] = {"mc": c["mc"], "at": now}   # silent: start the clock
                    continue
                if c["mc"] < first["mc"] * FELL_APART:
                    reject(rejects, c, "fell apart while waiting", now)
                    del pending[c["mint"]]
                    continue
                if now - first["at"] < CONFIRM_S:
                    continue
            if c["chg5"] > MAX_PUMP_5M:
                reject(rejects, c, "vertical pump", now)
                continue
            if added >= room or inspected >= DEEP_PER_RUN or time.time() - started > TIME_BUDGET:
                continue
            skip, note = copy_check(c, now)
            if skip:
                print("copycat", c["mint"][:6], note)
                reject(rejects, c, "copycat", now)
                continue
            inspected += 1
            report = get(RC.format(c["mint"]), tries=1) or {}
            sf = safety(report, c["pool"])
            extra = {"lvl": lvl, "devhist": dev_history(report, c["mint"]), "lp": lp_status(report, c["pool"])}
            trap = trap_reason(extra)
            print(f"L{lvl} data", c["mint"][:6], "dev history:", extra["devhist"], "| lp:", extra["lp"])
            if trap:
                print(f"L{lvl} rejected", c["mint"][:6], trap)
                reject(rejects, c, "dev or liquidity trap", now)
            elif not passes_safety(sf, lvl):
                print(f"L{lvl} rejected", c["mint"][:6], sf or "unverified")
                reject(rejects, c, "failed safety", now)
            else:
                fakes, wash = fake_check(c["pool"])
                if fakes:
                    print(f"L{lvl} rejected", c["mint"][:6], ", ".join(fakes))
                    reject(rejects, c, "fake volume or chart", now)
                    continue
                bundle = bundle_check(c["mint"], now)   # asked last, only for coins about to be called
                if bundle_fail(bundle):
                    print(f"L{lvl} rejected", c["mint"][:6], bundle_fail(bundle))
                    reject(rejects, c, "bundlers or snipers", now)
                    continue
                extra.update(bundle=bundle, wash=wash)
                like = lookalike(c["name"], names)
                good.append({**c, **sf, **extra, "copy": note or ("looks like an earlier call" if like else None)})
                names.add(key)
                picked.add(c["mint"])
                added += 1
            time.sleep(1)
        print(f"L{lvl}: market pass {len(found)} | new {added} | open {open_now}")

    print(f"sources ok {got}/{len(urls)} | new calls {len(good)}")

    if good:
        info = dex_info([c["mint"] for c in good])
        for c in good:
            c["x"] = info.get(c["mint"], {}).get("x")
            shown = c["lvl"] in ctl.get("levels", [1, 2, 3]) and not is_quiet(ctl, now)
            if shown:
                alerts.append(call_card(c))
            calls[c["mint"]] = new_call(c, now)
            calls[c["mint"]]["shown"] = shown
            # snapshot of what we knew at call time, for next week's review
            calls[c["mint"]]["info"] = {key: (round(c[key], 2) if isinstance(c[key], float) else c[key]) for key in
                                        ("lvl", "vol24", "liq", "age", "buyers", "sellers", "chg5", "top10", "dev", "holders", "copy", "devhist", "lp", "bundle")}
            calls[c["mint"]]["info"].update(risk=risk(c)[0], x=bool(c.get("x")))
            past.append(norm(c["name"]) or c["mint"])
            shadow[c["mint"]] = new_shadow(c, now)
            done[c["mint"]] = now
            log([stamp(), c["mint"], "call", "0", f"{c['mc']:.0f}", "", c["name"]])
            pending.pop(c["mint"], None)
            rejects.pop(c["mint"], None)

    bank = state.get("_bank") or traders.new_bank()
    radar = state.get("_radar", {})
    if ctl.pop("_reset", False):
        bank, radar = traders.new_bank(), {}
    try:
        notes = traders.step(sys.modules[__name__], bank, radar, pools, good, now)
        for note in notes:
            log([stamp(), "", "bank", "", "", "", json.dumps(note)])
        alerts += notes
    except Exception as e:  # the traders must never stop real alerts
        print("traders error:", type(e).__name__, e)
    ctl.pop("_bank", None)

    today = datetime.fromtimestamp(now, timezone.utc).strftime("%Y-%m-%d")
    hour = datetime.fromtimestamp(now, timezone.utc).hour
    if hour >= 7 and ctl.get("daily") != today and not is_quiet(ctl, now):    # 8am Lagos onwards
        alerts.append(daily_text(results, bank, stats))
        ctl["daily"] = today
    sent = failed = 0
    if alerts and not is_quiet(ctl, now):
        for m in pack(alerts):
            if send(m):
                sent += 1
            else:
                failed += 1

    RUN.clear()
    RUN.update(new=[(c["lvl"], c["name"][:30], c["mc"]) for c in good],
               open=[(t.get("lvl", 1), t["name"], t["status"], t["mc0"], t["last"]) for t in calls.values()
                     if t["status"] in ("watch", "in")],
               sent=sent, failed=failed, quiet=quiet_status(ctl.get("quiet_until", 0), now),
               levels=ctl.get("levels", [1, 2, 3]),
               banks=[(traders.BANKS[key][1], traders.value(a), a["mood"]) for key, a in bank.items()])

    state = {"_watch": watch, "_ctl": ctl, "_calls": calls, "_results": results, "_seen": done, "_names": past, "_shadow": shadow,
             "_bank": bank, "_radar": radar, "_tracker": TRACKER,
             "_pending": pending, "_rejects": rejects, "_stats": stats}
    with open(STATE + ".tmp", "w") as f:
        json.dump(state, f)
    os.replace(STATE + ".tmp", STATE)

    if got == 0:
        raise SystemExit("no data source reachable")


RUN = {}  # facts about this run, for the Actions page


class Tee(io.StringIO):
    """Keep a copy of everything printed."""
    def write(self, text):
        sys.__stdout__.write(text)
        return super().write(text)


def summary(log_text):
    cell = lambda x: str(x).replace("|", "/").replace("\n", " ").replace("<", "(").replace("[", "(")
    out = ["## 🔎 Trench Scan run", ""]
    if RUN:
        out += [f"- {RUN['quiet']}", f"- Levels sent: {', '.join(f'L{n}' for n in RUN['levels'])}",
                f"- Telegram messages sent: {RUN['sent']} (failed: {RUN['failed']})",
                "", f"### New calls: {len(RUN['new'])}"]
        if RUN["new"]:
            out += ["| Level | Coin | Market cap |", "|---|---|---|"]
            out += [f"| L{l} | {cell(n)} | {k(mc)} |" for l, n, mc in RUN["new"]]
        out += ["", f"### Open calls: {len(RUN['open'])}"]
        if RUN["open"]:
            out += ["| Level | Coin | Status | Called | Now |", "|---|---|---|---|---|"]
            out += [f"| L{l} | {cell(n)} | {st} | {k(a)} | {k(b)} |" for l, n, st, a, b in RUN["open"]]
        out += ["", "### Paper banks"] + [f"- {n}: ${v:.2f} ({m})" for n, v, m in RUN.get("banks", [])]
    else:
        out.append("⚠️ The run did not finish. See the details below.")
    out += ["", "<details><summary>Scan details</summary>", "", "```", log_text.replace("```", "~~~"), "```", "</details>"]
    return "\n".join(out) + "\n"


if __name__ == "__main__":
    buffer = Tee()
    try:
        with contextlib.redirect_stdout(buffer):
            main()
    finally:
        path = os.environ.get("GITHUB_STEP_SUMMARY")
        if path:
            with open(path, "a", encoding="utf-8") as f:
                f.write(summary(buffer.getvalue()))
