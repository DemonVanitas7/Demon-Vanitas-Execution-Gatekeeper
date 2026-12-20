# Repo 3 — Demon Vanitas Execution & Gatekeeper (v3 — Upgrade A: Balanced Core-6)

Upgraded live signal scanner and prop-firm execution gatekeeper built from the 23-month Repo 2 clean expectancy audit. Runs at `:02` past every London/NY active hour (5 minutes before Repo 4's `:07` Trade CEO check).

## What's New in Repo 3 v3 (Upgrade A)
1. **Strict `Pair × Strategy` Whitelist (`config/gate_policy.json`):**
   - **Active Core-5 (Default):** `XAU/USD EMA55` (+20.80R), `XAU/USD FRVP` (after 4:00 PM IST), `GBP/JPY EMA55` (+15.25R), `EUR/USD EMA55` (+2.89R), `EUR/USD SMC` (+3.68R), and `GBP/USD SMC` (+9.69R, A+ score >= 82).
   - **Hard Blocked:** `GBP/USD EMA55` (-18.82R, 8.3% WR), `GBP/JPY SMC` (-6.59R), `XAU/USD SMC` (-3.73R), `ETH/USD SMC` (-2.56R), all `USD/JPY`, and all `EMA13` entries.
   - **ETH/USD Toggle:** `ALLOW_ETH_EMA55` defaults to `"false"` for prop challenges (flip to `"true"` in `live_scanner.yml` only if your broker's ETH spread tests `<= 12%` of SL).
2. **Uniform `0.50%` Risk Lock (Zero Half-Risk Bug):** Binary `1.0x` (`0.50%`) or `0.0x` (Blocked), with dynamic `1000 / USDJPY` pip valuation, `[SINGLE_TRAIL_ONLY]` flag when lots `< 0.02`, and FTMO 1:30 Swing margin preview.
3. **Slippage-Cutting Alert Payload + One-Tap Repo 4 `/open` Command:** Every alert prints **Market Entry**, **25% Pullback Limit Entry**, **<= 0.30R Anti-Chase Ceiling**, **<= 12% Max Broker Spread**, and a ready-to-paste Repo 4 `/open ...` command.
4. **Soft-Scored Chop & Weekly Pivot Penalties:** Applies `-10` points when `4H ADX < 18` or an opposing Weekly Pivot sits `< 1.50R` away—cutting mid-range chop without starving monthly trade count.
5. **Read-Only Repo 4 Portfolio Sync:** Optionally reads Repo 4's `state/open_positions.json`, `state/account_config.json`, and `memory/lifecycle_ledger.csv` to flag max-2-trade breaches, `> 1.00%` USD/GBP cluster overlap, 2-loss 24H cooldowns, and personal `1.0%` daily stops before you click buy/sell.
6. **Closed-Candle Anti-Repaint & ~75% Lower API Burn:** Strips incomplete forming 1H bars, fetches `1H` only (resamples `4H`/`Daily` locally — just `5` Twelve Data calls per active hour, `~70/day` out of `800/day`), and deduplicates repeat pings via `state/signal_cache.json`.

## Exact GitHub Repository Folder Structure

```text
Demon-Vanitas-Repo3-Execution-Gatekeeper/
├── .github/
│   └── workflows/
│       └── live_scanner.yml         <- Active-session :02 cron + 6h weekend guard, 5m timeout
├── config/
│   └── gate_policy.json             <- Upgrade A Pair x Strategy whitelist & guardrails
├── state/
│   └── signal_cache.json            <- 6h signal deduplication cache
├── Demon_Vanitas_Scanner.py         <- Main orchestrator & Telegram alert formatter
├── market_engine.py                 <- 1H-only fetch, local 4H/1D resample, anti-repaint, 3 strategies
├── gatekeeper.py                    <- Matrix gate, Repo 4 read-only sync, ±1h news, lot/margin math
├── requirements.txt
└── README.md
```

## Required & Optional GitHub Secrets
Add under **Settings → Secrets and variables → Actions**:
1. `TWELVEDATA_API_KEY` *(Required — safely shared with Repo 4: Repo 3 runs at `:02`, Repo 4 at `:07`)*
2. `TELEGRAM_BOT_TOKEN` *(Required — safely shared with Repo 4 since Repo 3 only sends alerts)*
3. `TELEGRAM_CHAT_ID` *(Required)*
4. `REPO4_GITHUB_REPO` *(Optional — format `your-username/your-repo4-name` to enable live cluster/cooldown sync)*
5. `REPO4_READ_TOKEN` *(Optional — only needed if your Repo 4 repository is Private; give it read-only Contents access)*
