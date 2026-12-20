#!/usr/bin/env python3
"""
Repo 3 — Demon Vanitas Execution & Gatekeeper Scanner (v3 — Upgrade A)
======================================================================
Runs at :02 past active hours (5 min before Repo 4's :07 Trade CEO check).
  - Hard-blocks 5 proven Repo 2 bleeders + EMA13 entries via config/gate_policy.json
  - FX+Gold Pure-5 active by default; ETH/USD EMA55 toggleable via ALLOW_ETH_EMA55 env var
  - Fetches 1H candles only and resamples 4H/Daily locally (~7% of Twelve Data 800/day free cap)
  - Closed-Candle Anti-Repaint Guard + 6H Signal Deduplication (state/signal_cache.json)
  - Read-Only Repo 4 sync for max-trades, USD/GBP cluster cap, 2-loss cooldown & 1% daily stop
  - Outputs Market Entry, 25% Limit Pullback, <=0.30R Anti-Chase, <=12% Max Spread,
    FTMO 1:30 Margin %, and One-Tap Copy-Paste Repo 4 `/open` Command.
"""

import json
import os
import sys
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Dict, List, Optional

import requests

from market_engine import fetch_td_1h, scan_symbol_setups
from gatekeeper import (
    ASSET_SPECS,
    evaluate_gate,
    fetch_red_folder_events,
    fetch_repo4_readonly_state,
    is_fx_weekend_closed,
)

POLICY_FILE = Path("config/gate_policy.json")
SIGNAL_CACHE_FILE = Path("state/signal_cache.json")


def load_json(path: Path, default):
    if not path.exists():
        return default
    try:
        return json.loads(path.read_text(encoding="utf-8"))
    except Exception:
        return default


def save_json(path: Path, data) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps(data, indent=2), encoding="utf-8")


def send_telegram(text: str) -> None:
    token = os.getenv("TELEGRAM_BOT_TOKEN", "").strip()
    chat_id = os.getenv("TELEGRAM_CHAT_ID", "").strip()
    if not token or not chat_id:
        print("[TG SKIP] Missing TELEGRAM_BOT_TOKEN or TELEGRAM_CHAT_ID.")
        return
    try:
        r = requests.post(
            f"https://api.telegram.org/bot{token}/sendMessage",
            json={"chat_id": chat_id, "text": text[:4000], "disable_web_page_preview": True},
            timeout=20,
        )
        print(f"[TG] Status {r.status_code}")
    except Exception as e:
        print(f"[TG WARN] {e}")


def get_active_symbols(policy: Dict, now_utc: datetime, allow_eth: bool) -> List[str]:
    """Returns only symbols that have at least one active strategy right now (0 wasted API calls)."""
    fx_closed = is_fx_weekend_closed(now_utc)
    guardrails = policy.get("global_guardrails", {})
    kz_start = int(guardrails.get("killzone_utc_start", 6))
    kz_end = int(guardrails.get("killzone_utc_end", 19))
    in_killzone = kz_start <= now_utc.hour <= kz_end

    active = []
    for sym, strats in policy.get("pair_strategy_matrix", {}).items():
        spec = ASSET_SPECS.get(sym, {})
        is_24_7 = bool(spec.get("is_24_7", False))
        if not is_24_7 and (fx_closed or not in_killzone):
            continue
        has_allowed = False
        for _, cfg in strats.items():
            st = str(cfg.get("status", "BLOCK")).upper()
            if st == "ALLOW":
                has_allowed = True
            elif st == "TOGGLE_ETH" and allow_eth:
                has_allowed = True
        if has_allowed:
            active.append(sym)
    return active


def is_duplicate_or_cooling(cache: Dict, decision: Dict, now_utc: datetime, cooldown_hrs: int) -> bool:
    sym = decision["symbol"]
    sig_key = f"{sym}|{decision['strategy']}|{decision['direction']}|{decision['bar_utc']}"
    rec = cache.get(sym)
    if not rec:
        return False
    if rec.get("last_sig_key") == sig_key:
        return True
    try:
        last_ts = datetime.fromisoformat(str(rec.get("alerted_utc", "")).replace("Z", "+00:00")).astimezone(timezone.utc)
        if (now_utc - last_ts).total_seconds() < cooldown_hrs * 3600.0:
            return True
    except Exception:
        pass
    return False


def format_alert(dec: Dict, now_utc: datetime, repo4_connected: bool) -> str:
    ist = now_utc + timedelta(hours=5, minutes=30)
    d = dec["digits"]
    is_exec = dec["verdict"] == "EXECUTE"
    header = (
        f"[REPO 3 · EXECUTE · {dec['actual_risk_pct']:.2f}% RISK] {dec['direction']} {dec['symbol']}"
        if is_exec
        else f"[REPO 3 · BLOCKED — DO NOT ENTER] {dec['direction']} {dec['symbol']}"
    )
    trail_flag = " [SINGLE_TRAIL_ONLY]" if dec["single_trail_only"] else " [50% PARTIAL OK]"
    piv_str = (
        f"{dec['pivot_label']} ({dec['pivot_level']:.{d}f}, +{dec['pivot_dist_r']:.2f}R)"
        if (dec.get("pivot_level") is not None and dec.get("pivot_dist_r") is not None)
        else str(dec.get("pivot_label", "OPEN_SKY"))
    )

    lines = [
        f"{header}",
        f"Time: {ist:%d-%b %H:%M} IST | Strategy: {dec['strategy']} ({dec['tier']}) | Score: {dec['score']}/100 (Min {dec['min_score']})",
        f"Exit Prior: {dec['exit_mode']} | 4H ADX: {dec['adx_4h']} | Vol: {dec['vol_ratio']:.2f}x MA20",
        "",
        f"• Market Entry:  {dec['entry_market']:.{d}f}",
        f"• 25% Limit PB:  {dec['entry_limit']:.{d}f}  (preferred to cut slippage)",
        f"• Stop-Loss:     {dec['sl_price']:.{d}f}  ({dec['sl_pips']} pips)",
        f"• +1.50R Unlock: {dec['unlock_15']:.{d}f}  |  1:2R TP: {dec['tp_20']:.{d}f}",
        f"• Anti-Chase:    {'<=' if dec['direction'] == 'BUY' else '>='} {dec['anti_chase_px']:.{d}f} (0.30R max) | Max Spread: <= {dec['max_spread_pips']} pips (12% SL)",
        f"• Sizing:        {dec['lots']:.2f} lots (~${dec['actual_risk_usd']:.2f} / {dec['actual_risk_pct']:.2f}%){trail_flag}",
        f"• FTMO Margin:   ~${dec['margin_usd']:,.0f} ({dec['margin_pct']:.1f}% of equity @ 1:30 Swing)",
        f"• Weekly Pivot:  {piv_str}",
        f"• Confluence:    {' | '.join(dec.get('score_notes', []))}",
    ]
    if not is_exec and dec.get("block_reasons"):
        lines.append("")
        lines.append("BLOCK REASONS:")
        for b in dec["block_reasons"]:
            lines.append(f"  !! {b}")
    else:
        lines.append("")
        lines.append("One-Tap Repo 4 Log (paste after broker fill):")
        lines.append(dec["repo4_cmd"])

    if not repo4_connected:
        lines.append("\n(Note: REPO4_GITHUB_REPO not linked — verify <2 trades & <=1.0% USD/GBP cluster manually.)")
    return "\n".join(lines)


def main():
    now_utc = datetime.now(timezone.utc)
    policy = load_json(POLICY_FILE, {})
    if not policy:
        print(f"[ERROR] Missing or invalid {POLICY_FILE}")
        sys.exit(1)

    guardrails = policy.get("global_guardrails", {})
    if now_utc.hour in guardrails.get("ny_rollover_blackout_utc", [21, 22]):
        print("[REPO 3] NY Rollover blackout (21:00-23:00 UTC) -> 0 Twelve Data calls. Exiting cleanly.")
        return

    env_eth = os.getenv("ALLOW_ETH_EMA55", "").strip().lower()
    if env_eth in ("true", "1", "yes"):
        allow_eth = True
    elif env_eth in ("false", "0", "no"):
        allow_eth = False
    else:
        allow_eth = bool(guardrails.get("allow_eth_ema55_default", False))

    active_syms = get_active_symbols(policy, now_utc, allow_eth=allow_eth)
    if not active_syms:
        print("[REPO 3] Outside active session / FX weekend closure & ETH toggle OFF -> 0 Twelve Data calls. Exiting cleanly.")
        return

    api_key = os.getenv("TWELVEDATA_API_KEY", "").strip()
    if not api_key:
        print("[ERROR] TWELVEDATA_API_KEY secret missing.")
        sys.exit(1)

    capital_usd = float(os.getenv("ACCOUNT_CAPITAL_USD", str(guardrails.get("initial_capital_usd", 10000.0))))
    cooldown_hrs = int(guardrails.get("signal_cooldown_hours", 6))

    news_events = fetch_red_folder_events()
    repo4_state = fetch_repo4_readonly_state(now_utc=now_utc)
    signal_cache = load_json(SIGNAL_CACHE_FILE, {})

    # Dynamic JPY pip valuation if GBP/JPY is active
    live_usdjpy: Optional[float] = None
    if any("JPY" in s for s in active_syms) and "USD/JPY" not in active_syms:
        df_jpy = fetch_td_1h("USD/JPY", api_key, outputsize=5)
        if not df_jpy.empty:
            live_usdjpy = float(df_jpy["close"].iloc[-1])

    alerts_sent = 0
    cache_dirty = False

    for sym in active_syms:
        df_1h = fetch_td_1h(sym, api_key, outputsize=500)
        if df_1h.empty:
            continue
        if sym == "USD/JPY":
            live_usdjpy = float(df_1h["close"].iloc[-1])

        candidates = scan_symbol_setups(sym, df_1h, policy, now_utc=now_utc)
        for cand in candidates:
            dec = evaluate_gate(
                cand,
                policy,
                news_events,
                repo4_state,
                now_utc,
                allow_eth_ema55=allow_eth,
                capital_usd=capital_usd,
                live_usdjpy=live_usdjpy,
            )
            if dec["verdict"] == "REJECTED":
                print(f"[REJECT] {sym} {cand['strategy']} {cand['direction']} ({cand['score']}): {'; '.join(dec['reject_reasons'])}")
                continue

            if is_duplicate_or_cooling(signal_cache, dec, now_utc, cooldown_hrs):
                print(f"[DEDUPE] Suppressing repeat alert for {sym} {dec['strategy']} {dec['direction']} ({dec['bar_utc']}).")
                continue

            msg = format_alert(dec, now_utc, repo4_connected=repo4_state["connected"])
            print("\n" + msg + "\n")
            send_telegram(msg)
            alerts_sent += 1

            signal_cache[sym] = {
                "last_sig_key": f"{sym}|{dec['strategy']}|{dec['direction']}|{dec['bar_utc']}",
                "alerted_utc": now_utc.strftime("%Y-%m-%dT%H:%M:%SZ"),
                "verdict": dec["verdict"],
            }
            cache_dirty = True

    if cache_dirty:
        save_json(SIGNAL_CACHE_FILE, signal_cache)

    print(f"[REPO 3] Scan complete. Active pairs={len(active_syms)} | Alerts sent={alerts_sent} | Repo4 synced={repo4_state['connected']}")


if __name__ == "__main__":
    main()
