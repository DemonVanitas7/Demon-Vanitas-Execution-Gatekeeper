from __future__ import annotations

import json
from gatekeeper import evaluate_signal


def run_tests() -> None:
    cases = [
        (
            "XAU/USD PASS + preferred EMA55_RETEST",
            dict(symbol="XAU/USD", strategy="EMA55_RETEST", raw_score=82, spread_to_sl=0.05, chase_r=0.10),
            lambda d: d["action"] == "LIVE_READY"
            and d["final_score"] == 87.0
            and d["risk_pct"] == 0.005
            and d["is_preferred_strategy"] is True,
        ),
        (
            "XAU/USD blocks SMC_OB_FVG",
            dict(symbol="XAU/USD", strategy="SMC_OB_FVG", raw_score=95, spread_to_sl=0.05),
            lambda d: d["action"] == "BLOCK" and "blocked" in d["reason"].lower(),
        ),
        (
            "ETH/USD BORDERLINE -> WATCHLIST_ONLY 0.5x risk",
            dict(symbol="ETH/USD", strategy="EMA13_PULLBACK", raw_score=88, spread_to_sl=0.06),
            lambda d: d["action"] == "WATCHLIST_ONLY" and d["risk_pct"] == 0.0025,
        ),
        (
            "ETH/USD blocks SMC_OB_FVG",
            dict(symbol="ETH/USD", strategy="smc_ob_fvg", raw_score=92, spread_to_sl=0.04),
            lambda d: d["action"] == "BLOCK",
        ),
        (
            "EUR/USD FAIL gate blocked",
            dict(symbol="EUR/USD", strategy="EMA13_PULLBACK", raw_score=92, spread_to_sl=0.04),
            lambda d: d["action"] == "BLOCK" and d["gate_status"] == "FAIL",
        ),
        (
            "Spread > 12% SL blocked",
            dict(symbol="XAU/USD", strategy="EMA55_RETEST", raw_score=85, spread_to_sl=0.13),
            lambda d: d["action"] == "BLOCK" and "spread/sl" in d["reason"].lower(),
        ),
        (
            "Anti-chase > 0.30R blocked",
            dict(symbol="XAU/USD", strategy="EMA55_RETEST", raw_score=85, spread_to_sl=0.05, chase_r=0.35),
            lambda d: d["action"] == "BLOCK" and "anti-chase" in d["reason"].lower(),
        ),
        (
            "News blackout blocked",
            dict(symbol="XAU/USD", strategy="EMA55_RETEST", raw_score=90, spread_to_sl=0.05, news_blocked=True),
            lambda d: d["action"] == "BLOCK" and "news" in d["reason"].lower(),
        ),
        (
            "NY rollover blackout blocked",
            dict(symbol="XAU/USD", strategy="EMA55_RETEST", raw_score=90, spread_to_sl=0.05, ny_rollover_blackout=True),
            lambda d: d["action"] == "BLOCK" and "rollover" in d["reason"].lower(),
        ),
        (
            "Score < 75 skipped",
            dict(symbol="XAU/USD", strategy="EMA55_RETEST", raw_score=60, spread_to_sl=0.05),
            lambda d: d["action"] == "SKIP",
        ),
        (
            "Unknown pair blocked",
            dict(symbol="USD/CAD", strategy="EMA55_RETEST", raw_score=90, spread_to_sl=0.04),
            lambda d: d["action"] == "BLOCK" and d["gate_status"] == "UNKNOWN",
        ),
    ]

    for name, kwargs, check in cases:
        result = evaluate_signal(**kwargs)
        assert check(result), f"FAILED: {name} -> {json.dumps(result)}"
        print(f"[PASS] {name}")

    print(f"\nAll {len(cases)} gatekeeper tests passed.")


if __name__ == "__main__":
    run_tests()
