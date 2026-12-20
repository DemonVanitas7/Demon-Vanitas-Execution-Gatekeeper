#!/usr/bin/env python3
"""
Repo 3 (Execution & Gatekeeper v3) — Market Data, Anti-Repaint & Signal Engine
==============================================================================
Key Engineering Upgrades:
  1. Single-Timeframe 1H Fetch + Local 4H & Daily Resampling (~75% fewer Twelve Data calls).
  2. Closed-Candle Anti-Repaint Guard: Automatically drops any still-forming current UTC 1H bar.
  3. Soft-Scored Chop & Structural Room-to-Target: Computes 4H Wilder ADX(14) and prior-week
     Weekly Fibonacci Pivots (P, R1-R3, S1-S3) to apply soft penalties (-10 each) rather than
     starving trade count with stacked hard bans.
  4. Zero EMA13 entries: Detects Strategy 3 (EMA55 Retest w/ touch-freshness <= 2),
     Strategy 1 (SMC OB/FVG w/ external-swing Premium/Discount + OTE 61.8-78.6% confluence),
     and Strategy 2 (Gold 1H FRVP).
"""

import time
from datetime import datetime, timedelta, timezone
from typing import Dict, List, Optional, Tuple

import numpy as np
import pandas as pd
import requests

API_SLEEP_SEC = 8.5
_last_td_ts = 0.0


def fetch_td_1h(symbol: str, api_key: str, outputsize: int = 500) -> pd.DataFrame:
    """Fetches 1H OHLCV from Twelve Data with 8/min free-tier pacing & 429 retry."""
    global _last_td_ts
    url = "https://api.twelvedata.com/time_series"
    params = {
        "symbol": symbol,
        "interval": "1h",
        "outputsize": outputsize,
        "timezone": "UTC",
        "order": "ASC",
        "apikey": api_key,
    }
    for _ in range(3):
        elapsed = time.time() - _last_td_ts
        if _last_td_ts > 0 and elapsed < API_SLEEP_SEC:
            time.sleep(API_SLEEP_SEC - elapsed)
        _last_td_ts = time.time()
        try:
            r = requests.get(url, params=params, timeout=25)
            data = r.json()
        except Exception as e:
            print(f"[TD ERR] {symbol}: {e}")
            time.sleep(5)
            continue
        if r.status_code == 429 or data.get("code") == 429:
            print(f"[TD 429] {symbol} sleeping 62s...")
            time.sleep(62)
            continue
        if data.get("status") != "ok" or "values" not in data:
            print(f"[TD SKIP] {symbol}: {data.get('message', 'no data')}")
            return pd.DataFrame()
        df = pd.DataFrame(data["values"])
        if df.empty:
            return pd.DataFrame()
        df["datetime"] = pd.to_datetime(df["datetime"], utc=True)
        for c in ("open", "high", "low", "close"):
            df[c] = pd.to_numeric(df[c], errors="coerce")
        df["volume"] = pd.to_numeric(df["volume"], errors="coerce").fillna(0.0) if "volume" in df.columns else 0.0
        df = (
            df.dropna(subset=["open", "high", "low", "close"])
            .sort_values("datetime")
            .drop_duplicates("datetime")
            .reset_index(drop=True)
        )
        return df
    return pd.DataFrame()


def strip_forming_candle(df_1h: pd.DataFrame, now_utc: Optional[datetime] = None) -> pd.DataFrame:
    """
    Closed-Candle Anti-Repaint Guard:
    Drops the trailing 1H candle if it has not yet closed (bar_start + 1h > now_utc).
    """
    if df_1h.empty:
        return df_1h
    if now_utc is None:
        now_utc = datetime.now(timezone.utc)
    cutoff = now_utc - timedelta(hours=1)
    closed = df_1h[df_1h["datetime"] <= cutoff].reset_index(drop=True)
    return closed


def add_indicators(df: pd.DataFrame) -> pd.DataFrame:
    """Adds Wilder ATR(14), EMA(13), EMA(55), Wilder ADX(14), Volume MA(20), and ATR median(50)."""
    df = df.copy()
    prev_c = df["close"].shift(1)
    prev_h = df["high"].shift(1)
    prev_l = df["low"].shift(1)

    tr = pd.concat(
        [
            df["high"] - df["low"],
            (df["high"] - prev_c).abs(),
            (df["low"] - prev_c).abs(),
        ],
        axis=1,
    ).max(axis=1)
    alpha = 1.0 / 14.0
    df["atr"] = tr.ewm(alpha=alpha, adjust=False).mean()
    df["atr_med50"] = df["atr"].rolling(50, min_periods=15).median()
    df["ema13"] = df["close"].ewm(span=13, adjust=False).mean()
    df["ema55"] = df["close"].ewm(span=55, adjust=False).mean()

    # Wilder ADX(14)
    up_move = df["high"] - prev_h
    down_move = prev_l - df["low"]
    plus_dm = np.where((up_move > down_move) & (up_move > 0), up_move, 0.0)
    minus_dm = np.where((down_move > up_move) & (down_move > 0), down_move, 0.0)
    plus_di = 100.0 * pd.Series(plus_dm, index=df.index).ewm(alpha=alpha, adjust=False).mean() / df["atr"].replace(0, np.nan)
    minus_di = 100.0 * pd.Series(minus_dm, index=df.index).ewm(alpha=alpha, adjust=False).mean() / df["atr"].replace(0, np.nan)
    dx = 100.0 * (plus_di - minus_di).abs() / (plus_di + minus_di).replace(0, np.nan)
    df["adx"] = dx.ewm(alpha=alpha, adjust=False).mean().fillna(20.0)

    if "volume" not in df.columns:
        df["volume"] = 0.0
    df["volume"] = pd.to_numeric(df["volume"], errors="coerce").fillna(0.0)
    df["vol_ma20"] = df["volume"].rolling(20, min_periods=5).mean()
    return df


def resample_htf(df_1h: pd.DataFrame, rule: str) -> pd.DataFrame:
    """Resamples closed 1H candles locally into 4H or 1D bars (zero extra API calls)."""
    if df_1h.empty:
        return pd.DataFrame()
    tmp = df_1h.set_index("datetime")
    htf = (
        tmp.resample(rule, label="left", closed="left")
        .agg({"open": "first", "high": "max", "low": "min", "close": "last", "volume": "sum"})
        .dropna(subset=["open", "high", "low", "close"])
        .reset_index()
    )
    if len(htf) < 15:
        return pd.DataFrame()
    return add_indicators(htf)


def compute_weekly_fib_pivots(df_1h: pd.DataFrame) -> Optional[Dict[str, float]]:
    if df_1h.empty or len(df_1h) < 40:
        return None
    tmp = df_1h.copy()
    iso = tmp["datetime"].dt.isocalendar()
    tmp["yw"] = iso["year"].astype(str) + "-" + iso["week"].astype(str).str.zfill(2)
    weeks = list(dict.fromkeys(tmp["yw"].tolist()))
    if len(weeks) < 2:
        return None
    prev_week = weeks[-2]
    wdf = tmp[tmp["yw"] == prev_week]
    if wdf.empty:
        return None
    h = float(wdf["high"].max())
    l = float(wdf["low"].min())
    c = float(wdf["close"].iloc[-1])
    rng = h - l
    if not np.isfinite(rng) or rng <= 0:
        return None
    p = (h + l + c) / 3.0
    return {
        "prev_week": prev_week,
        "P": p,
        "R1": p + 0.382 * rng,
        "R2": p + 0.618 * rng,
        "R3": p + 1.000 * rng,
        "S1": p - 0.382 * rng,
        "S2": p - 0.618 * rng,
        "S3": p - 1.000 * rng,
    }


def next_opposing_pivot(
    price: float,
    direction: str,
    risk_pts: float,
    pivots: Optional[Dict[str, float]],
) -> Tuple[str, Optional[float], Optional[float]]:
    if not pivots or risk_pts <= 0:
        return "NONE", None, None
    levels = [(k, pivots[k]) for k in ("S3", "S2", "S1", "P", "R1", "R2", "R3")]
    if direction == "BUY":
        ahead = [(k, v) for k, v in levels if v > price]
        if not ahead:
            return "OPEN_SKY", None, None
        lbl, lvl = min(ahead, key=lambda x: x[1] - price)
        return lbl, lvl, (lvl - price) / risk_pts
    else:
        ahead = [(k, v) for k, v in levels if v < price]
        if not ahead:
            return "OPEN_SKY", None, None
        lbl, lvl = min(ahead, key=lambda x: price - x[1])
        return lbl, lvl, (price - lvl) / risk_pts


def _apply_common_scoring(
    base_score: int,
    df_1h: pd.DataFrame,
    df_4h: pd.DataFrame,
    df_1d: pd.DataFrame,
    direction: str,
    entry_px: float,
    sl_px: float,
    pivots: Optional[Dict[str, float]],
    soft_penalties: Dict[str, int],
) -> Tuple[int, Dict]:
    """Computes confluence bonuses + soft chop/pivot/volume penalties (0-100)."""
    last_1h = df_1h.iloc[-1]
    last_4h = df_4h.iloc[-1]
    adx_4h = float(last_4h["adx"]) if np.isfinite(last_4h["adx"]) else 20.0
    sep_4h_atr = abs(float(last_4h["ema13"]) - float(last_4h["ema55"])) / max(float(last_4h["atr"]), 1e-9)

    risk_pts = abs(entry_px - sl_px)
    piv_lbl, piv_lvl, piv_dist_r = next_opposing_pivot(entry_px, direction, risk_pts, pivots)

    vol = float(last_1h["volume"])
    vol_ma = float(last_1h["vol_ma20"]) if np.isfinite(last_1h["vol_ma20"]) else 0.0
    has_vol = vol > 0 and vol_ma > 0
    vol_ratio = (vol / vol_ma) if has_vol else 1.0

    # Daily alignment bonus (+6)
    daily_aligned = False
    if not df_1d.empty:
        d_last = df_1d.iloc[-1]
        daily_aligned = (
            (float(d_last["close"]) > float(d_last["ema55"]))
            if direction == "BUY"
            else (float(d_last["close"]) < float(d_last["ema55"]))
        )

    score = base_score
    notes = []

    if daily_aligned:
        score += 6
        notes.append("1D aligned (+6)")

    if sep_4h_atr >= 0.45:
        score += 5
        notes.append(f"4H EMA fan {sep_4h_atr:.2f} ATR (+5)")

    if adx_4h < 18.0 and sep_4h_atr < 0.35:
        pen = int(soft_penalties.get("adx_4h_below_18", -10))
        score += pen
        notes.append(f"4H chop ADX={adx_4h:.1f} ({pen})")
    elif adx_4h >= 25.0:
        score += 4
        notes.append(f"Strong 4H ADX={adx_4h:.1f} (+4)")

    if piv_dist_r is not None and piv_dist_r < 1.50:
        pen = int(soft_penalties.get("opposing_weekly_pivot_under_1_5r", -10))
        score += pen
        notes.append(f"Pivot wall {piv_lbl} at {piv_dist_r:.2f}R ({pen})")
    elif piv_lbl == "OPEN_SKY" or (piv_dist_r is not None and piv_dist_r >= 2.50):
        score += 5
        notes.append(f"Clear pivot runway ({piv_lbl}, +5)")

    if has_vol:
        if vol_ratio >= 1.15:
            score += 5
            notes.append(f"Vol {vol_ratio:.2f}x MA20 (+5)")
        elif vol_ratio < 0.85:
            pen = int(soft_penalties.get("volume_below_ma20", -8))
            score += pen
            notes.append(f"Thin Vol {vol_ratio:.2f}x MA20 ({pen})")

    score = int(max(0, min(100, score)))
    meta = {
        "adx_4h": round(adx_4h, 1),
        "vol_ratio": round(vol_ratio, 2),
        "has_volume": has_vol,
        "daily_aligned": daily_aligned,
        "pivot_label": piv_lbl,
        "pivot_level": piv_lvl,
        "pivot_dist_r": round(piv_dist_r, 2) if piv_dist_r is not None else None,
        "score_notes": notes,
    }
    return score, meta


def _check_atr_spike(df_1h: pd.DataFrame, max_mult: float) -> Tuple[bool, float]:
    last = df_1h.iloc[-1]
    atr = float(last["atr"])
    med = float(last["atr_med50"]) if np.isfinite(last["atr_med50"]) and last["atr_med50"] > 0 else atr
    ratio = atr / max(med, 1e-9)
    return (ratio > max_mult), round(ratio, 2)


def detect_ema55_retest(
    symbol: str,
    df_1h: pd.DataFrame,
    df_4h: pd.DataFrame,
    df_1d: pd.DataFrame,
    pivots: Optional[Dict[str, float]],
    guardrails: Dict,
    soft_penalties: Dict,
) -> Optional[Dict]:
    """Strategy 3: 4H trend bias + 1H fresh EMA55 pullback (touch count <= 2) + rejection close."""
    if len(df_1h) < 70 or len(df_4h) < 20:
        return None
    spiked, atr_ratio = _check_atr_spike(df_1h, float(guardrails.get("max_atr_spike_mult", 2.20)))
    if spiked:
        return None

    last_4h = df_4h.iloc[-1]
    c4, e13_4, e55_4 = float(last_4h["close"]), float(last_4h["ema13"]), float(last_4h["ema55"])
    if c4 > e55_4 and e13_4 > e55_4:
        direction = "BUY"
    elif c4 < e55_4 and e13_4 < e55_4:
        direction = "SELL"
    else:
        return None

    last = df_1h.iloc[-1]
    o, h, l, c = float(last["open"]), float(last["high"]), float(last["low"]), float(last["close"])
    e13, e55, atr = float(last["ema13"]), float(last["ema55"]), float(last["atr"])
    if not np.isfinite(atr) or atr <= 0:
        return None

    tol = 0.25 * atr
    # Check touch freshness over last 24 1H bars (prevent exhausted 3rd+ retest)
    recent = df_1h.iloc[-25:-1]
    max_touches = int(guardrails.get("ema55_max_touch_count", 2))

    if direction == "BUY":
        if not (e13 >= e55 - 0.10 * atr):
            return None
        touched = (l <= e55 + tol) and (l >= e55 - 1.10 * atr)
        rejected = (c > e55) and (c > o) and ((c - l) >= 0.45 * max(h - l, 1e-9))
        if not (touched and rejected):
            return None
        prior_touches = int(((recent["low"] <= recent["ema55"] + tol) & (recent["close"] > recent["ema55"])).sum())
        if prior_touches > max_touches:
            return None
        swing_low = float(df_1h["low"].iloc[-6:].min())
        sl_px = swing_low - 0.25 * atr
    else:
        if not (e13 <= e55 + 0.10 * atr):
            return None
        touched = (h >= e55 - tol) and (h <= e55 + 1.10 * atr)
        rejected = (c < e55) and (c < o) and ((h - c) >= 0.45 * max(h - l, 1e-9))
        if not (touched and rejected):
            return None
        prior_touches = int(((recent["high"] >= recent["ema55"] - tol) & (recent["close"] < recent["ema55"])).sum())
        if prior_touches > max_touches:
            return None
        swing_high = float(df_1h["high"].iloc[-6:].max())
        sl_px = swing_high + 0.25 * atr

    risk_pts = abs(c - sl_px)
    if risk_pts < 0.40 * atr or risk_pts > 3.20 * atr:
        return None

    base_score = 72
    if prior_touches <= 1:
        base_score += 4
    score, meta = _apply_common_scoring(base_score, df_1h, df_4h, df_1d, direction, c, sl_px, pivots, soft_penalties)
    meta["score_notes"].append(f"EMA55 touch #{prior_touches + 1} | ATR {atr_ratio}x med")

    return {
        "symbol": symbol,
        "strategy": "EMA55_RETEST",
        "direction": direction,
        "bar_utc": last["datetime"].strftime("%Y-%m-%dT%H:%M:%SZ"),
        "entry_market": c,
        "candle_open": o,
        "candle_high": h,
        "candle_low": l,
        "sl_price": sl_px,
        "atr_1h": atr,
        "score": score,
        **meta,
    }


def detect_smc_ob_fvg(
    symbol: str,
    df_1h: pd.DataFrame,
    df_4h: pd.DataFrame,
    df_1d: pd.DataFrame,
    pivots: Optional[Dict[str, float]],
    guardrails: Dict,
    soft_penalties: Dict,
) -> Optional[Dict]:
    """
    Strategy 1 (SMC OB/FVG):
      - 4H bias aligned
      - External-swing Premium/Discount (<50% BUY, >50% SELL) + OTE (61.8%-78.6%) bonus
      - Unmitigated 1H FVG or opposing Order Block mitigation (touches <= 1)
      - Reaction close in trend direction with volume >= 1.0x MA20 (when broker volume available)
    """
    if len(df_1h) < 70 or len(df_4h) < 20:
        return None
    spiked, atr_ratio = _check_atr_spike(df_1h, float(guardrails.get("max_atr_spike_mult", 2.20)))
    if spiked:
        return None

    last_4h = df_4h.iloc[-1]
    c4, e55_4 = float(last_4h["close"]), float(last_4h["ema55"])
    direction = "BUY" if c4 > e55_4 else "SELL"

    # External swing range from recent 20 4H bars (~3.3 days)
    ext_win = df_4h.iloc[-20:]
    ext_hi = float(ext_win["high"].max())
    ext_lo = float(ext_win["low"].min())
    ext_rng = ext_hi - ext_lo
    if ext_rng <= 0:
        return None

    last = df_1h.iloc[-1]
    o, h, l, c = float(last["open"]), float(last["high"]), float(last["low"]), float(last["close"])
    atr = float(last["atr"])
    if not np.isfinite(atr) or atr <= 0:
        return None

    # Volume confirmation gate (if feed provides tick volume)
    vol = float(last["volume"])
    vol_ma = float(last["vol_ma20"]) if np.isfinite(last["vol_ma20"]) else 0.0
    if vol > 0 and vol_ma > 0 and vol < vol_ma:
        return None

    # Premium/Discount + OTE check (Strategy 1 SMC only)
    if direction == "BUY":
        retrace_depth = (ext_hi - l) / ext_rng
        if retrace_depth < 0.50:
            return None  # Must be in Discount (<50% of external swing)
        in_ote = 0.618 <= retrace_depth <= 0.786
    else:
        retrace_depth = (h - ext_lo) / ext_rng
        if retrace_depth < 0.50:
            return None  # Must be in Premium (>50% of external swing)
        in_ote = 0.618 <= retrace_depth <= 0.786

    # Locate most recent valid unmitigated 1H OB/FVG zone within last 30 bars
    look = df_1h.iloc[-32:-2].reset_index(drop=True)
    zone_lo, zone_hi = None, None
    for i in range(len(look) - 3, 0, -1):
        b0, b1, b2 = look.iloc[i], look.iloc[i + 1], look.iloc[i + 2]
        if direction == "BUY":
            # Bullish FVG (b2.low > b0.high) or bullish OB (bearish b0 followed by strong bullish displacement b1)
            fvg_ok = float(b2["low"]) > float(b0["high"])
            ob_ok = (float(b0["close"]) < float(b0["open"])) and ((float(b1["close"]) - float(b1["open"])) >= 1.0 * atr)
            if fvg_ok or ob_ok:
                zlo = float(b0["low"])
                zhi = float(b2["low"]) if fvg_ok else float(b0["high"])
                # Verify unmitigated until current candle (<=1 prior touch)
                sub = look.iloc[i + 3:]
                touches = int((sub["low"] <= zhi).sum()) if not sub.empty else 0
                if touches <= 1 and (l <= zhi) and (c > zhi) and (c > o):
                    zone_lo, zone_hi = zlo, zhi
                    break
        else:
            fvg_ok = float(b2["high"]) < float(b0["low"])
            ob_ok = (float(b0["close"]) > float(b0["open"])) and ((float(b1["open"]) - float(b1["close"])) >= 1.0 * atr)
            if fvg_ok or ob_ok:
                zhi = float(b0["high"])
                zlo = float(b2["high"]) if fvg_ok else float(b0["low"])
                sub = look.iloc[i + 3:]
                touches = int((sub["high"] >= zlo).sum()) if not sub.empty else 0
                if touches <= 1 and (h >= zlo) and (c < zlo) and (c < o):
                    zone_lo, zone_hi = zlo, zhi
                    break

    if zone_lo is None or zone_hi is None:
        return None

    sl_px = (min(l, zone_lo) - 0.20 * atr) if direction == "BUY" else (max(h, zone_hi) + 0.20 * atr)
    risk_pts = abs(c - sl_px)
    if risk_pts < 0.40 * atr or risk_pts > 3.20 * atr:
        return None

    base_score = 74 + (6 if in_ote else 0)
    score, meta = _apply_common_scoring(base_score, df_1h, df_4h, df_1d, direction, c, sl_px, pivots, soft_penalties)
    zone_tag = f"OTE ({retrace_depth*100:.0f}%)" if in_ote else f"{'Discount' if direction=='BUY' else 'Premium'} ({retrace_depth*100:.0f}%)"
    meta["score_notes"].append(f"SMC OB/FVG {zone_tag} | ATR {atr_ratio}x med")

    return {
        "symbol": symbol,
        "strategy": "SMC_OB_FVG",
        "direction": direction,
        "bar_utc": last["datetime"].strftime("%Y-%m-%dT%H:%M:%SZ"),
        "entry_market": c,
        "candle_open": o,
        "candle_high": h,
        "candle_low": l,
        "sl_price": sl_px,
        "atr_1h": atr,
        "score": score,
        **meta,
    }


def detect_frvp_1h(
    symbol: str,
    df_1h: pd.DataFrame,
    df_4h: pd.DataFrame,
    df_1d: pd.DataFrame,
    pivots: Optional[Dict[str, float]],
    guardrails: Dict,
    soft_penalties: Dict,
) -> Optional[Dict]:
    """Strategy 2: 1H Fixed-Range Volume Profile (48-bar VAH/VAL rejection) — Gold after 4 PM IST."""
    if len(df_1h) < 60 or len(df_4h) < 15:
        return None
    spiked, atr_ratio = _check_atr_spike(df_1h, float(guardrails.get("max_atr_spike_mult", 2.20)))
    if spiked:
        return None

    win = df_1h.iloc[-49:-1]
    lo_all = float(win["low"].min())
    hi_all = float(win["high"].max())
    if hi_all <= lo_all:
        return None

    # 24-bin volume-weighted price profile (fallback to uniform weight if tick vol absent)
    bins = np.linspace(lo_all, hi_all, 25)
    mids = 0.5 * (bins[:-1] + bins[1:])
    weights = win["volume"].values.copy()
    if np.sum(weights) <= 0:
        weights = np.ones(len(win))
    hist, _ = np.histogram(win["close"].values, bins=bins, weights=weights)
    poc_idx = int(np.argmax(hist))
    total_v = float(np.sum(hist))
    if total_v <= 0:
        return None

    # 70% Value Area expansion around POC
    lo_i = hi_i = poc_idx
    cum = float(hist[poc_idx])
    while cum < 0.70 * total_v and (lo_i > 0 or hi_i < len(hist) - 1):
        left_v = float(hist[lo_i - 1]) if lo_i > 0 else -1.0
        right_v = float(hist[hi_i + 1]) if hi_i < len(hist) - 1 else -1.0
        if left_v >= right_v and lo_i > 0:
            lo_i -= 1
            cum += left_v
        elif hi_i < len(hist) - 1:
            hi_i += 1
            cum += right_v
        else:
            break
    val = float(bins[lo_i])
    vah = float(bins[hi_i + 1])
    poc = float(mids[poc_idx])

    last = df_1h.iloc[-1]
    o, h, l, c = float(last["open"]), float(last["high"]), float(last["low"]), float(last["close"])
    atr = float(last["atr"])
    if not np.isfinite(atr) or atr <= 0:
        return None

    tol = 0.25 * atr
    if (l <= val + tol) and (c > val) and (c > o) and (poc > c):
        direction = "BUY"
        sl_px = min(l, val) - 0.25 * atr
    elif (h >= vah - tol) and (c < vah) and (c < o) and (poc < c):
        direction = "SELL"
        sl_px = max(h, vah) + 0.25 * atr
    else:
        return None

    risk_pts = abs(c - sl_px)
    if risk_pts < 0.40 * atr or risk_pts > 2.80 * atr:
        return None

    base_score = 74
    score, meta = _apply_common_scoring(base_score, df_1h, df_4h, df_1d, direction, c, sl_px, pivots, soft_penalties)
    meta["score_notes"].append(f"FRVP VAL/VAH rejection (POC {poc:.2f}) | ATR {atr_ratio}x med")

    return {
        "symbol": symbol,
        "strategy": "FRVP_1H",
        "direction": direction,
        "bar_utc": last["datetime"].strftime("%Y-%m-%dT%H:%M:%SZ"),
        "entry_market": c,
        "candle_open": o,
        "candle_high": h,
        "candle_low": l,
        "sl_price": sl_px,
        "atr_1h": atr,
        "score": score,
        **meta,
    }


def scan_symbol_setups(
    symbol: str,
    df_1h_raw: pd.DataFrame,
    policy: Dict,
    now_utc: Optional[datetime] = None,
) -> List[Dict]:
    """Strips forming bar, resamples 4H/1D locally, and runs allowed strategies for `symbol`."""
    df_1h = strip_forming_candle(df_1h_raw, now_utc=now_utc)
    if len(df_1h) < 70:
        return []
    df_1h = add_indicators(df_1h)
    df_4h = resample_htf(df_1h, "4h")
    df_1d = resample_htf(df_1h, "1D")
    if df_4h.empty:
        return []

    pivots = compute_weekly_fib_pivots(df_1h)
    guardrails = policy.get("global_guardrails", {})
    soft_penalties = policy.get("soft_score_penalties", {})
    pair_cfg = policy.get("pair_strategy_matrix", {}).get(symbol, {})

    candidates = []
    if pair_cfg.get("EMA55_RETEST", {}).get("status") in ("ALLOW", "TOGGLE_ETH"):
        sig = detect_ema55_retest(symbol, df_1h, df_4h, df_1d, pivots, guardrails, soft_penalties)
        if sig:
            candidates.append(sig)
    if pair_cfg.get("SMC_OB_FVG", {}).get("status") == "ALLOW":
        sig = detect_smc_ob_fvg(symbol, df_1h, df_4h, df_1d, pivots, guardrails, soft_penalties)
        if sig:
            candidates.append(sig)
    if pair_cfg.get("FRVP_1H", {}).get("status") == "ALLOW":
        sig = detect_frvp_1h(symbol, df_1h, df_4h, df_1d, pivots, guardrails, soft_penalties)
        if sig:
            candidates.append(sig)

    return candidates
