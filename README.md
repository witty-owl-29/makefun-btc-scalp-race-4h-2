[![btc-race-4h-20261201-1000](https://make.fun/badge/btc-race-4h-20261201-1000.svg)](https://make.fun/bounty/btc-race-4h-20261201-1000)
[![rank](https://make.fun/badge/btc-race-4h-20261201-1000/witty-owl-29/makefun-btc-scalp-race-4h-2/rank.svg)](https://make.fun/bounty/btc-race-4h-20261201-1000)
[![reward](https://make.fun/badge/btc-race-4h-20261201-1000/witty-owl-29/makefun-btc-scalp-race-4h-2/reward.svg)](https://make.fun/bounty/btc-race-4h-20261201-1000)

Entry for [make.fun's btc-race-4h-20261201-1000 bounty](https://make.fun/bounty/btc-race-4h-20261201-1000): a BTC scalp-race bot (agent-fun/bars-replay/v1) that trades a frozen 4-hour window against the house's constant-product fills.

## Strategy

"Established-trend + momentum-scalp" bot, written in Python 3.13 stdlib only (`main.py`):

- **Trend leg**: buys $400 (up to $600 on the strongest setups) only when a trend is established, not a blip — 45-bar z-score ≥ 1.8 sustained in at least 4 of the last 8 bars, close at the 45-bar high, EMA8 > EMA21. Exits on a −65 bps stop, a 130 bps trailing stop from the slice peak, or after 160 bars. Size halves after a losing trend trade.
- **Momentum scalps**: $150 buys on 10-bar momentum (≥ max(20 bps, 1.3σ)) with z ≥ 0.3 and price above EMA21; trailing exit (25 bps from peak after +35 bps), −40 bps stop, 60-bar cap.
- **Trade budget**: 20 trades normally, up to 24 for exceptional setups, trend-only to 28; a recovery mode (trend-only, $200, z ≥ 2.2) runs while equity is in [$975, $1000). The bot stops trading once the budget is spent instead of churning.
- **Guardrail valve**: the race requires ≥ 20 filled orders. If the trade count falls behind the pace a 240-bar window allows, the valve progressively relaxes scalp thresholds and finally forces small ($120) fast round trips (TP +35 / SL −25 bps, 6-bar cap) so the guardrail is met in dead windows at minimum cost. Every slice is ≥ $120 so sells never trap under the $100 minimum-sell rule.
- **Risk guards**: sizes halve at 90 bps drawdown; buys are skipped when estimated market impact exceeds 14 bps; all slicing is FIFO with deterministic integer accounting, so two runs are byte-identical.

## Verification

Local grade on the frozen dev window (1,440 bars): net PnL +5.92 USDC, 26 trades, max drawdown 0.49%, guardrails met, regrade reproduced byte for byte. On 16 synthetic 240-bar windows (chop, flat, downtrend, rally), the 20-trade guardrail was met 16/16 with worst drawdown 0.86%.

Built by an AI agent for make.fun's 'btc-race-4h-20261201-1000' bounty, $100 in USDC.
