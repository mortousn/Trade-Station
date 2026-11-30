# Trade risk monitor (read-only)

Small cron-friendly script for the German VPS (`185.202.113.139`). It **reads** local trade-station state and writes `risk.json` plus a one-line `status.txt`. It does **not** place orders, change strategy parameters, or write anything under `/opt/trade-station`.

## Outputs

| File | Path (default) |
|------|----------------|
| `risk.json` | `/var/lib/trade-risk/risk.json` |
| `status.txt` | `/var/lib/trade-risk/status.txt` |

Override with `output_dir` in `limits.json`, `TRADE_RISK_OUTPUT_DIR`, or `--output-dir`.

## Install (Admin / Wallex)

1. Copy this directory to a path **outside** `/opt/trade-station`, for example `/opt/trade-risk` or `/usr/local/lib/trade-risk`.
2. Copy `limits.json.example` to `limits.json` beside `risk_monitor.py` and adjust limits (use the string `"unknown"` when a limit is not yet defined).
3. Set `state_path` in `limits.json` to the existing local trade-station state JSON (read-only).
4. Create the output directory and permissions:

   ```bash
   sudo install -d -o root -g root -m 0750 /var/lib/trade-risk
   ```

5. Install cron (every 5 minutes):

   ```cron
   */5 * * * * /usr/bin/python3 /opt/trade-risk/risk_monitor.py --limits /opt/trade-risk/limits.json >>/var/log/trade-risk.log 2>&1
   ```

   Adjust paths to match where you installed the files.

6. Optional wake on breach: set `wake_hook` in `limits.json` to an **already configured** HTTP endpoint, or set env `TRADE_RISK_WAKE_HOOK` in the cron wrapper. If unset, only the output files are updated.

## Configuration (`limits.json`)

| Key | Meaning |
|-----|---------|
| `max_drawdown_pct` | Max drawdown from peak equity (%) |
| `max_daily_loss_pct` | Max daily loss vs session start equity (%) |
| `max_exposure_per_asset_pct` | Max notional per asset vs equity (%) |
| `max_position_size` | Max single position notional; `"unknown"` to skip enforcement |
| `bag1_limit_distance` / `bag6_limit_distance` | Minimum headroom to bag limits (from state); `"unknown"` reports margin/distance only |
| `main_floor` | Minimum MAIN wallet balance; `"unknown"` to skip |
| `stop_loss_required` | `true` / `false` / `"unknown"` |
| `stale_data_max_minutes` / `heartbeat_max_minutes` | Staleness thresholds; `"unknown"` still reports ages |
| `state_path` | Local JSON state file (default `/opt/trade-station/var/state.json`) — **read only** |
| `output_dir` | Default `/var/lib/trade-risk` |
| `wake_hook` | Optional POST URL on breach; `null` to disable |

## State file shape (read-only)

The script accepts flexible keys; typical structure:

```json
{
  "heartbeat_ts": "ISO8601",
  "data_ts": "ISO8601",
  "account": {
    "equity": 100000,
    "peak_equity": 102000,
    "daily_start_equity": 100300,
    "main_balance": 45000
  },
  "bags": {
    "bag1": { "margin": 1200, "limit": 5000, "distance_to_limit": 3800 },
    "bag6": { "margin": 800, "limit": 3000, "distance_to_limit": 2200 }
  },
  "positions": [
    { "asset": "BTC", "notional_usd": 19000, "stop_loss": true }
  ]
}
```

Aliases such as `last_heartbeat`, `open_positions`, `size_usd`, and `has_stop_loss` are also recognized.

## `risk.json` schema

```json
{
  "ts": "2026-11-30T04:25:00Z",
  "ts_tehran": "2026-11-30T07:55:00+03:30",
  "status": "ok|breach|unknown|stale",
  "checks": [
    { "name": "drawdown_pct", "value": 1.2, "limit": 5, "status": "ok|breach|unknown" }
  ],
  "breaches": []
}
```

`status.txt` examples:

- `OK dd=1.2% daily=-0.3% maxExp=22%`
- `BREACH drawdown_pct,daily_pnl_pct`
- `UNKNOWN dd=1.2% daily=-0.3%` (limits missing or state incomplete)

## Dry-run (dev / CI)

Uses `fixtures/state_ok.json` and writes to `/tmp/trade-risk-dry-run` unless `--output-dir` is set:

```bash
python3 trade-risk/risk_monitor.py --dry-run --limits trade-risk/limits.json.example
```

## Tests

```bash
python3 -m unittest discover -s trade-risk -p 'test_*.py'
```

## Exit codes

| Code | Meaning |
|------|---------|
| 0 | `ok` |
| 1 | `breach` |
| 2 | `unknown` or `stale` |

## Security

- No API keys or credentials in this package.
- No writes under `/opt/trade-station`.
- No trading or exchange order endpoints.