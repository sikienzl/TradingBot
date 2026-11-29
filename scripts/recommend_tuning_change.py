#!/usr/bin/env python3
"""Recommend one weekly tuning change from policy + latest scorecard.

This script does not modify .env automatically. It proposes at most one change
per run and writes a small recommender state for baseline tracking.
"""

from __future__ import annotations

import argparse
import json
import os
import sys
from dataclasses import dataclass
from datetime import UTC, datetime
from pathlib import Path
from typing import Any, cast

# The script runs from the repository root (systemd sets PYTHONPATH and the Pi
# package ships src/ next to scripts/), but make the import work when the
# script is invoked directly as well.
_ROOT = os.path.abspath(os.path.join(os.path.dirname(__file__), ".."))
if _ROOT not in sys.path:
    sys.path.insert(0, _ROOT)

from src.scorecard_gate import read_scorecard_status
from src.scorecard_verdict_history import (
    VERDICT_ERROR,
    latest_verdict_record,
    resolve_verdict_history_path,
)


@dataclass
class Recommendation:
    action: str
    reason: str
    parameter: str | None = None
    old_value: float | None = None
    new_value: float | None = None
    phase: str = "phase_1"


def _utc_now() -> str:
    return datetime.now(UTC).isoformat().replace("+00:00", "Z")


def _load_json(path: str) -> dict[str, Any]:
    with open(path, "r", encoding="utf-8") as f:
        return json.load(f)


def _marker_as_status(marker: Path) -> dict[str, Any] | None:
    """Convert an uppercase ``KEY=value`` scorecard marker to the JSON shape."""
    fields = read_scorecard_status(marker)
    if not fields:
        return None
    status: dict[str, Any] = {
        "verdict": str(fields.get("VERDICT", "")).strip().upper() or VERDICT_ERROR,
        "metrics": {},
    }
    for marker_key, status_key in (
        ("TIMESTAMP_UTC", "timestamp_utc"),
        ("RUN_MODE", "run_mode"),
        ("PRIMARY_REASON", "primary_reason"),
        ("PROFILE", "profile"),
    ):
        value = str(fields.get(marker_key, "")).strip()
        if value:
            status[status_key] = value
    return status


def load_status(
    status_json: str,
    *,
    status_env: str = "",
    verdict_history: str | None = None,
) -> tuple[dict[str, Any], str]:
    """Latest scorecard evidence plus the source it came from.

    The single-Pi release profile only publishes the ``KEY=value`` marker - the
    JSON marker is opt-in through ``STATUS_JSON_ENABLED`` - so reading one fixed
    file used to abort the whole tuning cycle with a ``FileNotFoundError``. Every
    source here is optional and the result is always a usable dict: with no
    evidence at all the verdict is ``ERROR``, which :func:`recommend` treats as
    "do not tune" rather than as permission.
    """
    for candidate in (status_json, status_env):
        path = str(candidate or "").strip()
        if not path:
            continue
        try:
            text = Path(path).read_text(encoding="utf-8", errors="replace")
        except OSError:
            continue
        if not text.strip():
            continue
        if not text.lstrip().startswith("{"):
            marker = _marker_as_status(Path(path))
            if marker is not None:
                return marker, "env"
            continue
        try:
            payload = json.loads(text)
        except ValueError:
            continue
        if isinstance(payload, dict):
            return payload, "json"

    history = (
        resolve_verdict_history_path()
        if verdict_history is None
        else str(verdict_history).strip()
    )
    record = latest_verdict_record(history) if history else None
    if record is not None:
        status = dict(record)
        status.setdefault("metrics", {})
        return status, "verdict_history"

    return {"verdict": VERDICT_ERROR, "metrics": {}}, "missing"


def _parse_env(path: str) -> dict[str, str]:
    values: dict[str, str] = {}
    if not os.path.exists(path):
        return values

    with open(path, "r", encoding="utf-8", errors="ignore") as f:
        for raw in f:
            line = raw.strip()
            if not line or line.startswith("#"):
                continue
            if line.startswith("export "):
                line = line[len("export "):].strip()
            if "=" not in line:
                continue
            key, value = line.split("=", 1)
            values[key.strip()] = value.strip().strip('"').strip("'")
    return values


def _to_float(value: Any) -> float | None:
    try:
        return float(value)
    except (TypeError, ValueError):
        return None


def _coerce_value_for_type(value: float, typ: str) -> float:
    if typ == "int":
        return float(round(value))
    return float(value)


def _state_load(path: str) -> dict[str, Any]:
    if not os.path.exists(path):
        return {
            "created_utc": _utc_now(),
            "phase": "phase_1",
            "phase_1_successful_cycles": 0,
            "last_metrics": {},
            "last_recommendation": {},
            "last_stable_params": {},
        }
    try:
        return _load_json(path)
    except (OSError, json.JSONDecodeError):
        return {
            "created_utc": _utc_now(),
            "phase": "phase_1",
            "phase_1_successful_cycles": 0,
            "last_metrics": {},
            "last_recommendation": {},
            "last_stable_params": {},
        }


def _state_save(path: str, state: dict[str, Any]) -> None:
    os.makedirs(os.path.dirname(path), exist_ok=True)
    with open(path, "w", encoding="utf-8") as f:
        json.dump(state, f, ensure_ascii=True, indent=2)
        f.write("\n")


def _compare_acceptance(
    prev_metrics: dict[str, Any],
    curr_metrics: dict[str, Any],
    acceptance: dict[str, Any],
) -> tuple[bool | None, list[str]]:
    if not prev_metrics or not curr_metrics:
        return None, ["No previous metrics baseline available."]

    reasons: list[str] = []
    ok = True

    prev_pf = _to_float(prev_metrics.get("profit_factor"))
    curr_pf = _to_float(curr_metrics.get("profit_factor"))
    prev_avg = _to_float(prev_metrics.get("avg_pnl"))
    curr_avg = _to_float(curr_metrics.get("avg_pnl"))
    prev_dd = _to_float(prev_metrics.get("max_drawdown_pct"))
    curr_dd = _to_float(curr_metrics.get("max_drawdown_pct"))

    if prev_pf is None or curr_pf is None or prev_avg is None or curr_avg is None \
            or prev_dd is None or curr_dd is None:
        return None, ["Insufficient metrics for acceptance comparison."]

    pf_rule = acceptance.get("profit_factor_vs_previous", {})
    avg_rule = acceptance.get("avg_pnl_vs_previous_pct", {})
    dd_rule = acceptance.get("max_drawdown_pct_vs_previous", {})

    pf_delta = curr_pf - prev_pf
    pf_target = float(pf_rule.get("value", 0.0))
    pf_pass = pf_delta >= pf_target
    reasons.append(
        f"profit_factor_delta={pf_delta:.6f} (target >= {pf_target:.6f}) => {'PASS' if pf_pass else 'FAIL'}"
    )
    ok = ok and pf_pass

    if abs(prev_avg) < 1e-12:
        avg_pct = 100.0 if curr_avg > 0 else 0.0
    else:
        avg_pct = ((curr_avg - prev_avg) / abs(prev_avg)) * 100.0
    avg_target = float(avg_rule.get("value", 10.0))
    avg_pass = avg_pct >= avg_target
    reasons.append(
        f"avg_pnl_change_pct={avg_pct:.2f}% (target >= {avg_target:.2f}%) => {'PASS' if avg_pass else 'FAIL'}"
    )
    ok = ok and avg_pass

    dd_delta = curr_dd - prev_dd
    dd_target = float(dd_rule.get("value", 0.3))
    dd_pass = dd_delta <= dd_target
    reasons.append(
        f"max_drawdown_pct_delta={dd_delta:.6f} (target <= {dd_target:.6f}) => {'PASS' if dd_pass else 'FAIL'}"
    )
    ok = ok and dd_pass

    return ok, reasons


def _resolve_phase(policy: dict[str, Any], state: dict[str, Any]) -> str:
    phase = str(state.get("phase") or "phase_1")
    required = int(
        policy.get("activation_plan", {})
        .get("phase_1", {})
        .get("required_successful_cycles_before_next_phase", 2)
    )
    successful = int(state.get("phase_1_successful_cycles", 0) or 0)
    if phase == "phase_1" and successful >= required:
        return "phase_2"
    return phase


def _enabled_parameters(policy: dict[str, Any], phase: str) -> list[str]:
    plan = policy.get("activation_plan", {})
    if phase == "phase_2":
        return list(plan.get("phase_2", {}).get("enabled_parameters", []))
    return list(plan.get("phase_1", {}).get("enabled_parameters", []))


def _make_change(
    param_cfg: dict[str, Any],
    current_value: float,
    mode: str,
) -> float | None:
    step = float(cast(Any, param_cfg.get("step", 0.0)))
    pmin = float(cast(Any, param_cfg.get("min")))
    pmax = float(cast(Any, param_cfg.get("max")))
    name = str(param_cfg.get("name", ""))

    if step <= 0:
        return None

    # Conservative, explicit mapping per parameter.
    if mode == "aggressive":
        if name == "MAX_HOLD_SECONDS":
            new = current_value + step
        elif name == "REENTRY_COOLDOWN_MAX_SECONDS" or name == "ENTRY_MIN_RET_3" or name == "MIN_ENTRY_SCORE" or name == "TABULAR_BUY_MIN_CONFIDENCE":
            new = current_value - step
        else:
            return None
    else:
        if name == "MAX_HOLD_SECONDS":
            new = current_value - step
        elif name == "REENTRY_COOLDOWN_MAX_SECONDS" or name == "ENTRY_MIN_RET_3" or name == "MIN_ENTRY_SCORE" or name == "TABULAR_BUY_MIN_CONFIDENCE":
            new = current_value + step
        else:
            return None

    clipped = min(max(new, pmin), pmax)
    typed = _coerce_value_for_type(
        clipped, str(param_cfg.get("type", "float")))
    if abs(typed - current_value) < 1e-12:
        return None
    return typed


def _record_acceptance(
    policy: dict[str, Any],
    env_values: dict[str, str],
    state: dict[str, Any],
    metrics: dict[str, Any],
    phase: str,
    state_updates: dict[str, Any],
) -> None:
    """Evaluate previous cycle acceptance and record it in the state."""
    acceptance = (
        policy.get("optimization_cycle", {}).get("acceptance_criteria", {})
    )
    prev_metrics = state.get("last_metrics", {}) or {}
    acceptance_ok, acceptance_reasons = _compare_acceptance(
        prev_metrics=prev_metrics,
        curr_metrics=metrics,
        acceptance=acceptance,
    )
    state_updates["last_acceptance"] = {
        "result": acceptance_ok,
        "details": acceptance_reasons,
    }

    if acceptance_ok is True:
        phase1_count = int(state.get("phase_1_successful_cycles", 0) or 0)
        if phase == "phase_1":
            state_updates["phase_1_successful_cycles"] = phase1_count + 1
        # Track stable params only when acceptance passed.
        stable: dict[str, Any] = dict(
            state.get("last_stable_params", {}) or {})
        for p in policy.get("tunable_parameters", []):
            name = str(p.get("name"))
            v = _to_float(env_values.get(name))
            if v is not None:
                stable[name] = v
        state_updates["last_stable_params"] = stable


def _tuning_gate(
    verdict: str,
    metrics: dict[str, Any],
    curr_dd: float | None,
    hard_dd: float,
    phase: str,
    state_updates: dict[str, Any],
) -> tuple[Recommendation, dict[str, Any]] | None:
    """Blocking ``no_change`` recommendation, or ``None`` when tuning may proceed.

    Each guard keeps the recommendation shape of the original inline block, so
    the orchestrator only has to forward the pair.
    """
    if verdict != "GO":
        reason = f"No tuning: scorecard verdict is {verdict}."
        return Recommendation(action="no_change", reason=reason, phase=phase), state_updates

    if curr_dd is not None and curr_dd > hard_dd:
        reason = (
            f"No tuning: hard drawdown breach ({curr_dd:.4f}% > {hard_dd:.4f}%)."
        )
        return Recommendation(action="no_change", reason=reason, phase=phase), state_updates

    if not metrics:
        reason = "No tuning: scorecard metrics are missing in status JSON."
        return Recommendation(action="no_change", reason=reason, phase=phase), state_updates

    return None


def _decide_mode(
    avg: float,
    pf: float,
    win: float,
    curr_dd: float | None,
    hard_dd: float,
) -> tuple[str, str] | None:
    """Directional mode plus its explanation, or ``None`` for mixed metrics."""
    if avg > 0 and pf >= 1.2 and win >= 50 and (curr_dd is None or curr_dd <= hard_dd * 0.7):
        mode = "aggressive"
        mode_reason = "Performance is healthy; suggest slight growth-oriented step."
    elif avg <= 0 or pf < 1.0:
        mode = "defensive"
        mode_reason = "Performance is weak; suggest safety-oriented step."
    else:
        return None
    return mode, mode_reason


def _propose_first_change(
    policy: dict[str, Any],
    enabled: list[str],
    env_values: dict[str, str],
    state_updates: dict[str, Any],
    mode: str,
    mode_reason: str,
    phase: str,
) -> tuple[Recommendation, dict[str, Any]]:
    """First adjustable enabled parameter, or a ``no_change`` fallback."""
    param_cfg_by_name = {
        str(p.get("name")): p for p in policy.get("tunable_parameters", [])
    }

    for param_name in enabled:
        cfg = param_cfg_by_name.get(param_name)
        if not cfg:
            continue
        curr_raw = env_values.get(param_name)
        curr_val = _to_float(curr_raw)
        if curr_val is None:
            # If env value is missing, seed from min.
            curr_val = float(cfg.get("min"))
        new_val = _make_change(cfg, curr_val, mode)
        if new_val is None:
            continue

        state_updates["last_recommendation"] = {
            "parameter": param_name,
            "old_value": curr_val,
            "new_value": new_val,
            "mode": mode,
            "reason": mode_reason,
            "created_utc": _utc_now(),
        }
        return (
            Recommendation(
                action="propose_change",
                reason=mode_reason,
                parameter=param_name,
                old_value=curr_val,
                new_value=new_val,
                phase=phase,
            ),
            state_updates,
        )

    return (
        Recommendation(
            action="no_change",
            reason="No tunable parameter could be adjusted within configured bounds.",
            phase=phase,
        ),
        state_updates,
    )


def recommend(
    policy: dict[str, Any],
    status: dict[str, Any],
    env_values: dict[str, str],
    state: dict[str, Any],
) -> tuple[Recommendation, dict[str, Any]]:
    phase = _resolve_phase(policy, state)
    enabled = _enabled_parameters(policy, phase)

    verdict = str(status.get("verdict", "ERROR")).upper()
    metrics = status.get("metrics", {}) or {}

    hard = policy.get("hard_guardrails", {})
    hard_dd = float(hard.get("max_drawdown_pct_hard", 3.0))
    curr_dd = _to_float(metrics.get("max_drawdown_pct"))

    state_updates: dict[str, Any] = {
        "phase": phase,
        "last_run_utc": _utc_now(),
        "last_status_verdict": verdict,
        "last_metrics": metrics,
    }

    _record_acceptance(policy, env_values, state, metrics, phase, state_updates)

    blocked = _tuning_gate(verdict, metrics, curr_dd, hard_dd, phase, state_updates)
    if blocked is not None:
        return blocked

    pf = _to_float(metrics.get("profit_factor"))
    avg = _to_float(metrics.get("avg_pnl"))
    win = _to_float(metrics.get("win_rate"))

    if pf is None or avg is None or win is None:
        reason = "No tuning: required metrics (profit_factor/avg_pnl/win_rate) missing."
        return Recommendation(action="no_change", reason=reason, phase=phase), state_updates

    decided = _decide_mode(avg, pf, win, curr_dd, hard_dd)
    if decided is None:
        return (
            Recommendation(
                action="no_change",
                reason=(
                    "No tuning: mixed metrics. Keep current settings for another cycle."
                ),
                phase=phase,
            ),
            state_updates,
        )
    mode, mode_reason = decided

    return _propose_first_change(
        policy,
        enabled,
        env_values,
        state_updates,
        mode,
        mode_reason,
        phase,
    )


def _capital_step_hint(policy: dict[str, Any], status: dict[str, Any]) -> dict[str, Any]:
    step_cfg = policy.get("capital_step_up", {})
    if not step_cfg.get("enabled", False):
        return {"eligible": False, "reason": "Capital step-up disabled."}

    metrics = status.get("metrics", {}) or {}
    verdict = str(status.get("verdict", "ERROR")).upper()
    criteria = step_cfg.get("criteria", {})

    pf = _to_float(metrics.get("profit_factor"))
    dd = _to_float(metrics.get("max_drawdown_pct"))
    req_pf = float(criteria.get("min_profit_factor", 1.25))
    max_dd = float(criteria.get("max_drawdown_pct", 2.0))

    if verdict != "GO":
        return {"eligible": False, "reason": f"Verdict is {verdict}."}
    if pf is None or dd is None:
        return {"eligible": False, "reason": "Missing profit_factor or max_drawdown_pct."}
    if pf < req_pf:
        return {"eligible": False, "reason": f"profit_factor {pf:.4f} < {req_pf:.4f}."}
    if dd > max_dd:
        return {"eligible": False, "reason": f"max_drawdown_pct {dd:.4f}% > {max_dd:.4f}%."}

    return {
        "eligible": True,
        "reason": "Current metrics satisfy point-in-time step-up gates.",
        "required_go_streak": int(criteria.get("required_go_streak", 3)),
    }


def main() -> None:
    parser = argparse.ArgumentParser(
        description="Recommend next weekly tuning change")
    parser.add_argument("--policy", default="tuning_policy.json")
    parser.add_argument(
        "--status-json", default="results/scorecards/latest_status.json")
    parser.add_argument(
        "--status-env",
        default="results/scorecards/latest_status.env",
        help=(
            "Uppercase KEY=value scorecard marker, used when the JSON marker is "
            "absent or unreadable (the Pi profile keeps STATUS_JSON_ENABLED off)."
        ),
    )
    parser.add_argument(
        "--verdict-history",
        default=None,
        help=(
            "Scorecard verdict history JSONL used as the last fallback. Defaults "
            "to $SCORECARD_VERDICT_HISTORY_FILE."
        ),
    )
    parser.add_argument("--env-file", default=".env")
    parser.add_argument(
        "--state-file", default="results/scorecards/tuning_recommender_state.json"
    )
    parser.add_argument("--output-json", default="")
    args = parser.parse_args()

    policy = _load_json(args.policy)
    status, status_source = load_status(
        args.status_json,
        status_env=args.status_env,
        verdict_history=args.verdict_history,
    )
    env_values = _parse_env(args.env_file)
    state = _state_load(args.state_file)

    rec, updates = recommend(policy, status, env_values, state)
    state.update(updates)
    _state_save(args.state_file, state)

    capital_hint = _capital_step_hint(policy, status)

    result = {
        "generated_at_utc": _utc_now(),
        "policy": args.policy,
        "status_json": args.status_json,
        "status_env": args.status_env,
        "status_source": status_source,
        "status_verdict": str(status.get("verdict", "")),
        "env_file": args.env_file,
        "state_file": args.state_file,
        "phase": rec.phase,
        "recommendation": {
            "action": rec.action,
            "reason": rec.reason,
            "parameter": rec.parameter,
            "old_value": rec.old_value,
            "new_value": rec.new_value,
        },
        "capital_step_hint": capital_hint,
        "acceptance_check": state.get("last_acceptance", {}),
    }

    text_lines = [
        "=== Tuning Recommendation ===",
        f"generated_at_utc: {result['generated_at_utc']}",
        f"phase: {rec.phase}",
        f"status_source: {status_source}",
        f"action: {rec.action}",
        f"reason: {rec.reason}",
    ]

    if rec.action == "propose_change":
        text_lines.append(
            f"proposed_change: {rec.parameter} {rec.old_value} -> {rec.new_value}"
        )
        text_lines.append(
            f"env_patch: {rec.parameter}={rec.new_value}"
        )

    text_lines.append(
        f"capital_step_eligible: {capital_hint.get('eligible')} ({capital_hint.get('reason')})"
    )

    print("\n".join(text_lines))

    if args.output_json:
        os.makedirs(os.path.dirname(args.output_json), exist_ok=True)
        with open(args.output_json, "w", encoding="utf-8") as f:
            json.dump(result, f, ensure_ascii=True, indent=2)
            f.write("\n")
        print(f"Recommendation JSON written: {args.output_json}")


if __name__ == "__main__":
    main()
