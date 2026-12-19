from __future__ import annotations

import json
import os
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Dict, List

import requests

from gatekeeper import evaluate_signal

BASE_DIR = Path(__file__).resolve().parent
SIGNALS_INPUT_PATH = BASE_DIR / "state" / "pending_signals.json"


def _send_telegram(message: str) -> bool:
    token = os.getenv("TELEGRAM_BOT_TOKEN", "").strip()
    chat_id = os.getenv("TELEGRAM_CHAT_ID", "").strip()
    if not token or not chat_id:
        print("[INFO] Telegram secrets not set; printing message instead.")
        print(message)
        return False

    url = f"https://api.telegram.org/bot{token}/sendMessage"
    resp = requests.post(
        url,
        json={"chat_id": chat_id, "text": message, "parse_mode": "Markdown"},
        timeout=15,
    )
    resp.raise_for_status()
    return True


def _load_pending_signals(path: Path = SIGNALS_INPUT_PATH) -> List[Dict[str, Any]]:
    if not path.exists():
        print(f"[INFO] No {path.name} found; running dry-run sample check.")
        return [
            {
                "symbol": "XAU/USD",
                "strategy": "EMA55_RETEST",
                "raw_score": 82,
                "spread_to_sl": 0.05,
                "chase_r": 0.10,
                "news_blocked": False,
                "ny_rollover_blackout": False,
            }
        ]
    data = json.loads(path.read_text(encoding="utf-8"))
    if isinstance(data, list):
        return data
    return data.get("signals", [])


def format_decision(decision: Dict[str, Any]) -> str:
    tag = "PREFERRED" if decision.get("is_preferred_strategy") else "STANDARD"
    return (
        f"*{decision['action']}* | `{decision['symbol']}` `{decision['strategy']}` ({tag})\n"
        f"Gate: `{decision['gate_status']}` | Score: `{decision['final_score']}` | "
        f"Risk: `{decision['risk_pct']*100:.2f}%` | Exit: `{decision['exit_mode']}`\n"
        f"Reason: {decision['reason']}"
    )


def run_scanner() -> List[Dict[str, Any]]:
    signals = _load_pending_signals()
    actionable: List[Dict[str, Any]] = []
    all_decisions: List[Dict[str, Any]] = []

    for sig in signals:
        decision = evaluate_signal(
            symbol=sig.get("symbol", ""),
            strategy=sig.get("strategy", ""),
            raw_score=sig.get("raw_score"),
            spread_to_sl=sig.get("spread_to_sl"),
            news_blocked=bool(sig.get("news_blocked", False)),
            ny_rollover_blackout=bool(sig.get("ny_rollover_blackout", False)),
            chase_r=float(sig.get("chase_r", 0.0) or 0.0),
        )
        all_decisions.append(decision)
        print(json.dumps(decision))
        if decision["action"] in {"LIVE_READY", "WATCHLIST_ONLY"}:
            actionable.append(decision)

    if actionable:
        ts = datetime.now(timezone.utc).strftime("%Y-%m-%d %H:%M UTC")
        header = f"*[REPO 3 GATEKEEPER • {ts}]*\n"
        body = "\n\n".join(format_decision(d) for d in actionable)
        _send_telegram(header + body)
    else:
        print("[INFO] No actionable signals passed gatekeeper checks.")

    return all_decisions


if __name__ == "__main__":
    run_scanner()
