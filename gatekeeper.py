from __future__ import annotations

import json
from pathlib import Path
from typing import Any, Dict, Optional

BASE_DIR = Path(__file__).resolve().parent
POLICY_PATH = BASE_DIR / "config" / "gate_policy.json"
PROFILE_PATH = BASE_DIR / "state" / "learned_profiles.json"


def load_json(path: Path) -> Dict[str, Any]:
    if not path.exists():
        raise FileNotFoundError(f"Required config/state file not found: {path}")
    with path.open("r", encoding="utf-8") as f:
        return json.load(f)


def _normalize_symbol(symbol: str) -> str:
    return str(symbol).strip().upper()


def _normalize_strategy(strategy: str) -> str:
    return str(strategy).strip().upper()


def _decision(
    symbol: str,
    strategy: str,
    action: str,
    reason: str,
    final_score: float,
    risk_pct: float,
    exit_mode: str,
    gate_status: str,
    is_preferred_strategy: bool = False,
) -> Dict[str, Any]:
    return {
        "symbol": symbol,
        "strategy": strategy,
        "gate_status": gate_status,
        "action": action,
        "reason": reason,
        "final_score": round(float(final_score), 2),
        "risk_pct": round(float(risk_pct), 5),
        "exit_mode": exit_mode,
        "is_preferred_strategy": bool(is_preferred_strategy),
    }


def evaluate_signal(
    symbol: str,
    strategy: str,
    raw_score: float,
    spread_to_sl: float,
    news_blocked: bool = False,
    ny_rollover_blackout: bool = False,
    chase_r: float = 0.0,
    policy: Optional[Dict[str, Any]] = None,
    profile: Optional[Dict[str, Any]] = None,
) -> Dict[str, Any]:
    if policy is None:
        policy = load_json(POLICY_PATH)
    if profile is None:
        profile = load_json(PROFILE_PATH)

    norm_symbol = _normalize_symbol(symbol)
    norm_strategy = _normalize_strategy(strategy)
    default_exit = str(policy.get("default_exit_mode") or "X4_ADAPTIVE")

    if raw_score is None or spread_to_sl is None:
        return _decision(
            norm_symbol,
            norm_strategy,
            "BLOCK",
            "Missing raw_score or spread_to_sl value",
            0.0,
            0.0,
            default_exit,
            "UNKNOWN",
        )

    try:
        raw_score_f = float(raw_score)
        spread_f = float(spread_to_sl)
        chase_f = float(chase_r or 0.0)
    except (TypeError, ValueError):
        return _decision(
            norm_symbol,
            norm_strategy,
            "BLOCK",
            "Invalid numeric input for score, spread_to_sl, or chase_r",
            0.0,
            0.0,
            default_exit,
            "UNKNOWN",
        )

    if spread_f < 0:
        return _decision(
            norm_symbol,
            norm_strategy,
            "BLOCK",
            f"Invalid negative spread_to_sl: {spread_f}",
            0.0,
            0.0,
            default_exit,
            "UNKNOWN",
        )

    pairs = profile.get("pairs") or profile.get("pair_profiles") or {}
    pair_info = pairs.get(norm_symbol)
    if not pair_info:
        return _decision(
            norm_symbol,
            norm_strategy,
            "BLOCK",
            "Pair missing from learned_profiles.json",
            0.0,
            0.0,
            default_exit,
            "UNKNOWN",
        )

    gates = policy.get("gates") or {}
    fail_rule = gates.get("FAIL", {"allow_live": False, "watchlist_only": False, "risk_multiplier": 0.0})
    gate_status = str(pair_info.get("gate_status") or "FAIL").strip().upper()
    gate_rule = gates.get(gate_status, fail_rule)

    score_mod = float(pair_info.get("score_modifier") if pair_info.get("score_modifier") is not None else 0.0)
    final_score = round(raw_score_f + score_mod, 2)
    exit_mode = str(pair_info.get("best_exit") or default_exit)

    override = (policy.get("pair_overrides") or {}).get(norm_symbol, {})
    blocked_strategies = {_normalize_strategy(s) for s in (override.get("blocked_strategies") or [])}
    preferred_strategies = {_normalize_strategy(s) for s in (override.get("preferred_strategies") or [])}
    is_preferred = norm_strategy in preferred_strategies

    # Hard safety guardrails
    if news_blocked:
        return _decision(
            norm_symbol, norm_strategy, "BLOCK", "High-impact news window",
            final_score, 0.0, exit_mode, gate_status, is_preferred
        )
    if ny_rollover_blackout:
        return _decision(
            norm_symbol, norm_strategy, "BLOCK", "NY rollover spread blackout",
            final_score, 0.0, exit_mode, gate_status, is_preferred
        )

    max_spread = float(policy.get("max_spread_to_sl", 0.12))
    if spread_f > max_spread:
        return _decision(
            norm_symbol, norm_strategy, "BLOCK",
            f"Spread/SL {spread_f:.2%} > max {max_spread:.0%}",
            final_score, 0.0, exit_mode, gate_status, is_preferred
        )

    max_chase = float(policy.get("max_chase_r", 0.30))
    if chase_f > max_chase:
        return _decision(
            norm_symbol, norm_strategy, "BLOCK",
            f"Anti-chase violation: {chase_f:.2f}R > max {max_chase:.2f}R",
            final_score, 0.0, exit_mode, gate_status, is_preferred
        )

    if norm_strategy in blocked_strategies:
        return _decision(
            norm_symbol, norm_strategy, "BLOCK",
            f"Strategy {norm_strategy} blocked on {norm_symbol}",
            final_score, 0.0, exit_mode, gate_status, is_preferred
        )

    if gate_status == "FAIL":
        return _decision(
            norm_symbol, norm_strategy, "BLOCK",
            f"{norm_symbol} gate_status is FAIL",
            final_score, 0.0, exit_mode, gate_status, is_preferred
        )

    min_score = float(policy.get("min_actionable_score", 75))
    if final_score < min_score:
        return _decision(
            norm_symbol, norm_strategy, "SKIP",
            f"Final score {final_score} < {min_score}",
            final_score, 0.0, exit_mode, gate_status, is_preferred
        )

    base_risk = float(policy.get("base_risk_pct", 0.005))
    risk_multiplier = float(gate_rule.get("risk_multiplier", 0.0))
    risk_pct = base_risk * risk_multiplier

    if gate_rule.get("allow_live"):
        action = "LIVE_READY"
        reason = "PASS gate & score/guardrails cleared"
    elif gate_rule.get("watchlist_only"):
        action = "WATCHLIST_ONLY"
        reason = "BORDERLINE gate (reduced 0.5x risk reference, manual audit only)"
    else:
        action = "BLOCK"
        reason = "Blocked by gate policy"
        risk_pct = 0.0

    return _decision(
        norm_symbol, norm_strategy, action, reason,
        final_score, risk_pct, exit_mode, gate_status, is_preferred
    )


if __name__ == "__main__":
    tests = [
        ("XAU/USD", "EMA55_RETEST", 82, 0.05),
        ("XAU/USD", "SMC_OB_FVG", 90, 0.05),
        ("ETH/USD", "EMA13_PULLBACK", 88, 0.06),
        ("EUR/USD", "EMA13_PULLBACK", 92, 0.04),
    ]
    for sym, strat, score, spread in tests:
        print(json.dumps(evaluate_signal(sym, strat, score, spread)))
