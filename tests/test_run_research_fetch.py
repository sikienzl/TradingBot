"""Tests for the workstation research wrappers.

``scripts/run_research_fetch.sh`` is the only producer of the research signal and
the append-only news store on the workstation profile, and
``scripts/run_research_watch.sh`` is the only thing that judges it on a schedule.
Two properties matter and neither is covered by the Python module tests:

* the wrapper must hand ``fetch_research_signal.py`` the same signal/store paths
  the paired watch unit reads, otherwise the fetch writes one file while the watch
  judges another and a stale input looks healthy;
* the fetcher writes no marker of its own, so the wrapper must publish one after
  **every** attempt - ``src.task_status`` documents that a stale marker is
  indistinguishable from a healthy one, and a producer that only leaves a marker
  when it crashes reports yesterday's success forever;
* a wrapper that dies before the fetcher runs must still leave a scheduled-task
  marker behind, so a dead producer is visible instead of silent.

The fetcher itself is replaced by a stub interpreter, so these tests never touch
the network and never write into the real checkout.
"""

from __future__ import annotations

import subprocess
from pathlib import Path

from src.task_status import read_task_status, task_exit_code

ROOT = Path(__file__).resolve().parents[1]
FETCH_WRAPPER = ROOT / "scripts" / "run_research_fetch.sh"
WATCH_WRAPPER = ROOT / "scripts" / "run_research_watch.sh"

STUB = """#!/usr/bin/env bash
printf '%s\\n' "$@" > "$ARGV_FILE"
exit ${STUB_EXIT_CODE:-0}
"""


def write_stub(tmp_path: Path) -> Path:
    """A fake interpreter that records the arguments it was given."""
    path = tmp_path / "stub-python"
    path.write_text(STUB, encoding="utf-8")
    path.chmod(0o755)
    return path


def run_wrapper(tmp_path: Path, **env: str) -> subprocess.CompletedProcess[str]:
    environ = {
        "PATH": "/usr/bin:/bin",
        "PYTHON_BIN": str(write_stub(tmp_path)),
        "ARGV_FILE": str(tmp_path / "argv.txt"),
        "RESEARCH_FETCH_OUT_DIR": str(tmp_path / "research_fetch"),
        "RESEARCH_SIGNAL_FILE": str(tmp_path / "signal.json"),
        "RESEARCH_NEWS_STORE_PATH": str(tmp_path / "news.jsonl"),
    }
    environ.update(env)
    return subprocess.run(
        ["bash", str(FETCH_WRAPPER)],
        cwd=str(tmp_path),
        env=environ,
        text=True,
        capture_output=True,
        check=False,
    )


def argv_of(tmp_path: Path) -> list[str]:
    return (tmp_path / "argv.txt").read_text(encoding="utf-8").splitlines()


def test_wrapper_fetches_signal_and_news_store_from_its_own_keys(tmp_path: Path) -> None:
    proc = run_wrapper(tmp_path)

    assert proc.returncode == 0, proc.stdout + proc.stderr
    argv = argv_of(tmp_path)
    assert "--output" in argv
    assert argv[argv.index("--output") + 1] == str(tmp_path / "signal.json")
    assert "--news-store" in argv
    assert argv[argv.index("--news-store") + 1] == str(tmp_path / "news.jsonl")
    assert argv[argv.index("--providers") + 1] == "fng,news"


def test_wrapper_reuses_the_watch_env_paths_so_the_pair_cannot_drift(
    tmp_path: Path,
) -> None:
    """The shared unit EnvironmentFile only documents TRADING_RESEARCH_* keys.

    If the fetch wrapper ignored them, the fetch unit and the watch unit would
    point at different files and the watch would report a healthy signal that the
    fetch never wrote.
    """
    proc = run_wrapper(
        tmp_path,
        TRADING_RESEARCH_SIGNAL_PATH=str(tmp_path / "shared-signal.json"),
        TRADING_RESEARCH_NEWS_STORE_PATH=str(tmp_path / "shared-news.jsonl"),
        RESEARCH_SIGNAL_FILE="",
        RESEARCH_NEWS_STORE_PATH="",
    )

    assert proc.returncode == 0, proc.stdout + proc.stderr
    argv = argv_of(tmp_path)
    assert argv[argv.index("--output") + 1] == str(tmp_path / "shared-signal.json")
    assert argv[argv.index("--news-store") + 1] == str(tmp_path / "shared-news.jsonl")


def test_wrapper_fetch_specific_keys_win_over_the_shared_ones(
    tmp_path: Path,
) -> None:
    proc = run_wrapper(
        tmp_path,
        TRADING_RESEARCH_SIGNAL_PATH=str(tmp_path / "shared-signal.json"),
        TRADING_RESEARCH_NEWS_STORE_PATH=str(tmp_path / "shared-news.jsonl"),
    )

    assert proc.returncode == 0, proc.stdout + proc.stderr
    argv = argv_of(tmp_path)
    assert argv[argv.index("--output") + 1] == str(tmp_path / "signal.json")
    assert argv[argv.index("--news-store") + 1] == str(tmp_path / "news.jsonl")


def test_wrapper_defaults_to_the_checkout_paths_the_bot_loads(tmp_path: Path) -> None:
    proc = run_wrapper(
        tmp_path,
        RESEARCH_SIGNAL_FILE="",
        RESEARCH_NEWS_STORE_PATH="",
        TRADING_RESEARCH_SIGNAL_PATH="",
        TRADING_RESEARCH_NEWS_STORE_PATH="",
    )

    assert proc.returncode == 0, proc.stdout + proc.stderr
    argv = argv_of(tmp_path)
    assert argv[argv.index("--output") + 1] == str(ROOT / "data" / "research_signal_latest.json")
    assert argv[argv.index("--news-store") + 1] == str(ROOT / "data" / "research_news_items.jsonl")


def test_wrapper_writes_task_marker_for_a_successful_run(tmp_path: Path) -> None:
    proc = run_wrapper(tmp_path)

    assert proc.returncode == 0, proc.stdout + proc.stderr
    fields = read_task_status(tmp_path / "research_fetch" / "latest_status.env")
    assert fields is not None
    assert task_exit_code(fields) == 0
    assert int(fields["finished_unixtime"]) >= int(fields["started_unixtime"])


def test_successful_fetch_replaces_a_stale_marker(tmp_path: Path) -> None:
    """A healthy run must move the marker, not leave an old one in place."""
    status_file = tmp_path / "research_fetch" / "latest_status.env"
    status_file.parent.mkdir(parents=True)
    status_file.write_text(
        "exit_code=0\nstarted_unixtime=1\nfinished_unixtime=2\n", encoding="utf-8"
    )

    proc = run_wrapper(tmp_path)

    assert proc.returncode == 0, proc.stdout + proc.stderr
    fields = read_task_status(status_file)
    assert fields is not None
    assert task_exit_code(fields) == 0
    assert int(fields["started_unixtime"]) > 1
    assert int(fields["finished_unixtime"]) >= int(fields["started_unixtime"])


def test_marker_records_the_files_the_fetch_attempted(tmp_path: Path) -> None:
    """The marker has to say which feed a run wrote, so a moved env file shows."""
    proc = run_wrapper(tmp_path)

    assert proc.returncode == 0, proc.stdout + proc.stderr
    fields = read_task_status(tmp_path / "research_fetch" / "latest_status.env")
    assert fields is not None
    assert fields["signal_path"] == str(tmp_path / "signal.json")
    assert fields["news_store_path"] == str(tmp_path / "news.jsonl")
    assert fields["providers"] == "fng,news"


def test_wrapper_records_a_fetcher_that_ran_and_failed(tmp_path: Path) -> None:
    proc = run_wrapper(tmp_path, STUB_EXIT_CODE="1")

    assert proc.returncode == 1
    fields = read_task_status(tmp_path / "research_fetch" / "latest_status.env")
    assert fields is not None
    assert task_exit_code(fields) == 1


def test_wrapper_marker_written_when_python_is_missing(tmp_path: Path) -> None:
    """A wrapper that dies before the fetcher still has to leave a marker."""
    proc = run_wrapper(tmp_path, PYTHON_BIN=str(tmp_path / "no-such-python"))

    assert proc.returncode == 127
    fields = read_task_status(tmp_path / "research_fetch" / "latest_status.env")
    assert fields is not None
    assert task_exit_code(fields) == 127


def test_wrapper_does_not_fetch_over_ssh(tmp_path: Path) -> None:
    """The fetch writes locally only - the watch is the SSH-side component."""
    proc = run_wrapper(tmp_path, TRADING_RESEARCH_SSH_TARGET="trading@example.invalid")

    assert proc.returncode == 0, proc.stdout + proc.stderr
    assert "ssh" not in argv_of(tmp_path)


# ---------------------------------------------------------------------------
# Watch wrapper: one ExecStart, its own marker, never a fetch
# ---------------------------------------------------------------------------


def run_watch_wrapper(tmp_path: Path, **env: str) -> subprocess.CompletedProcess[str]:
    environ = {
        "PATH": "/usr/bin:/bin",
        "PYTHON_BIN": str(write_stub(tmp_path)),
        "ARGV_FILE": str(tmp_path / "argv.txt"),
        "RESEARCH_WATCH_OUT_DIR": str(tmp_path / "research_watch"),
    }
    environ.update(env)
    return subprocess.run(
        ["bash", str(WATCH_WRAPPER)],
        cwd=str(tmp_path),
        env=environ,
        text=True,
        capture_output=True,
        check=False,
    )


def test_watch_wrapper_runs_the_health_check_with_its_own_marker(tmp_path: Path) -> None:
    proc = run_watch_wrapper(tmp_path)

    assert proc.returncode == 0, proc.stdout + proc.stderr
    argv = argv_of(tmp_path)
    assert argv[0].endswith("check_research_signal_health.py")
    status_file = tmp_path / "research_watch" / "latest_status.env"
    assert argv[argv.index("--report-file") + 1] == str(status_file)


def test_watch_wrapper_never_fetches(tmp_path: Path) -> None:
    """Reading the input must not depend on the component being judged."""
    proc = run_watch_wrapper(tmp_path)

    assert proc.returncode == 0, proc.stdout + proc.stderr
    assert not any("fetch_research_signal" in part for part in argv_of(tmp_path))


def test_watch_wrapper_marker_written_when_python_is_missing(tmp_path: Path) -> None:
    """A watch that dies before the check still has to leave a marker."""
    proc = run_watch_wrapper(tmp_path, PYTHON_BIN=str(tmp_path / "no-such-python"))

    assert proc.returncode == 127
    fields = read_task_status(tmp_path / "research_watch" / "latest_status.env")
    assert fields is not None
    assert task_exit_code(fields) == 127
