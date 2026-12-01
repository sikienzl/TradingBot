"""Tests for the AutoResearch signal writer split in scripts/update_autoresearch_signal.py."""

from __future__ import annotations

import json
import os
import sys
from datetime import UTC, datetime, timedelta
from types import SimpleNamespace

import pytest

from scripts.update_autoresearch_signal import (
    _as_float,
    _build_arg_parser,
    _build_canonical_payload,
    _build_neutral_payload,
    _build_output_payload,
    _discover_repo_candidates,
    _env_bool,
    _hint_repo_candidates,
    _is_stale,
    _load_json,
    _missing_source_help,
    _normalize_research_payload,
    _parse_timestamp,
    _report_signal,
    _resolve_repo_path,
    _resolve_run_options,
    _resolve_signal_paths,
    _run_command,
    _scan_dev_folder_candidates,
    _suggest_commands,
    _to_float,
    _unique_paths,
    _write_signal_file,
    main,
)


def _fresh_timestamp() -> str:
    return datetime.now(UTC).isoformat()


def _args(**overrides):
    values = {
        "output": "data/research_signal_latest.json",
        "source": "",
        "repo_path": "",
        "command": "",
        "fallback_neutral": False,
        "fallback_reason": "",
        "max_age_minutes": 180,
        "allow_stale": False,
    }
    values.update(overrides)
    return SimpleNamespace(**values)


def _clear_autoresearch_env(monkeypatch):
    for name in (
        "AUTORESEARCH_CMD",
        "AUTORESEARCH_REPO_PATH",
        "AUTORESEARCH_WRITE_NEUTRAL_FALLBACK",
        "AUTORESEARCH_FALLBACK_REASON",
    ):
        monkeypatch.delenv(name, raising=False)


# ---------------------------------------------------------------------------
# repository discovery helpers
# ---------------------------------------------------------------------------


def test_hint_repo_candidates_returns_only_existing_directories(tmp_path, monkeypatch):
    monkeypatch.setattr(os.path, "expanduser", lambda _: str(tmp_path))
    repo = tmp_path / "code" / "autoresearch"
    repo.mkdir(parents=True)
    (tmp_path / "AutoResearch").write_text("not a dir", encoding="utf-8")

    assert _hint_repo_candidates(str(tmp_path)) == [str(repo)]


def test_scan_dev_folder_candidates_matches_keywords(tmp_path, monkeypatch):
    monkeypatch.setattr(os.path, "expanduser", lambda _: str(tmp_path))
    (tmp_path / "dev" / "AutoResearch").mkdir(parents=True)
    (tmp_path / "code" / "auto-research").mkdir(parents=True)
    (tmp_path / "karpathy-lab").mkdir()
    (tmp_path / "code" / "other_project").mkdir()
    (tmp_path / "code" / "autoresearch.txt").write_text("not a repo", encoding="utf-8")

    found = _scan_dev_folder_candidates(str(tmp_path))

    assert str(tmp_path / "code" / "auto-research") in found
    assert str(tmp_path / "karpathy-lab") in found
    assert all("other_project" not in path for path in found)
    assert all(not path.endswith(".txt") for path in found)


def test_scan_dev_folder_candidates_survives_unreadable_root(tmp_path, monkeypatch):
    from scripts import update_autoresearch_signal as mod

    monkeypatch.setattr(os.path, "expanduser", lambda _: str(tmp_path))
    (tmp_path / "autoresearch").mkdir()

    real_scandir = os.scandir

    def flaky_scandir(base):
        if str(base) == str(tmp_path / "code"):
            raise PermissionError("denied")
        return real_scandir(base)

    monkeypatch.setattr(mod.os, "scandir", flaky_scandir)

    assert _scan_dev_folder_candidates(str(tmp_path)) == [str(tmp_path / "autoresearch")]


def test_unique_paths_preserves_order_and_collapses_equivalent_spellings():
    assert _unique_paths(["/x/y", "/x/y", "/x//y", "/x/z", "/x/y/.."]) == [
        "/x/y",
        "/x/z",
        "/x",
    ]


def test_discover_repo_candidates_combines_hints_and_scan_without_duplicates(
    tmp_path, monkeypatch
):
    monkeypatch.setattr(os.path, "expanduser", lambda _: str(tmp_path))
    repo = tmp_path / "autoresearch"
    repo.mkdir()

    assert _discover_repo_candidates() == [str(repo)]


def test_suggest_commands_includes_main_py_and_module_fallbacks(tmp_path):
    (tmp_path / "main.py").write_text("print('go')", encoding="utf-8")

    commands = _suggest_commands(str(tmp_path), "/tmp/out.json")

    assert len(commands) == 3
    assert commands[0].endswith("main.py --output /tmp/out.json")
    assert any("-m autoresearch" in cmd for cmd in commands)


def test_suggest_commands_without_markers_keeps_module_fallbacks(tmp_path):
    commands = _suggest_commands(str(tmp_path), "/tmp/out.json")

    assert len(commands) == 2
    assert all("-m " in cmd for cmd in commands)


# ---------------------------------------------------------------------------
# argument parsing and path resolution
# ---------------------------------------------------------------------------


def test_build_arg_parser_defaults():
    args = _build_arg_parser().parse_args([])

    assert args.output == "data/research_signal_latest.json"
    assert args.command == ""
    assert args.source == ""
    assert args.max_age_minutes == 180
    assert args.allow_stale is False
    assert args.repo_path == ""
    assert args.fallback_neutral is False
    assert args.fallback_reason == ""


def test_resolve_signal_paths_joins_relative_paths_with_repo_root():
    from scripts import update_autoresearch_signal as mod

    output_path, source_path = _resolve_signal_paths(
        _args(output="data/sig.json", source="data/src.json")
    )

    assert output_path == os.path.join(mod.ROOT_DIR, "data/sig.json")
    assert source_path == os.path.join(mod.ROOT_DIR, "data/src.json")


def test_resolve_signal_paths_keeps_absolute_paths_and_defaults_source_to_output(tmp_path):
    out = str(tmp_path / "out.json")
    output_path, source_path = _resolve_signal_paths(_args(output=out))

    assert output_path == out
    assert source_path == out


def test_resolve_repo_path_prefers_flag_then_environment(tmp_path, monkeypatch):
    _clear_autoresearch_env(monkeypatch)
    assert _resolve_repo_path(_args(repo_path=str(tmp_path / "repo"))) == str(
        tmp_path / "repo"
    )

    monkeypatch.setenv("AUTORESEARCH_REPO_PATH", str(tmp_path / "env-repo"))
    assert _resolve_repo_path(_args()) == str(tmp_path / "env-repo")

    from scripts import update_autoresearch_signal as mod

    monkeypatch.setenv("AUTORESEARCH_REPO_PATH", "vendor/autoresearch")
    assert _resolve_repo_path(_args()) == os.path.join(
        mod.ROOT_DIR, "vendor/autoresearch"
    )


def test_resolve_run_options_reads_command_and_fallback_from_environment(monkeypatch):
    monkeypatch.setenv("AUTORESEARCH_CMD", "python run_autoresearch.py")
    monkeypatch.setenv("AUTORESEARCH_WRITE_NEUTRAL_FALLBACK", "1")
    monkeypatch.setenv("AUTORESEARCH_FALLBACK_REASON", "env reason")

    command, fallback_neutral, fallback_reason = _resolve_run_options(_args())

    assert command == "python run_autoresearch.py"
    assert fallback_neutral is True
    assert fallback_reason == "env reason"


def test_resolve_run_options_flag_values_win_and_env_can_be_absent(monkeypatch):
    _clear_autoresearch_env(monkeypatch)

    command, fallback_neutral, fallback_reason = _resolve_run_options(
        _args(command="run.sh", fallback_neutral=True, fallback_reason="flag reason")
    )

    assert command == "run.sh"
    assert fallback_neutral is True
    assert fallback_reason == "flag reason"


def test_env_bool_accepts_common_spellings(monkeypatch):
    monkeypatch.setenv("FLAG_TRUTHY", "YES")
    monkeypatch.setenv("FLAG_FALSY", "off")
    monkeypatch.delenv("FLAG_MISSING", raising=False)

    assert _env_bool("FLAG_TRUTHY", False) is True
    assert _env_bool("FLAG_FALSY", True) is False
    assert _env_bool("FLAG_MISSING", True) is True


# ---------------------------------------------------------------------------
# numeric and timestamp normalisation helpers
# ---------------------------------------------------------------------------


def test_to_float_uses_default_for_unusable_values():
    assert _to_float(None) == 0.0
    assert _to_float("nope") == 0.0
    assert _to_float("nope", default=1.5) == 1.5
    assert _to_float(2) == 2.0
    assert _to_float("0.25") == 0.25


def test_as_float_falls_back_to_default():
    assert _as_float("1.5", default=0.0) == 1.5
    assert _as_float(None, default=-1.0) == -1.0


def test_parse_timestamp_supports_z_offsets_naive_and_invalid_values():
    assert _parse_timestamp("2026-01-01T00:00:00Z") == datetime(2026, 1, 1, tzinfo=UTC)
    assert _parse_timestamp("2026-01-01T00:00:00+00:00") == datetime(
        2026, 1, 1, tzinfo=UTC
    )
    naive = _parse_timestamp("2026-01-01 00:00:00")
    assert naive is not None and naive.tzinfo is UTC
    assert _parse_timestamp("not-a-time") is None
    assert _parse_timestamp("") is None
    assert _parse_timestamp(None) is None


def test_is_stale_boundaries():
    old = (datetime.now(UTC) - timedelta(minutes=30)).isoformat()
    fresh = _fresh_timestamp()

    assert _is_stale({"timestamp_utc": old}, 0) is False
    assert _is_stale({}, 180) is True
    assert _is_stale({"timestamp_utc": fresh}, 180) is False
    assert _is_stale({"timestamp_utc": old}, 20) is True


def test_normalize_research_payload_reads_flat_keys_and_clamps():
    features = _normalize_research_payload(
        {
            "sentiment_score": 2.5,
            "confidence": "0.8",
            "risk_score": -0.3,
            "market_regime": "BULL",
        }
    )

    assert features["research_sentiment_score"] == 1.0
    assert features["research_confidence"] == 0.8
    assert features["research_risk_score"] == 0.0
    assert features["research_regime_bull"] == 1.0
    assert features["research_regime_sideways"] == 0.0

    empty = _normalize_research_payload(None)
    assert empty["research_regime_sideways"] == 1.0
    assert empty["research_sentiment_score"] == 0.0


# ---------------------------------------------------------------------------
# command execution and JSON loading helpers
# ---------------------------------------------------------------------------


def test_run_command_executes_in_requested_cwd(tmp_path):
    _run_command(command="printf ok", cwd=str(tmp_path))

    with pytest.raises(RuntimeError) as excinfo:
        _run_command(command="exit 3", cwd=str(tmp_path))
    assert "AutoResearch command failed with exit code 3" in str(excinfo.value)


def test_load_json_requires_a_json_object(tmp_path):
    good = tmp_path / "good.json"
    good.write_text('{"a": 1}', encoding="utf-8")
    assert _load_json(str(good)) == {"a": 1}

    array = tmp_path / "array.json"
    array.write_text("[1, 2]", encoding="utf-8")
    with pytest.raises(TypeError) as excinfo:
        _load_json(str(array))
    assert "Research payload must be a JSON object" in str(excinfo.value)

    with pytest.raises(FileNotFoundError):
        _load_json(str(tmp_path / "missing.json"))


# ---------------------------------------------------------------------------
# payload builders and reporting
# ---------------------------------------------------------------------------


def test_build_output_payload_keeps_fields_and_stamps_utc_time():
    payload = {
        "timestamp_utc": "2026-01-01T00:00:00Z",
        "sentiment_score": 0.3,
        "market_regime": "bear",
        "citations": ["x"],
    }

    out = _build_output_payload(payload)

    assert out["timestamp_utc"] == "2026-01-01T00:00:00Z"
    assert out["citations"] == ["x"]
    assert out["market_regime"] == "bear"
    assert out["sentiment_score"] == 0.3
    assert out["integration"]["source"] == "autoresearch"
    assert datetime.fromisoformat(out["integration"]["written_at_utc"]).tzinfo is UTC


def test_build_neutral_payload_is_hold_with_reason():
    out = _build_neutral_payload(reason="boom")

    assert out["normalized_features"] == {
        "research_sentiment_score": 0.0,
        "research_confidence": 0.0,
        "research_risk_score": 0.0,
        "research_regime_bull": 0.0,
        "research_regime_bear": 0.0,
        "research_regime_sideways": 1.0,
    }
    assert out["market_regime"] == "sideways"
    assert out["integration"]["source"] == "autoresearch_fallback"
    assert out["integration"]["fallback_reason"] == "boom"


def test_missing_source_help_with_repo_path_lists_suggestions(tmp_path):
    (tmp_path / "main.py").write_text("print('go')", encoding="utf-8")

    text = _missing_source_help(str(tmp_path), str(tmp_path / "out.json"))

    assert "Set AUTORESEARCH_CMD or pass --command." in text
    assert f"Candidate repo: {tmp_path!s}" in text
    assert "Try one of these commands:" in text
    assert "-m autoresearch" in text


def test_missing_source_help_without_candidates(tmp_path, monkeypatch):
    monkeypatch.setattr(os.path, "expanduser", lambda _: str(tmp_path / "empty"))

    text = _missing_source_help("", str(tmp_path / "out.json"))

    assert "No local AutoResearch repo candidate found." in text
    assert "Try one of these commands:" not in text


def test_write_signal_file_creates_parents_and_readable_json(tmp_path):
    target = tmp_path / "deep" / "nested" / "signal.json"

    _write_signal_file(str(target), {"sentiment": 0.5})

    assert json.loads(target.read_text(encoding="utf-8")) == {"sentiment": 0.5}


def test_report_signal_prints_formatted_features(capsys):
    _report_signal(
        "/tmp/out.json",
        {
            "normalized_features": {
                "research_sentiment_score": 0.5,
                "research_confidence": 0.25,
                "research_risk_score": 0.125,
            }
        },
    )

    assert capsys.readouterr().out.strip().splitlines() == [
        "AutoResearch signal updated",
        "Output: /tmp/out.json",
        "Sentiment: 0.500",
        "Confidence: 0.250",
        "Risk: 0.125",
    ]


def test_report_signal_defaults_missing_features_to_zero(capsys):
    _report_signal("/tmp/out.json", {})

    assert capsys.readouterr().out.strip().splitlines()[-3:] == [
        "Sentiment: 0.000",
        "Confidence: 0.000",
        "Risk: 0.000",
    ]


# ---------------------------------------------------------------------------
# canonical payload pipeline
# ---------------------------------------------------------------------------


def test_build_canonical_payload_reads_fresh_source(tmp_path):
    source = tmp_path / "src.json"
    source.write_text(
        json.dumps(
            {
                "timestamp_utc": _fresh_timestamp(),
                "sentiment_score": 0.4,
                "confidence": 0.6,
                "risk_score": 0.1,
            }
        ),
        encoding="utf-8",
    )

    payload = _build_canonical_payload(
        _args(), str(tmp_path / "out.json"), str(source), "", ""
    )

    assert payload["integration"]["source"] == "autoresearch"
    assert payload["normalized_features"]["research_sentiment_score"] == 0.4


def test_build_canonical_payload_copies_source_to_output(tmp_path):
    source = tmp_path / "src.json"
    source.write_text(json.dumps({"timestamp_utc": _fresh_timestamp()}), encoding="utf-8")
    output = tmp_path / "nested" / "out.json"

    _build_canonical_payload(_args(), str(output), str(source), "", "")

    copied = json.loads(output.read_text(encoding="utf-8"))
    assert copied == json.loads(source.read_text(encoding="utf-8"))


def test_build_canonical_payload_runs_configured_command(tmp_path):
    source = tmp_path / "src.json"
    command = (
        f"printf '%s' '{{\"timestamp_utc\": \"{_fresh_timestamp()}\", "
        f'"sentiment_score": 0.7}}\' > "{source}"'
    )

    payload = _build_canonical_payload(
        _args(), str(tmp_path / "out.json"), str(source), "", command
    )

    assert payload["normalized_features"]["research_sentiment_score"] == 0.7


def test_build_canonical_payload_rejects_stale_payload(tmp_path):
    source = tmp_path / "src.json"
    stale = (datetime.now(UTC) - timedelta(hours=5)).isoformat()
    source.write_text(json.dumps({"timestamp_utc": stale}), encoding="utf-8")

    with pytest.raises(RuntimeError) as excinfo:
        _build_canonical_payload(
            _args(), str(tmp_path / "out.json"), str(source), "", ""
        )
    assert "Research payload is stale" in str(excinfo.value)

    payload = _build_canonical_payload(
        _args(allow_stale=True), str(tmp_path / "out.json"), str(source), "", ""
    )
    assert payload["integration"]["source"] == "autoresearch"


def test_build_canonical_payload_missing_source_raises_file_not_found(tmp_path):
    with pytest.raises(FileNotFoundError):
        _build_canonical_payload(
            _args(), str(tmp_path / "out.json"), str(tmp_path / "gone.json"), "", "true"
        )


def test_build_canonical_payload_without_command_or_source_raises_help(
    tmp_path, monkeypatch
):
    monkeypatch.setattr(os.path, "expanduser", lambda _: str(tmp_path / "empty"))

    with pytest.raises(RuntimeError) as excinfo:
        _build_canonical_payload(
            _args(), str(tmp_path / "out.json"), str(tmp_path / "gone.json"), "", ""
        )
    assert "No AutoResearch command configured" in str(excinfo.value)


# ---------------------------------------------------------------------------
# end-to-end main()
# ---------------------------------------------------------------------------


def test_main_writes_canonical_signal_from_source(tmp_path, monkeypatch, capsys):
    _clear_autoresearch_env(monkeypatch)
    source = tmp_path / "src.json"
    source.write_text(
        json.dumps(
            {
                "timestamp_utc": _fresh_timestamp(),
                "sentiment_score": 0.3,
                "confidence": 0.5,
                "risk_score": 0.2,
            }
        ),
        encoding="utf-8",
    )
    output = tmp_path / "nested" / "signal.json"
    monkeypatch.setattr(
        sys,
        "argv",
        [
            "update_autoresearch_signal.py",
            "--output",
            str(output),
            "--source",
            str(source),
        ],
    )

    main()

    written = json.loads(output.read_text(encoding="utf-8"))
    assert written["integration"]["source"] == "autoresearch"
    assert written["normalized_features"]["research_confidence"] == 0.5
    out = capsys.readouterr().out
    assert "AutoResearch signal updated" in out
    assert "Sentiment: 0.300" in out


def test_main_runs_command_then_reads_generated_output(tmp_path, monkeypatch, capsys):
    _clear_autoresearch_env(monkeypatch)
    output = tmp_path / "signal.json"
    command = (
        f"printf '%s' '{{\"timestamp_utc\": \"{_fresh_timestamp()}\", "
        f'"sentiment_score": -0.6}}\' > "{output}"'
    )
    monkeypatch.setattr(
        sys,
        "argv",
        ["update_autoresearch_signal.py", "--output", str(output), "--command", command],
    )

    main()

    written = json.loads(output.read_text(encoding="utf-8"))
    assert written["normalized_features"]["research_sentiment_score"] == -0.6
    assert "Sentiment: -0.600" in capsys.readouterr().out


def test_main_falls_back_to_neutral_signal_on_failure(tmp_path, monkeypatch, capsys):
    _clear_autoresearch_env(monkeypatch)
    output = tmp_path / "signal.json"
    monkeypatch.setattr(
        sys,
        "argv",
        [
            "update_autoresearch_signal.py",
            "--output",
            str(output),
            "--source",
            str(tmp_path / "missing.json"),
            "--fallback-neutral",
            "--fallback-reason",
            "research offline",
        ],
    )

    main()

    written = json.loads(output.read_text(encoding="utf-8"))
    assert written["integration"]["source"] == "autoresearch_fallback"
    assert written["integration"]["fallback_reason"] == "research offline"
    out = capsys.readouterr().out
    assert "AutoResearch unavailable, writing neutral fallback signal." in out
    assert "Reason: research offline" in out
    assert "Sentiment: 0.000" in out


def test_main_without_fallback_propagates_failure(tmp_path, monkeypatch):
    _clear_autoresearch_env(monkeypatch)
    monkeypatch.setattr(os.path, "expanduser", lambda _: str(tmp_path / "empty"))
    monkeypatch.setattr(
        sys,
        "argv",
        [
            "update_autoresearch_signal.py",
            "--output",
            str(tmp_path / "signal.json"),
            "--source",
            str(tmp_path / "missing.json"),
        ],
    )

    with pytest.raises(RuntimeError) as excinfo:
        main()
    assert "No AutoResearch command configured" in str(excinfo.value)
    assert not (tmp_path / "signal.json").exists()


def test_main_uses_environment_command_and_repo_path(tmp_path, monkeypatch, capsys):
    _clear_autoresearch_env(monkeypatch)
    output = tmp_path / "signal.json"
    command = (
        f"printf '%s' '{{\"timestamp_utc\": \"{_fresh_timestamp()}\", "
        f'"confidence": 0.9}}\' > "{output}"'
    )
    monkeypatch.setenv("AUTORESEARCH_CMD", command)
    monkeypatch.setenv("AUTORESEARCH_REPO_PATH", str(tmp_path))
    monkeypatch.setattr(
        sys,
        "argv",
        ["update_autoresearch_signal.py", "--output", str(output)],
    )

    main()

    written = json.loads(output.read_text(encoding="utf-8"))
    assert written["normalized_features"]["research_confidence"] == 0.9
    assert "Confidence: 0.900" in capsys.readouterr().out


def test_main_neutral_fallback_from_environment_reason(tmp_path, monkeypatch, capsys):
    monkeypatch.setenv("AUTORESEARCH_WRITE_NEUTRAL_FALLBACK", "1")
    monkeypatch.setenv("AUTORESEARCH_FALLBACK_REASON", "service down")
    monkeypatch.delenv("AUTORESEARCH_CMD", raising=False)
    monkeypatch.delenv("AUTORESEARCH_REPO_PATH", raising=False)
    monkeypatch.setattr(os.path, "expanduser", lambda _: str(tmp_path / "empty"))
    monkeypatch.setattr(
        sys,
        "argv",
        [
            "update_autoresearch_signal.py",
            "--output",
            str(tmp_path / "signal.json"),
            "--source",
            str(tmp_path / "missing.json"),
        ],
    )

    main()

    written = json.loads((tmp_path / "signal.json").read_text(encoding="utf-8"))
    assert written["integration"]["fallback_reason"] == "service down"
    assert "Reason: service down" in capsys.readouterr().out
