# Offline Kraken trade-history import

`scripts/import_kraken_trade_history.py` converts already-downloaded Kraken
public trade CSV files into OHLCV CSVs accepted by
`src.historical_backtest.load_ohlcv`. It is offline-only: it does not download
the archive, call an exchange, or access the trading cluster.

First obtain and checksum the desired source files using Kraken's official
[downloadable historical market data](https://support.kraken.com/hc/en-us/articles/360047543791-Downloadable-historical-market-data-faq).
Then map each file explicitly to its market and base asset:

```bash
python -m scripts.import_kraken_trade_history \
  --trade-csv ADA/EUR=/data/kraken/ada-eur.csv \
  --trade-csv ETH/EUR=/data/kraken/eth-eur.csv \
  --timeframe-minutes 60 \
  --output /data/research/kraken-eur-1h.csv
```

The official trade CSV columns include `timestamp`, `price`, and `volume`; other
trade fields are ignored. Timestamp parsing accepts ISO-8601 and Unix seconds,
milliseconds, microseconds, or nanoseconds. `--timestamp-unit` can force an
explicit unit when auto-detection is not appropriate.

Output columns are `timestamp,coin,open,high,low,close,volume`, with UTC bar
start timestamps. Trades are aggregated in source order using decimal
arithmetic. Empty intervals are **not filled**: the sidecar
`<output>.manifest.json` records per-market source checksums, coverage, candle
counts, and missing-bar counts. Inspect those gaps before replay/training; do
not treat sparse rows as a continuous time grid. Existing output files are
preserved unless `--overwrite` is explicitly supplied.

The full trade archive is large. Download, extraction, and conversion belong
on a development workstation or dedicated data worker, never on a host that is
actively running the TradingBot or market recorder. The Kraken REST OHLC
endpoint is separately limited to its most recent 720 committed bars, so it
cannot replace the bulk archive for long lookback periods.