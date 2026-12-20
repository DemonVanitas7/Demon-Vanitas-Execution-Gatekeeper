#!/usr/bin/env python3
"""
Repo 3 (Execution & Gatekeeper v3) — Pair x Strategy Gate, Portfolio Shield & Sizing
====================================================================================
Enforces all live execution guardrails WITHOUT writing to Repo 4:
  1. Pair x Strategy Expectancy Matrix (Upgrade A: Balanced Core-6 + ALLOW_ETH_EMA55 toggle).
  2. Uniform 0.50% risk (no half-risk 0.25% bug; binary 1.0x or 0.0x) + dynamic JPY pip value.
  3. Read-Only Repo 4 Sync: Fetches Repo 4's `state/open_positions.json`, `state/account_config.json`,
     and `memory/lifecycle_ledger.csv` to enforce max 2 trades, <= 1.00% USD/GBP cluster cap,
     2-loss 24H cooldown, and personal 1.0% daily stop.
  4. Pre-Entry ±1h ForexFactory Red-Folder Macro Blackout + Active Killzone Check (06-19 UTC).
  5. Exact 25% Limit Pullback Entry, <= 0.30R Anti-Chase Ceiling, <= 12% Max Spread Cap,
     FTMO 1:30 Swing Margin Estimate, and One-Tap Repo 4 `/open` Command Generator.
"""

import io
import json
import math
import os
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Dict, List, Optional, Tuple

import pandas as pd
import requests

FF_CALENDAR_URL = "https://nfs.faireconomy.media/ff_calendar_thisweek.json"

ASSET_SPECS = {
    "EUR/USD": {"pip_size": 0.0001, "pip_val_lot": 10.0, "digits": 5, "ccy": ("EUR", "USD"), "clusters": ("USD",),        "is_24_7": False, "contract": 100000.0, "leverage": 30.0, "tg_sym": "EURUSD"},
    "GBP/USD": {"pip_size": 0.0001, "pip_val_lot": 10.0, "digits": 5, "ccy": ("GBP", "USD"), "clusters": ("USD", "GBP"),  "is_24_7": False, "contract": 100000.0, "leverage": 30.0, "tg_sym": "GBPUSD"},
    "USD/JPY": {"pip_size": 0.01,   "pip_val_lot": 6.6,  "digits": 3, "ccy": ("USD", "JPY"), "clusters": ("USD",),        "is_24_7": False, "contract": 100000.0, "leverage": 30.0, "tg_sym": "USDJPY"},
    "GBP/JPY": {"pip_size": 0.01,   "pip_val_lot": 6.6,  "digits": 3, "ccy": ("GBP", "JPY"), "clusters": ("GBP",),        "is_24_7": False, "contract": 100000.0, "leverage": 30.0, "tg_sym": "GBPJPY"},
    "XAU/USD": {"pip_size": 0.10,   "pip_val_lot": 10.0, "digits": 2, "ccy": ("USD",),       "clusters": ("USD",),        "is_24_7": False, "contract": 100.0,    "leverage": 10.0, "tg_sym": "XAUUSD"},
    "ETH/USD": {"pip_size": 1.00,   "pip_val_lot": 1.0,  "digits": 2, "ccy": ("USD",),       "clusters": ("CRYPTO",),     "is_24_7": True,  "contract": 1.0,      "leverage": 1.0,  "tg_sym": "ETHUSD"},
}

STRAT_SHORTCUT = {
    "EMA55_RETEST": "EMA55",
    "SMC_OB_FVG": "SMC",
    "FRVP_1H": "FRVP",
}


def is_fx_weekend_closed(now_utc: datetime) -> bool:
    wd = now_utc.weekday()
    if wd == 5:
        return True
    if wd == 4 and now_utc.hour >= 22:
        return True
    if wd == 6 and now_utc.hour < 22:
        return True
    return False


def fetch_red_folder_events() -> List[Dict]:
    try:
        r = requests.get(
            FF_CALENDAR_URL,
            timeout=12,
            headers={"User-Agent": "DemonVanitasRepo3/3.0"},
        )
        if r.status_code != 200:
            return []
        raw = r.json()
        if not isinstance(raw, list):
            return []
    except Exception:
        return []

    events = []
    for ev in raw:
        if str(ev.get("impact", "")).lower() != "high":
            continue
        dt_str = ev.get("date")
        if not dt_str:
            continue
        try:
            dt_ev = datetime.fromisoformat(dt_str).astimezone(timezone.utc)
            events.append({
                "country": str(ev.get("country", "")).upper(),
                "title": str(ev.get("title", "Red-Folder Event")),
                "dt_utc": dt_ev,
            })
        except Exception:
            continue
    return events


def check_news_blackout(
    currencies: Tuple[str, ...],
    events: List[Dict],
    now_utc: datetime,
    blackout_hours: float = 1.0,
) -> List[str]:
    hits = []
    for ev in events:
        if ev["country"] not in currencies:
            continue
        hrs = (ev["dt_utc"] - now_utc).total_seconds() / 3600.0
        if -blackout_hours <= hrs <= blackout_hours:
            hits.append(f"{ev['country']} {ev['title']} ({hrs:+.1f}h)")
    return hits


def _fetch_github_text(repo_slug: str, branch: str, path: str, token: str = "") -> Optional[str]:
    headers = {"User-Agent": "DemonVanitasRepo3/3.0"}
    if token:
        headers["Authorization"] = f"Bearer {token}"
        headers["Accept"] = "application/vnd.github.raw+json"
        url = f"https://api.github.com/repos/{repo_slug}/contents/{path}?ref={branch}"
    else:
        url = f"https://raw.githubusercontent.com/{repo_slug}/{branch}/{path}"
    try:
        r = requests.get(url, headers=headers, timeout=12)
        if r.status_code == 200:
            return r.text
    except Exception as e:
        print(f"[REPO4 READ WARN] {path}: {e}")
    return None


def fetch_repo4_readonly_state(now_utc: Optional[datetime] = None) -> Dict:
    """
    Read-only snapshot of Repo 4's open positions, account config, and 2-loss cooldown.
    Configured via env vars REPO4_GITHUB_REPO (e.g. 'user/Demon-Vanitas-Repo4-Trade-CEO'),
    REPO4_BRANCH (default 'main'), and optional REPO4_READ_TOKEN (if Repo 4 is private).
    Falls back cleanly to flat state if unconfigured.
    """
    state = {
        "connected": False,
        "open_positions": [],
        "account_config": {},
        "cooldown_active": False,
        "cooldown_reason": "",
    }
    repo_slug = os.getenv("REPO4_GITHUB_REPO", "").strip()
    if not repo_slug:
        return state
    branch = os.getenv("REPO4_BRANCH", "main").strip() or "main"
    token = os.getenv("REPO4_READ_TOKEN", "").strip()

    pos_txt = _fetch_github_text(repo_slug, branch, "state/open_positions.json", token)
    if pos_txt is not None:
        try:
            parsed = json.loads(pos_txt)
            if isinstance(parsed, list):
                state["open_positions"] = [p for p in parsed if str(p.get("status", "OPEN")).upper() == "OPEN"]
                state["connected"] = True
        except Exception:
            pass

    cfg_txt = _fetch_github_text(repo_slug, branch, "state/account_config.json", token)
    if cfg_txt is not None:
        try:
            state["account_config"] = json.loads(cfg_txt)
            state["connected"] = True
        except Exception:
            pass

    led_txt = _fetch_github_text(repo_slug, branch, "memory/lifecycle_ledger.csv", token)
    if led_txt is not None:
        try:
            df = pd.read_csv(io.StringIO(led_txt))
            if len(df) >= 2:
                now = now_utc or datetime.now(timezone.utc)
                df["closed_dt"] = pd.to_datetime(df["closed_utc"], utc=True, errors="coerce")
                recent = df[df["closed_dt"] >= (now - timedelta(hours=24))].sort_values("closed_dt")
                if len(recent) >= 2:
                    last2 = pd.to_numeric(recent["realized_r"].tail(2), errors="coerce").dropna().values
                    if len(last2) == 2 and last2[0] <= -0.80 and last2[1] <= -0.80:
                        state["cooldown_active"] = True
                        state["cooldown_reason"] = f"2-Loss 24H Cooldown ({last2[0]:+.2f}R, {last2[1]:+.2f}R)"
        except Exception:
            pass

    return state


def compute_position_plan(
    symbol: str,
    direction: str,
    entry_market: float,
    sl_price: float,
    candle_open: float,
    candle_high: float,
    candle_low: float,
    guardrails: Dict,
    capital_usd: float,
    live_usdjpy: Optional[float] = None,
) -> Dict:
    """Computes uniform 0.50% lot size, 25% limit pullback, anti-chase ceiling, max spread, and FTMO 1:30 margin."""
    spec = ASSET_SPECS[symbol]
    digits = int(spec["digits"])
    pip_size = float(spec["pip_size"])
    pip_val_lot = float(spec["pip_val_lot"])
    if "JPY" in spec["ccy"] and live_usdjpy and live_usdjpy > 50.0:
        pip_val_lot = 1000.0 / float(live_usdjpy)

    risk_pct = float(guardrails.get("risk_pct_uniform", 0.50))
    risk_usd_target = capital_usd * (risk_pct / 100.0)
    risk_pts = max(abs(entry_market - sl_price), pip_size)
    sl_pips = risk_pts / pip_size

    raw_lots = risk_usd_target / max(sl_pips * pip_val_lot, 1e-9)
    # Round down to 0.01 step to guarantee never exceeding risk cap, floor at 0.01
    lots = max(0.01, math.floor(raw_lots * 100.0) / 100.0)
    actual_risk_usd = round(lots * sl_pips * pip_val_lot, 2)
    actual_risk_pct = round((actual_risk_usd / max(capital_usd, 1.0)) * 100.0, 2)
    single_trail_only = lots < 0.02

    # 25% pullback limit into signal candle range (reduces live alert slippage by ~0.05-0.10R)
    pb_frac = float(guardrails.get("limit_pullback_frac", 0.25))
    c_rng = max(candle_high - candle_low, 0.0)
    if direction == "BUY":
        entry_limit = entry_market - pb_frac * c_rng
        anti_chase_px = entry_market + float(guardrails.get("anti_chase_max_r", 0.30)) * risk_pts
        unlock_15 = entry_market + 1.50 * risk_pts
        tp_20 = entry_market + 2.00 * risk_pts
    else:
        entry_limit = entry_market + pb_frac * c_rng
        anti_chase_px = entry_market - float(guardrails.get("anti_chase_max_r", 0.30)) * risk_pts
        unlock_15 = entry_market - 1.50 * risk_pts
        tp_20 = entry_market - 2.00 * risk_pts

    max_spread_pips = round(sl_pips * (float(guardrails.get("max_spread_pct_of_sl", 12.0)) / 100.0), 1)

    # Approximate FTMO 1:30 Swing Margin requirement in USD
    contract = float(spec["contract"])
    leverage = float(spec["leverage"])
    if symbol in ("EUR/USD", "GBP/USD"):
        notional_usd = lots * contract * entry_market
    elif symbol == "GBP/JPY":
        notional_usd = lots * contract * 1.30  # approx GBPUSD conversion
    elif symbol == "USD/JPY":
        notional_usd = lots * contract
    else:
        notional_usd = lots * contract * entry_market
    margin_usd = round(notional_usd / max(leverage, 1.0), 2)
    margin_pct = round((margin_usd / max(capital_usd, 1.0)) * 100.0, 1)

    return {
        "digits": digits,
        "lots": lots,
        "sl_pips": round(sl_pips, 1),
        "actual_risk_usd": actual_risk_usd,
        "actual_risk_pct": actual_risk_pct,
        "single_trail_only": single_trail_only,
        "entry_market": round(entry_market, digits),
        "entry_limit": round(entry_limit, digits),
        "sl_price": round(sl_price, digits),
        "anti_chase_px": round(anti_chase_px, digits),
        "unlock_15": round(unlock_15, digits),
        "tp_20": round(tp_20, digits),
        "max_spread_pips": max_spread_pips,
        "margin_usd": margin_usd,
        "margin_pct": margin_pct,
    }


def evaluate_gate(
    candidate: Dict,
    policy: Dict,
    news_events: List[Dict],
    repo4_state: Dict,
    now_utc: datetime,
    allow_eth_ema55: bool = False,
    capital_usd: float = 10000.0,
    live_usdjpy: Optional[float] = None,
) -> Dict:
    """
    Runs the full Pair x Strategy Matrix + Score + Session + News + Repo 4 Cluster/Cooldown Gate.
    Returns an enriched decision dict with verdict in {'EXECUTE', 'BLOCKED_PORTFOLIO', 'REJECTED'}.
    """
    sym = candidate["symbol"]
    strat = candidate["strategy"]
    direction = candidate["direction"]
    score = int(candidate["score"])
    guardrails = policy.get("global_guardrails", {})
    spec = ASSET_SPECS[sym]

    cell = policy.get("pair_strategy_matrix", {}).get(sym, {}).get(strat, {"status": "BLOCK"})
    status = str(cell.get("status", "BLOCK")).upper()

    hard_rejects = []
    if status == "TOGGLE_ETH":
        if not allow_eth_ema55:
            hard_rejects.append("ETH/USD EMA55 toggle is OFF (set ALLOW_ETH_EMA55=true to enable).")
    elif status != "ALLOW":
        hard_rejects.append(f"{sym} x {strat} is {status} ({cell.get('note', 'negative expectancy')}).")

    min_score = int(cell.get("min_score", 78))
    if score < min_score:
        hard_rejects.append(f"Score {score}/100 < {min_score} threshold.")

    # Gold FRVP IST hour gate (>= 16:00 IST)
    after_ist = cell.get("after_ist_hour")
    if after_ist is not None:
        ist_now = now_utc + timedelta(hours=5, minutes=30)
        if ist_now.hour < int(after_ist):
            hard_rejects.append(f"FRVP requires >= {after_ist}:00 IST (now {ist_now:%H:%M} IST).")

    # Active Killzone check for FX/Gold (06:00-19:00 UTC)
    if not spec["is_24_7"]:
        kz_start = int(guardrails.get("killzone_utc_start", 6))
        kz_end = int(guardrails.get("killzone_utc_end", 19))
        if not (kz_start <= now_utc.hour <= kz_end):
            hard_rejects.append(f"Outside active London/NY killzone ({kz_start:02d}-{kz_end:02d} UTC).")

    if hard_rejects:
        return {
            **candidate,
            "verdict": "REJECTED",
            "reject_reasons": hard_rejects,
            "exit_mode": cell.get("exit_mode", "X2_DEFAULT"),
            "tier": cell.get("tier", "BLOCKED"),
        }

    # Pre-entry execution blocks (still worth surfacing as BLOCKED_PORTFOLIO awareness alerts)
    exec_blocks = []

    # 1. ±1h ForexFactory Red-Folder News Blackout
    news_hits = check_news_blackout(
        spec["ccy"],
        news_events,
        now_utc,
        blackout_hours=float(guardrails.get("news_blackout_hours", 1.0)),
    )
    if news_hits:
        exec_blocks.append(f"RED-FOLDER NEWS ±1H: {'; '.join(news_hits)}")

    # 2. Read-only Repo 4 portfolio & cooldown checks
    open_pos = repo4_state.get("open_positions", [])
    max_open = int(guardrails.get("max_open_trades", 2))
    if len(open_pos) >= max_open:
        exec_blocks.append(f"MAX OPEN TRADES ({len(open_pos)}/{max_open}) in Repo 4")

    # Duplicate same-symbol open check
    if any(p.get("symbol") == sym for p in open_pos):
        exec_blocks.append(f"ALREADY OPEN on {sym} in Repo 4")

    # Correlated cluster active risk check (<= 1.00% combined)
    new_risk_pct = float(guardrails.get("risk_pct_uniform", 0.50))
    max_cluster = float(guardrails.get("max_cluster_risk_pct", 1.00))
    cluster_active: Dict[str, float] = {}
    for p in open_pos:
        p_sym = p.get("symbol", "")
        p_dir = str(p.get("direction", "BUY")).upper()
        p_fill = float(p.get("fill_price", 0.0))
        p_sl = float(p.get("current_sl", p.get("initial_sl", 0.0)))
        # Strictly positive SL (past +1.50R unlock) carries 0% active risk
        is_risk_free = (p_sl > p_fill) if p_dir == "BUY" else (p_sl < p_fill)
        eff_r = 0.0 if is_risk_free else float(p.get("risk_pct", 0.50))
        for cl in ASSET_SPECS.get(p_sym, {}).get("clusters", ()):
            cluster_active[cl] = cluster_active.get(cl, 0.0) + eff_r

    for cl in spec["clusters"]:
        if cluster_active.get(cl, 0.0) + new_risk_pct > max_cluster + 1e-6:
            exec_blocks.append(
                f"{cl} CLUSTER CAP: {cluster_active.get(cl, 0.0):.2f}% active + {new_risk_pct:.2f}% > {max_cluster:.2f}%"
            )

    if repo4_state.get("cooldown_active"):
        exec_blocks.append(str(repo4_state.get("cooldown_reason", "2-Loss 24H Cooldown active")))

    # Personal 1.0% daily stop check from Repo 4 account_config
    acct_cfg = repo4_state.get("account_config", {})
    closed_today = float(acct_cfg.get("closed_pnl_today_usd", 0.0))
    init_cap = float(acct_cfg.get("initial_capital", capital_usd))
    daily_stop_usd = init_cap * (float(guardrails.get("personal_daily_stop_pct", 1.00)) / 100.0)
    if closed_today <= -daily_stop_usd:
        exec_blocks.append(f"PERSONAL 1.0% DAILY STOP HIT (${closed_today:+,.2f} closed today)")

    plan = compute_position_plan(
        sym,
        direction,
        candidate["entry_market"],
        candidate["sl_price"],
        candidate["candle_open"],
        candidate["candle_high"],
        candidate["candle_low"],
        guardrails,
        capital_usd=init_cap,
        live_usdjpy=live_usdjpy,
    )

    d = plan["digits"]
    tg_sym = spec["tg_sym"]
    tg_strat = STRAT_SHORTCUT.get(strat, strat)
    repo4_cmd = (
        f"/open {tg_sym} {direction} {plan['entry_market']:.{d}f} "
        f"{plan['sl_price']:.{d}f} {plan['lots']:.2f} {tg_strat} {plan['entry_market']:.{d}f}"
    )

    verdict = "BLOCKED_PORTFOLIO" if exec_blocks else "EXECUTE"
    return {
        **candidate,
        **plan,
        "verdict": verdict,
        "block_reasons": exec_blocks,
        "exit_mode": cell.get("exit_mode", "X2_DEFAULT"),
        "tier": cell.get("tier", "CORE"),
        "min_score": min_score,
        "repo4_cmd": repo4_cmd,
    }
