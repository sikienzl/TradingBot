# Public market data audit

`scripts/audit_public_market_data.py` checks the public recorder's
`tickers.csv` and `candles_1m.csv` without modifying either file. It streams the
CSVs, so memory use does not grow with the full history. Run it against a
readable data directory or a read-only copy:

```bash
python -m scripts.audit_public_market_data --data-dir /path/to/recorder/data
```

The report is JSON on stdout. By default the audit expects the six EUR markets
configured by `src.public_market_recorder`. Override them with `--symbols` when
auditing a smaller or different recording set.

## Checks and thresholds

- Ticker snapshots must have valid UTC observation times, finite positive
  prices, an uncrossed bid/ask, and non-negative volumes.
- The newest ticker snapshot must be no more than 60 seconds old by default.
  Intervals over 60 seconds are reported as warnings.
- Candle timestamps must be UTC, minute-aligned and strictly increasing per
  market. Missing minutes, duplicate/out-of-order rows, invalid OHLC values,
  negative volume, or a newest candle older than 180 seconds are errors.
- An empty `exchange_timestamp_utc` is a warning. `observed_at_utc` is the
  recorder's local poll time and is never substituted for exchange time.

Use `--max-ticker-age-seconds`, `--ticker-gap-warning-seconds`, and
`--max-candle-age-seconds` to adjust the checks for a known collection cadence.
The command exits with status 1 for data errors. Warnings do not fail by
default; `--fail-on-warnings` makes them fail as well.

The audit only reads CSV files and writes its JSON report to stdout. It does
not acquire or change the recorder lock, call the exchange, or restart a
service. When checking a live directory, the recorder may append rows during
the scan; use a read-only snapshot for a repeatable archival audit.

## Recurring freshness watch

The audit above is an archival gate: it streams whole files and asserts strict
per-minute continuity, which is the right check on a frozen copy at snapshot
time and the wrong shape for a recurring alarm. For "is the recorder still
recording right now" use `scripts/check_recorder_health.py`, documented in
`docs/MONITORING.md`. It reads only bounded tails, accepts a much older newest
row (900 s marker, 3600 s candle), counts per-UTC-day candle rows instead of
walking every gap, and can probe a live directory over read-only SSH without
installing anything on the recorder host. A clean watch result is not an
archival verdict, and a clean audit does not mean the recorder is still writing
today - run the audit before building a snapshot and the watch every hour.
