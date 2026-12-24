"""Inertness guard for the capability modules ported from the 2026-11-08 archive.

``docs/ARCHITECTURE_AUDIT.md`` and ``docs/CLUSTER_ARCHITECTURE.md`` both claim
that the modules ported from the archived ``hailo8-k3s-hybrid`` branch are
capability only: they sit in the ``src/`` tree that both release profiles stage,
but nothing in either profile reaches them, and the cluster dependencies they
would need are deliberately not installed.

That claim is the reason the ports are safe to carry. This guard turns it into
an executable ratchet so a future change cannot quietly wire one of them into a
running process:

1. No other ``src`` module imports a capability module, directly or through a
   module-name string constant (which is what a dynamic import would use).
2. The capability modules only import each other along the documented edges, so
   they stay a closed component with no path back into the bot.
3. No ``deploy`` unit starts a capability module.
4. No deployment script or role references a capability module.
5. ``grpcio`` and ``prometheus_client`` stay out of every requirements file.

A port that a later change wired into a release profile on purpose is listed in
``WIRED_CAPABILITY_IMPORTERS`` together with the runtime modules allowed to
reach it, so the decision stays explicit and a second importer still fails.
"""

from __future__ import annotations

import ast
import importlib
import re
import sys
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parents[1]
SRC = ROOT / "src"

# The capability modules ported out of the archive. Each one is reachable only
# from its own tests, never from a release profile's runtime.
CAPABILITY_MODULES: frozenset[str] = frozenset({
    # Ported from the archived hailo8-k3s-hybrid branch.
    "hybrid_decision_gate",
    "hybrid_grpc_bridge",
    "hybrid_market_data_relay",
    "hybrid_monitoring",
    "hybrid_transport",
    # Ported from the archived hailo8-k3s-hybrid branch's sibling work.
    "bloom_filter",
    "german_tax_calculator",
    "dry_run_safety_store",
    "kraken_websocket_v2",
})

# A ported module that a later change wired into a release profile on purpose,
# with the runtime modules allowed to reach it. The wiring stays reviewable:
# a second importer, or wiring another capability module, still fails here.
WIRED_CAPABILITY_IMPORTERS: dict[str, tuple[str, ...]] = {
    # Wired on 2026-12-24 as the PostgreSQL backend of the cluster shared
    # safety store. The import is lazy on purpose: ``psycopg`` is not a
    # Raspberry Pi dependency, so a Pi must be able to import the coordinator
    # without it, and a missing driver is a store outage that blocks new orders
    # rather than a reason to fall back to the host-local files.
    "trading_safety_store": ("shared_safety_store",),
}

# The only imports allowed inside the capability set. The hybrid relay is the
# cluster edge tier and wires the transport, bridge, metrics and tick client
# together; nothing else may point at a capability module.
ALLOWED_CAPABILITY_EDGES: frozenset[tuple[str, str]] = frozenset({
    ("hybrid_grpc_bridge", "hybrid_transport"),
    ("hybrid_market_data_relay", "hybrid_grpc_bridge"),
    ("hybrid_market_data_relay", "hybrid_monitoring"),
    ("hybrid_market_data_relay", "hybrid_transport"),
    ("hybrid_market_data_relay", "kraken_websocket_v2"),
    ("hybrid_transport", "hybrid_decision_gate"),
})

# Dependencies the hybrid cluster tier would need. They are optional in code and
# must stay absent from the installed dependency sets, otherwise the inert
# modules would become a live import risk on the Raspberry Pi profile.
OPTIONAL_CLUSTER_DEPENDENCIES: frozenset[str] = frozenset({
    "grpcio",
    "prometheus_client",
})


def _all_src_modules() -> dict[str, Path]:
    return {
        path.stem: path
        for path in SRC.glob("*.py")
        if path.stem != "__init__" and not path.name.startswith("_")
    }


def _src_imports(path: Path) -> set[str]:
    """Return the ``src`` modules ``path`` imports, by static import statement."""
    tree = ast.parse(path.read_text(encoding="utf-8"))
    found: set[str] = set()
    for node in ast.walk(tree):
        if isinstance(node, ast.ImportFrom):
            if node.level and node.level > 0:
                if node.module:
                    found.add(node.module.split(".")[0])
            elif node.module == "src":
                found.update(alias.name for alias in node.names)
            elif node.module and node.module.startswith("src."):
                found.add(node.module.split(".")[1])
        elif isinstance(node, ast.Import):
            for alias in node.names:
                if alias.name.startswith("src."):
                    found.add(alias.name.split(".")[1])
    known = set(_all_src_modules())
    return {name for name in found if name in known}


def _string_constants(path: Path) -> set[str]:
    """Return every string constant in ``path``, used to catch dynamic imports."""
    tree = ast.parse(path.read_text(encoding="utf-8"))
    return {
        node.value
        for node in ast.walk(tree)
        if isinstance(node, ast.Constant) and isinstance(node.value, str)
    }


def _module_token(name: str) -> re.Pattern[str]:
    """Match a call-style reference to ``src/<name>.py`` or ``src.<name>``."""
    return re.compile(rf"\bsrc[./]{name}\b")


def test_every_capability_module_is_present() -> None:
    """The guard is only meaningful while the ported modules are in the tree."""
    missing = sorted(CAPABILITY_MODULES - set(_all_src_modules()))
    assert not missing, (
        f"src/{', '.join(missing)}.py is missing. The inertness claim in "
        "docs/ARCHITECTURE_AUDIT.md and the ported capability list must be "
        "updated together with the module."
    )


def test_no_other_src_module_reaches_a_capability_module() -> None:
    """No runtime module may import or name a capability module."""
    violations: list[str] = []
    for name, path in sorted(_all_src_modules().items()):
        if name in CAPABILITY_MODULES:
            continue
        for target in sorted(_src_imports(path) & CAPABILITY_MODULES):
            violations.append(f"{name}.py imports src.{target}")
        referenced = sorted(
            target
            for target in CAPABILITY_MODULES
            if any(
                target == constant or _module_token(target).search(constant)
                for constant in _string_constants(path)
            )
        )
        for target in referenced:
            violations.append(
                f"{name}.py names src.{target} in a string constant "
                "(dynamic import?)"
            )
    assert not violations, (
        "Capability module(s) became reachable from the runtime tree:\n"
        + "\n".join(violations)
        + "\nWiring a ported capability module into a release profile is a "
        "deliberate decision: update the architecture docs, the release "
        "profile prerequisites and this guard together."
    )


def test_wired_capability_modules_keep_their_documented_importers() -> None:
    """A wired port may only be reached by the runtime modules listed above."""
    modules = _all_src_modules()
    for name, allowed in sorted(WIRED_CAPABILITY_IMPORTERS.items()):
        assert name in modules, f"src/{name}.py is missing"
        importers = {
            importer
            for importer, path in sorted(modules.items())
            if importer != name and name in _src_imports(path)
        }
        unexpected = sorted(importers - set(allowed))
        assert not unexpected, (
            f"src/{name}.py gained the runtime importer(s) {unexpected}; only "
            f"{', '.join(sorted(allowed))} is documented. Wiring a capability "
            "module deeper into a release profile is a deliberate decision: "
            "update the architecture docs, the release profile prerequisites "
            "and this guard together."
        )


def test_capability_modules_stay_a_closed_component() -> None:
    """Capability modules import only each other, along the documented edges."""
    violations: list[str] = []
    for name in sorted(CAPABILITY_MODULES):
        path = SRC / f"{name}.py"
        for target in sorted(_src_imports(path)):
            if target in CAPABILITY_MODULES:
                if (name, target) not in ALLOWED_CAPABILITY_EDGES:
                    violations.append(f"{name} -> {target} is not documented")
            else:
                violations.append(
                    f"{name} -> {target} points back into the runtime tree"
                )
    assert not violations, (
        "Capability component is no longer closed:\n" + "\n".join(violations)
    )


def test_deploy_units_do_not_start_a_capability_module() -> None:
    """No systemd unit in either profile launches a capability module."""
    units = sorted(
        list(ROOT.glob("deploy/*.service")) + list(ROOT.glob("deploy/*.timer"))
    )
    assert units, "expected deploy/*.service units to exist"
    violations: list[str] = []
    for unit in units:
        text = unit.read_text(encoding="utf-8")
        for line in text.splitlines():
            if not re.match(r"^-?ExecStart(Pre)?=", line):
                continue
            for name in sorted(CAPABILITY_MODULES):
                if _module_token(name).search(line):
                    violations.append(f"{unit.name}: {line.strip()}")
    assert not violations, (
        "deploy unit(s) start a capability module:\n" + "\n".join(violations)
    )


def test_deployment_scripts_and_roles_do_not_reference_capabilities() -> None:
    """No install script, playbook or role invokes a capability module."""
    candidates: list[Path] = []
    for directory in ("scripts", "ansible", "cluster-starter"):
        base = ROOT / directory
        candidates.extend(
            path
            for path in sorted(base.rglob("*"))
            if path.is_file()
            and path.suffix in {".sh", ".yml", ".yaml", ".py", ".j2", ".conf"}
        )
    assert candidates, "expected deployment scripts and roles to exist"
    violations: list[str] = []
    for path in candidates:
        try:
            text = path.read_text(encoding="utf-8")
        except UnicodeDecodeError:  # pragma: no cover - binary template
            continue
        for name in sorted(CAPABILITY_MODULES):
            if _module_token(name).search(text):
                violations.append(str(path.relative_to(ROOT)))
    assert not violations, (
        "Deployment file(s) reference a capability module:\n"
        + "\n".join(sorted(set(violations)))
    )


def test_cluster_only_dependencies_stay_uninstalled() -> None:
    """The hybrid transport dependencies must stay optional, not installed."""
    requirements = sorted(ROOT.glob("requirements*.txt"))
    assert requirements, "expected requirements files to exist"
    violations: list[str] = []
    for path in requirements:
        text = path.read_text(encoding="utf-8")
        for dependency in sorted(OPTIONAL_CLUSTER_DEPENDENCIES):
            if re.search(rf"^\s*{re.escape(dependency)}\b", text, re.MULTILINE):
                violations.append(
                    f"{path.name} installs {dependency} (import name)"
                )
    assert not violations, (
        "Cluster-only dependency became a hard requirement:\n"
        + "\n".join(violations)
        + "\nKeep grpcio and prometheus_client optional so the inert hybrid "
        "modules cannot break the Raspberry Pi profile."
    )


@pytest.mark.parametrize("name", sorted(CAPABILITY_MODULES))
def test_capability_module_imports_without_cluster_dependencies(name: str) -> None:
    """A capability module must import with the installed dependency set only.

    The hybrid transport and metrics modules guard ``grpc`` and
    ``prometheus_client`` behind availability checks, so importing them on the
    Raspberry Pi profile has to succeed without either package.
    """
    module = importlib.import_module(f"src.{name}")
    assert module.__file__ is not None
    loaded = sorted(OPTIONAL_CLUSTER_DEPENDENCIES & set(sys.modules))
    assert not loaded, (
        f"importing src.{name} pulled in the cluster-only package(s) {loaded}"
    )
