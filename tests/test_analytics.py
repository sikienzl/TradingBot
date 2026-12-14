import logging

from src.analytics import PostgresAnalyticsWriter


class FakeConfig:
    analytics_db_enabled = True
    analytics_db_schema = "safe_schema"

    def analytics_db_connect_kwargs(self):
        return {"conninfo": "postgresql://test", "connect_timeout": 1}


class RecordingCursor:
    def __init__(self):
        self.calls = []

    def __enter__(self):
        return self

    def __exit__(self, *_args):
        return False

    def execute(self, sql, params=None):
        self.calls.append((sql, params))


class RecordingConnection:
    closed = False

    def __init__(self):
        self.cursor_instance = RecordingCursor()

    def cursor(self):
        return self.cursor_instance

    def close(self):
        self.closed = True


class FakePsycopg:
    class Error(Exception):
        pass

    def __init__(self):
        self.connection = RecordingConnection()

    def connect(self, **kwargs):
        self.connect_kwargs = kwargs
        return self.connection


def test_identifier_sanitization_and_qualified_table():
    config = FakeConfig()
    config.analytics_db_schema = "bad-schema"
    writer = PostgresAnalyticsWriter(config)

    assert writer._schema == "public"
    assert writer._qualified_table("trade_events") == "public.trade_events"


def test_disabled_writer_never_connects():
    class DisabledConfig(FakeConfig):
        analytics_db_enabled = False

    writer = PostgresAnalyticsWriter(DisabledConfig())
    assert writer._ensure_connection() is False
    assert writer._conn is None


def test_missing_psycopg_disables_writer(monkeypatch, caplog):
    def missing_module(_name):
        raise ImportError("missing psycopg")

    monkeypatch.setattr("src.analytics.importlib.import_module", missing_module)
    writer = PostgresAnalyticsWriter(FakeConfig())

    with caplog.at_level(logging.WARNING):
        assert writer._ensure_connection() is False

    assert "psycopg is unavailable" in caplog.text


def test_connection_error_disables_and_closes(monkeypatch, caplog):
    fake = FakePsycopg()

    def connect(**_kwargs):
        raise fake.Error("database unavailable")

    fake.connect = connect
    monkeypatch.setattr("src.analytics.importlib.import_module", lambda _name: fake)
    writer = PostgresAnalyticsWriter(FakeConfig())

    with caplog.at_level(logging.WARNING):
        assert writer._ensure_connection() is False

    assert writer._conn is None
    assert "Failed to connect" in caplog.text


def test_write_trade_and_snapshot_use_the_analytics_schema(monkeypatch):
    fake = FakePsycopg()
    monkeypatch.setattr("src.analytics.importlib.import_module", lambda _name: fake)
    writer = PostgresAnalyticsWriter(FakeConfig())

    writer.write_trade(
        {"timestamp": "2026-12-14T10:00:00Z", "coin": "BTC/EUR", "action": "BUY"},
        "EUR",
    )
    writer.write_snapshot(
        iteration=1,
        portfolio_value=101.0,
        cash_value=50.0,
        base_currency="EUR",
        dry_run=True,
        holdings={"BTC": 1.0},
        open_trades={},
        analyzed_coins_count=1,
        buy_recommendations_count=0,
    )

    sql = "\n".join(call[0] for call in fake.connection.cursor_instance.calls)
    assert "safe_schema.trade_events" in sql
    assert "safe_schema.portfolio_snapshots" in sql


def test_close_is_idempotent():
    writer = PostgresAnalyticsWriter(FakeConfig())
    fake = RecordingConnection()
    writer._conn = fake
    writer._psycopg = FakePsycopg()

    writer.close()
    writer.close()

    assert writer._conn is None
    assert fake.closed is True
