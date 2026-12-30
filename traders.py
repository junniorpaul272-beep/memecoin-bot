"""Three paper traders with their own banks. NO wallet, NO real orders.
Their 'emotions' are plain rules that react to their own wins and losses."""
import html

BANKS = {"small": (30.0, "🐣 Rookie $30"), "mid": (50.0, "🦊 Hustler $50"), "big": (100.0, "🐺 Veteran $100")}

# What any trader wants before touching a coin
MIN_MC, MIN_AGE, MIN_TXNS = 8_000, 60, 1_000     # USD, minutes, 24h transactions
MIN_USD_PER_HOLDER = 10                          # e.g. 16k holders on $100K MC is suspect
VOL_TO_MC = {"small": 1.0, "mid": 1.0, "big": 0.5}
MAX_INSIDERS = 1                                 # RugCheck linked-insider wallets tolerated

# Costs
POOL_FEE, APP_FEE = 0.0125, 0.0045               # per side (worst case)
PRIORITY_SOL, BASE_SOL = 0.0001, 0.000005        # per transaction
DELAY = 0.03                                     # price moves against you while you click

STOP, HALF_AT, TRAIL, MAX_HOLD = 0.25, 0.40, 0.25, 240
RADAR_MAX, RADAR_HOURS, CHECKS_PER_RUN = 60, 12, 3

# mood: (dip wanted, bounce wanted, share of bank per trade, max open)
MOODS = {"calm": (0.12, 0.05, 0.10, 2), "careful": (0.18, 0.07, 0.07, 1), "defensive": (0.25, 0.09, 0.05, 1)}
FACE = {"calm": "😌", "careful": "🤔", "defensive": "😬"}


def new_bank():
    return {key: {"cash": start, "start": start, "open": {}, "trades": [], "rest_until": 0, "mood": "calm"}
            for key, (start, _) in BANKS.items()}


def value(a):
    return a["cash"] + sum(p["cost"] * p["left"] * p["last"] / p["mc"] for p in a["open"].values())


def mood_of(a):
    last = [t["pnl"] for t in a["trades"][-5:]]
    down = 1 - value(a) / a["start"]
    if (len(last) >= 3 and all(x < 0 for x in last[-3:])) or down >= 0.25:
        return "defensive"
    if (len(last) >= 2 and sum(x < 0 for x in last) > len(last) / 2) or down >= 0.10:
        return "careful"
    return "calm"


def slippage(usd, liq, sol):
    """Constant-product estimate. A young Pump curve acts like at least 30 SOL deep."""
    side = max(liq / 2, 30 * sol)
    return usd / (side + usd)


def buy_factor(usd, liq, sol):
    """How much worse than the seen price a buy fills."""
    return (1 + DELAY) * (1 + slippage(usd, liq, sol))


def sell(a, pos, share, mc, liq, sol):
    """Sell `share` of the original position. Returns cash received."""
    gross = pos["cost"] * share * mc / pos["mc"]
    net = gross * (1 - slippage(gross, liq, sol)) * (1 - DELAY) * (1 - POOL_FEE - APP_FEE)
    net = max(0.0, net - (PRIORITY_SOL + BASE_SOL) * sol)
    a["cash"] += net
    pos["got"] += net
    pos["left"] -= share
    return net


def gates(key, d, now):
    """Cheap checks from price data. Returns the reason to pass, or None if fine."""
    if d["mc"] < MIN_MC:
        return "market cap under 8K"
    if not d["born"] or (now - d["born"]) / 60 < MIN_AGE:
        return "younger than 1h"
    if d["tx24"] < MIN_TXNS:
        return "too few transactions"
    if d["vol24"] < d["mc"] * VOL_TO_MC[key]:
        return "volume low for its market cap"
    return None


def artificial(candles):
    """Spot charts that look manufactured. candles: [time, o, h, l, c, volume]."""
    rows = [c for c in candles if len(c) >= 6][:30]
    if len(rows) < 10:
        return "not enough chart to judge"
    green = sum(c[4] > c[1] for c in rows) / len(rows)
    if green >= 0.85:
        return "staircase of green candles"
    vols = [float(c[5]) for c in rows]
    mean = sum(vols) / len(vols)
    if mean and (sum((v - mean) ** 2 for v in vols) / len(vols)) ** 0.5 / mean < 0.15:
        return "volume suspiciously even"
    wild = sum((c[2] - c[3]) / c[3] > 0.6 for c in rows if c[3] > 0)
    if wild >= 3:
        return "violent wicks"
    return None


def inspect(S, mint, d):
    """Deeper look, only when a trader wants to buy."""
    report = S.get(S.RC.format(mint), tries=1) or {}
    s = S.safety(report, d["pool"])
    if not s or s["top10"] > S.MAX_TOP10 or s["dev"] > S.MAX_DEV or s["mintable"] or s["freezable"]:
        return "safety checks failed or unverified"
    flagged = sum(bool(h.get("insider")) for h in report.get("topHolders") or [])
    if max(flagged, S.num(report.get("graphInsidersDetected"))) > MAX_INSIDERS:
        return "linked insider wallets"
    if d["mc"] / max(s["holders"], 1) < MIN_USD_PER_HOLDER:
        return "too many holders for its market cap"
    data = S.get(f"{S.GT}/pools/{d['pool']}/ohlcv/minute?aggregate=1&limit=30", tries=1)
    try:
        candles = data["data"]["attributes"]["ohlcv_list"]
    except (KeyError, TypeError):
        return "chart unavailable"
    return artificial(candles)


def step(S, bank, radar, pools, called, now):
    """One run for all three traders. Returns messages to send."""
    for c in list(called) + [p for p in pools if p["mc"] >= MIN_MC]:
        if c["mint"] not in radar and len(radar) < RADAR_MAX:
            radar[c["mint"]] = {"name": c["name"][:30], "at": now, "high": 0, "low": 0, "last": 0, "no": 0}
    held = {m for a in bank.values() for m in a["open"]}
    if not radar and not held:
        return []
    info = S.dex_info(list(set(radar) | held))
    msgs, checks, verdicts = [], 0, {}

    # watch each radar coin: remember its high and the lowest point since
    for mint, r in list(radar.items()):
        d = info.get(mint)
        if d and d["mc"] and not (r["last"] and d["mc"] > r["last"] * 20):  # ignore junk prices
            r["last"] = d["mc"]
            if d["mc"] > r["high"]:
                r["high"] = r["low"] = d["mc"]
            else:
                r["low"] = min(r["low"], d["mc"])
        if (now - r["at"]) / 3600 > RADAR_HOURS or (r["last"] and r["last"] < 5_000):
            del radar[mint]

    for key, a in bank.items():
        label = BANKS[key][1]
        # manage what is held
        for mint, p in list(a["open"].items()):
            d = info.get(mint) or {}
            sol = d.get("sol") or p["sol"]
            mc = d.get("mc") or 0
            why = None
            if not mc or mc > p["last"] * 20:
                if (now - p["seen"]) / 60 < 60:
                    continue
                mc, why = p["last"] * 0.5, "price feed gone, assumed half"
            else:
                p["last"], p["seen"], p["liq"] = mc, now, d.get("liq", 0)
            p["peak"] = max(p["peak"], mc)
            move = mc / p["entry"] - 1
            if not why and not p["half"] and move >= HALF_AT:
                p["half"] = True
                got = sell(a, p, 0.5, mc, p["liq"], sol)
                msgs.append(f"{label}\n💰 Took half of <b>{html.escape(p['name'])}</b>: ${got:.2f} back")
                continue
            if not why:
                if mc <= (p["entry"] if p["half"] else p["entry"] * (1 - STOP)):
                    why = "stop hit"
                elif p["half"] and mc <= p["peak"] * (1 - TRAIL):
                    why = "fell from its peak"
                elif (now - p["at"]) / 60 >= MAX_HOLD:
                    why = "held long enough"
            if why:
                sell(a, p, p["left"], mc, p["liq"], sol)
                pnl = p["got"] - p["cost"] - p["fee"]
                a["trades"] = (a["trades"] + [{"name": p["name"], "pnl": round(pnl, 3), "at": now}])[-100:]
                del a["open"][mint]
                if len(a["trades"]) >= 3 and all(t["pnl"] < 0 for t in a["trades"][-3:]):
                    a["rest_until"] = now + 3600
                msgs.append(f"{label}\n{'🟢' if pnl > 0 else '🔴'} Sold <b>{html.escape(p['name'])}</b> ({why})\n"
                            f"Result: <b>{'+' if pnl >= 0 else '-'}${abs(pnl):.2f}</b>\nBank: ${value(a):.2f}")

        before, a["mood"] = a["mood"], mood_of(a)
        if before != a["mood"]:
            msgs.append(f"{label}\n{FACE[a['mood']]} Now feeling <b>{a['mood']}</b>")
        dip, bounce, share, max_open = MOODS[a["mood"]]
        if now < a["rest_until"] or len(a["open"]) >= max_open or a["cash"] < 2:
            continue

        # look for one new trade
        traded = {t["name"] for t in a["trades"]}
        for mint, r in radar.items():
            d = info.get(mint)
            if not d or mint in a["open"] or r["name"] in traded or now < r["no"] or not r["low"]:
                continue
            if not (1 - r["low"] / r["high"] >= dip and r["last"] >= r["low"] * (1 + bounce)
                    and r["last"] < r["high"] and d["buys"] > d["sells"]):
                continue
            if gates(key, d, now):
                continue
            if mint not in verdicts:
                if checks >= CHECKS_PER_RUN:
                    continue
                checks += 1
                verdicts[mint] = inspect(S, mint, d)
            if verdicts[mint]:
                print("traders skip", mint[:6], verdicts[mint])
                r["no"] = now + 1800
                continue
            sol = d.get("sol")
            if not sol:
                continue
            usd = min(a["cash"] * 0.95, max(1.0, value(a) * share))
            fee = (PRIORITY_SOL + BASE_SOL) * sol
            mc = d["mc"]
            entry = mc * buy_factor(usd, d["liq"], sol)
            invested = usd * (1 - POOL_FEE - APP_FEE)
            a["cash"] -= usd + fee
            # cost/mc let value scale with price; entry already includes delay and slippage
            a["open"][mint] = {"name": r["name"], "cost": invested * mc / entry, "mc": mc, "entry": entry, "fee": fee,
                               "left": 1.0, "got": 0.0, "half": False, "peak": mc, "last": mc, "seen": now,
                               "at": now, "liq": d["liq"], "sol": sol}
            # money paid in that is not market exposure counts as cost in the result
            a["open"][mint]["fee"] = usd + fee - a["open"][mint]["cost"]
            msgs.append(f"{label}  {FACE[a['mood']]}\n🛒 Bought <b>{html.escape(r['name'])}</b> with ${usd:.2f}\n"
                        f"At MC {S.k(mc)} after a {1 - r['low'] / r['high']:.0%} dip\n"
                        f"🔗 https://pump.fun/coin/{mint}")
            break
    return msgs


def summary(bank):
    lines = ["🏦 <b>The bank</b> (paper money)"]
    for key, a in bank.items():
        t = a["trades"]
        wins = sum(x["pnl"] > 0 for x in t)
        lines.append(f"\n{BANKS[key][1]}  {FACE[a['mood']]} {a['mood']}\n"
                     f"Worth: <b>${value(a):.2f}</b> ({value(a) / a['start'] - 1:+.0%})\n"
                     f"Trades: {len(t)} | Wins: {wins}")
        for p in a["open"].values():
            lines.append(f"• Holding {html.escape(p['name'])}: {p['last'] / p['entry'] - 1:+.0%}")
    return "\n".join(lines)
