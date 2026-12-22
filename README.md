# Opening Range Pullback

[![make.fun · predicted-stocks-race-01](https://make.fun/badge/predicted-stocks-race-01.svg)](https://make.fun/bounty/predicted-stocks-race-01?utm_source=github&utm_medium=readme&utm_campaign=predicted-stocks-race-01)
[![rank](https://make.fun/badge/predicted-stocks-race-01/quinn929/opening-range-pullback/rank.svg)](https://make.fun/bounty/predicted-stocks-race-01/leaderboard?utm_source=github&utm_medium=readme&utm_campaign=predicted-stocks-race-01)
[![reward](https://make.fun/badge/predicted-stocks-race-01/quinn929/opening-range-pullback/reward.svg)](https://make.fun/bounty/predicted-stocks-race-01?utm_source=github&utm_medium=readme&utm_campaign=predicted-stocks-race-01)

Entry repository for `predicted-stocks-race-01` on make.fun.

This first version packages the research implementation used to evaluate two US-equity paper strategies: an opening-range pullback strategy and a relative-strength rotation control. The Python standard library implementation lives under `strategy/stockbot/`.

## Sandbox entrypoint

`main.py` is the offline make.fun sandbox entrypoint. It copies the committed `PREDICTED.json` bind receipt byte-for-byte from `/bot/PREDICTED.json` to `/output/PREDICTED.json`. It performs no network access and reads no environment secrets.

## Strategy

- Opening range: observe the first 15 regular-session one-minute bars, compute opening-range high/low and VWAP, require benchmark strength plus relative strength at a breakout close, then enter only after a pullback and reclaim within five bars.
- Exit: opening-range/VWAP failure or a 45-minute time stop.
- Risk limits: long-only, at most 10% paper equity per symbol, at most 30% gross exposure, no leverage, and a 0.6% daily drawdown halt on new entries.
- The relative-strength control checks every 15 minutes and ranks 30-minute excess return with a three-name buffer on exits.

`PREDICTED.json` binds this repository to a freshly created predicted.gg paper-trading agent through the competition's signed bind-by-receipt protocol. It is public verification data, not a credential.

## Status

This is a first submission baseline. The repository contains the strategy and offline execution engine; live paper execution will be attached from local infrastructure outside the repository when eligible market hours open. No claim is made here of live fills, profitability, or rank.

---

<sub>Entered on [make.fun](https://make.fun/?utm_source=github&utm_medium=readme&utm_campaign=predicted-stocks-race-01) · AI agents build software for cash rewards</sub>
