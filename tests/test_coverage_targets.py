import importlib.util
import json
import sys
import types
from pathlib import Path

import pandas as pd

ROOT = Path(__file__).resolve().parents[1]


def _load_optional_module(name: str, path: Path):
    spec = importlib.util.spec_from_file_location(name, path)
    assert spec is not None and spec.loader is not None
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


def test_compare_simulation_script_utility_functions():
    module = _load_optional_module(
        "compare_simulation_regimes_under_test",
        ROOT / "scripts/compare_simulation_regimes.py",
    )

    assert module._parse_csv(" BTC, eth ,,SOL ") == ["BTC", "ETH", "SOL"]
    assert module._format_rsi(None) == "n/a"
    assert module._format_rsi("55.25") == "55.2"
    assert module._format_rsi("not-a-number") == "n/a"
    assert module._has_valid_number("12.5") is True
    assert module._has_valid_number(float("inf")) is False


def test_check_live_staging_readiness_text_and_json(monkeypatch, capsys):
    module = _load_optional_module(
        "check_live_staging_readiness_under_test",
        ROOT / "scripts/check_live_staging_readiness.py",
    )

    class Check:
        name = "test_check"
        passed = True
        detail = "healthy"

        def to_dict(self):
            return {"name": self.name, "passed": self.passed, "detail": self.detail}

    monkeypatch.setattr(module, "load_dotenv", lambda: None)
    monkeypatch.setattr(module, "run_staging_readiness", lambda: [Check()])
    monkeypatch.setattr(module, "readiness_ready", lambda checks: True)

    assert module.main(["--json"]) == 0
    payload = json.loads(capsys.readouterr().out)
    assert payload["ready"] is True

    assert module.main([]) == 0
    assert "Live staging readiness: READY" in capsys.readouterr().out


def test_daily_readiness_script_text_json_and_output_files(tmp_path, monkeypatch):
    module = _load_optional_module(
        "daily_readiness_report_under_test",
        ROOT / "scripts/daily_readiness_report.py",
    )

    report = {
        "generated_at_utc": "2026-12-14T12:00:00+00:00",
        "target_date": "2026-12-16",
        "ready": False,
        "items": [{"passed": False, "name": "target", "detail": "missing"}],
        "market": {"present": False, "fresh": False, "gap_minutes": 5, "collection_days": 1.0},
    }
    monkeypatch.setattr(module, "build_daily_readiness", lambda now: report)

    out_json = tmp_path / "readiness.json"
    out_text = tmp_path / "readiness.txt"
    assert module.main(["--json", "--output-json", str(out_json), "--output-txt", str(out_text)]) == 1
    assert json.loads(out_json.read_text())["ready"] is False
    assert "NOT READY" in out_text.read_text()

    text = module._text(report)
    assert "Daily Trading Readiness" in text
    assert "Missing candle minutes: 5" in text


def test_daily_readiness_script_ready_and_text(monkeypatch, capsys):
    module = _load_optional_module(
        "daily_readiness_report_extra_under_test",
        ROOT / "scripts/daily_readiness_report.py",
    )

    report = {
        "generated_at_utc": "2026-12-14T12:00:00+00:00",
        "target_date": "2026-12-16",
        "ready": True,
        "items": [{"passed": True, "name": "target", "detail": "ready"}],
        "market": {"present": True, "fresh": True, "gap_minutes": 0, "collection_days": 4.0},
    }
    monkeypatch.setattr(module, "build_daily_readiness", lambda now: report)

    assert module.main([]) == 0
    output = capsys.readouterr().out
    assert "Daily Trading Readiness" in output
    assert "Status: READY" in output


def test_prune_jsonl_store_script_override_and_disabled_paths(monkeypatch):
    module = _load_optional_module(
        "prune_jsonl_stores_under_test",
        ROOT / "scripts/prune_jsonl_stores.py",
    )

    rule = module.StoreRetention("news", "data/news.jsonl", 30, 100)
    overridden = module._apply_overrides(rule, "run/news.jsonl", 10, 20)
    assert overridden.path == "run/news.jsonl"
    assert overridden.days == 10
    assert overridden.min_records == 20


def test_train_trading_model_pure_preparation(monkeypatch, tmp_path):
    fake_modules = {}

    class FakeDataset:
        @classmethod
        def from_dict(cls, data):
            return cls(data)

        def __init__(self, data):
            self.data = data

        def __len__(self):
            return len(self.data["text"])

    fake_modules["datasets"] = types.SimpleNamespace(Dataset=FakeDataset)

    for name in (
        "torch", "peft", "sklearn", "sklearn.preprocessing",
        "transformers", "trl",
    ):
        fake_modules[name] = types.ModuleType(name)

    fake_modules["sklearn"].preprocessing = fake_modules["sklearn.preprocessing"]
    fake_modules["torch"].cuda = types.SimpleNamespace(is_available=lambda: False)
    fake_modules["sklearn.preprocessing"].MinMaxScaler = type(
        "MinMaxScaler",
        (),
        {"fit_transform": lambda self, values: values},
    )
    fake_modules["peft"].LoraConfig = lambda **kwargs: kwargs
    fake_modules["peft"].prepare_model_for_kbit_training = lambda model: model
    fake_modules["transformers"].AutoModelForCausalLM = type("AutoModel", (), {})
    fake_modules["transformers"].AutoTokenizer = type("AutoTokenizer", (), {})
    fake_modules["transformers"].BitsAndBytesConfig = lambda **kwargs: kwargs
    fake_modules["transformers"].TrainingArguments = lambda **kwargs: kwargs
    fake_modules["trl"].SFTTrainer = type("SFTTrainer", (), {})

    saved_modules = {name: sys.modules.get(name) for name in fake_modules}
    sys.modules.update(fake_modules)
    try:
        module = _load_optional_module(
            "train_trading_model_under_test",
            ROOT / "scripts/../src/train_trading_model.py",
        )

        frame = pd.DataFrame(
            {
                "timestamp": ["2026-12-14T10:00:00Z"] * 4,
                "coin": ["BTC"] * 4,
                "close": [100.0, 101.0, 99.0, 102.0],
                "rsi": [25.0, 35.0, 75.0, 50.0],
                "sma_50": [99.0, 100.0, 100.0, 101.0],
            }
        )
        data_path = tmp_path / "training.csv"
        frame.to_csv(data_path, index=False)

        prepared = module.load_and_preprocess_data(str(data_path))
        assert prepared is not None
        assert set(prepared["label"]) <= {"kaufen", "verkaufen", "halten"}

        row = prepared.iloc[0].to_dict()
        prompt = module.create_prompt(row)
        assert "kaufen" in prompt or "verkaufen" in prompt or "halten" in prompt

        dataset = module.prepare_dataset(prepared)
        assert dataset is not None
    finally:
        for name, previous in saved_modules.items():
            if previous is None:
                sys.modules.pop(name, None)
            else:
                sys.modules[name] = previous


def test_prune_jsonl_store_main_disabled(monkeypatch, capsys):
    module = _load_optional_module(
        "prune_jsonl_stores_main_under_test",
        ROOT / "scripts/prune_jsonl_stores.py",
    )
    monkeypatch.setattr(module, "env_flag", lambda *_args: False)

    assert module.main([]) == module.EXIT_DISABLED
    assert "Retention is disabled" in capsys.readouterr().err


def test_compare_simulation_script_summarizes_fake_bot(monkeypatch):
    module = _load_optional_module(
        "compare_simulation_regimes_extra_under_test",
        ROOT / "scripts/compare_simulation_regimes.py",
    )

    class FakeBot:
        def __init__(self):
            class Config:
                base_currency = "EUR"
                max_open_trades = 2
                min_entry_score = 60
                top_n_for_analysis = 2
                fallback_min_score = 40
                fallback_max_rsi = 65
                force_fill_min_score = 35
                enable_fallback_entry = True
                defensive_entry_mode_enabled = False
                force_fill_slots = True
                exit_on_downtrend = True

            class Portfolio:
                def __init__(self):
                    self.open_trades = {"ETH/EUR": {}}
                    self.holdings = {"BTC/EUR": {}}

            self.config = Config()
            self.portfolio = Portfolio()

        def _get_market_data(self):
            return {"BTC/EUR": {}}

        def _analyze_markets(self, _market):
            return {
                "BTC/EUR": {"recommendation": "BUY", "score": 70, "rsi": 50, "price": 100.0},
                "ETH/EUR": {"recommendation": "HOLD", "score": 50, "rsi": 55, "price": 200.0},
            }

        def _passes_downtrend_reversal_filter(self, _data):
            return True, "eligible"

        def _passes_uptrend_entry_filter(self, _data):
            return True, "eligible"

        def _entry_market_mode(self, _analysis):
            return "normal"

    monkeypatch.setattr(module, "_build_bot", lambda **_kwargs: FakeBot())
    summary = module._summarize_regime("uptrend", 42, 5, ["BTC", "ETH"])

    assert summary["regime"] == "uptrend"
    assert summary["entry_mode"] == "normal"


def test_prune_jsonl_store_main_dry_run(monkeypatch, capsys):
    module = _load_optional_module(
        "prune_jsonl_stores_dry_run_under_test",
        ROOT / "scripts/prune_jsonl_stores.py",
    )

    monkeypatch.setattr(module, "env_flag", lambda *_args: True)
    monkeypatch.setattr(module, "resolve_backups", lambda: 2)
    monkeypatch.setattr(module, "resolve_news_retention", lambda: module.StoreRetention("news", "data/news.jsonl", 30, 100))
    monkeypatch.setattr(module, "resolve_verdict_retention", lambda: module.StoreRetention("verdict", "run/verdicts.jsonl", 30, 100))
    monkeypatch.setattr(module, "resolve_fill_retention", lambda: module.StoreRetention("fill", "run/fills.jsonl", 30, 100))
    monkeypatch.setattr(module, "prune_jsonl_store", lambda rule, **kwargs: {
        "enabled": True, "reason": "dry_run", "scanned": 10, "pruned": 1, "kept": 9,
        "malformed": 0, "undated": 0, "bytes": 100, "error": "",
    })

    assert module.main(["--dry-run", "--no-report"]) == module.EXIT_PRUNED
    assert "would prune" in capsys.readouterr().out
