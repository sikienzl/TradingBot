import hashlib
import importlib.util
import json
import pathlib
import tarfile
import tempfile
import unittest
import uuid
from unittest.mock import patch

ROOT = pathlib.Path(__file__).resolve().parents[3]
spec = importlib.util.spec_from_file_location(
    "cluster_release", ROOT / ".github/scripts/cluster_release.py"
)
release = importlib.util.module_from_spec(spec)
spec.loader.exec_module(release)


def _metadata_payload() -> dict:
    """A metadata document that satisfies the model release contract."""
    return {
        "feature_contract": "general",
        "features": ["rsi_14", "macd", "atr_pct"],
        "label_map": {"verkaufen": 0, "halten": 1, "kaufen": 2},
        "training_data_sha256": "a" * 64,
        "label_horizon": 6,
        "train_rows": 3000,
        "validation_rows": 1000,
        "validation": {
            "rows": 1000,
            "accuracy": 0.71,
            "macro_f1": 0.55,
            "threshold_macro_f1": 0.61,
            "threshold_coverage": 0.42,
        },
        "recommended_confidence_threshold": 0.45,
        "margin_threshold": 0.03,
    }


def _write_model(root: pathlib.Path, metadata: dict) -> None:
    model = root / "model/catboost_trading_model"
    model.mkdir(parents=True)
    (model / "catboost_model.cbm").write_bytes(b"catboost-bytes")
    (model / "metadata.json").write_text(json.dumps(metadata), encoding="utf-8")


class ModelProvenanceGateTest(unittest.TestCase):
    """A bundled model may only ship with the full release provenance contract."""

    def test_names_without_a_model_need_no_provenance(self):
        release.check_model_provenance(
            ["src/trading_bot.py", "deploy/trading-bot.service"]
        )

    def test_bundled_model_without_provenance_fails_the_build(self):
        legacy = {
            "trained_at": "2024-01-01T00:00:00Z",
            "features": ["rsi_14", "macd"],
            "label_map": {"verkaufen": 0, "halten": 1, "kaufen": 2},
            "validation": {"accuracy": 0.9},
        }
        with tempfile.TemporaryDirectory() as tmp:
            root = pathlib.Path(tmp)
            _write_model(root, legacy)
            with patch.object(release, "ROOT", root), self.assertRaises(ValueError) as raised:
                release.check_model_provenance(
                    ["model/catboost_trading_model/metadata.json"]
                )
        message = str(raised.exception)
        self.assertIn("does not meet the model release provenance contract", message)
        for key in ("feature_contract", "training_data_sha256", "label_horizon"):
            self.assertIn(key, message)

    def test_conformant_bundled_model_is_packaged(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = pathlib.Path(tmp)
            _write_model(root, _metadata_payload())
            with patch.object(release, "ROOT", root):
                release.check_model_provenance(
                    ["model/catboost_trading_model/metadata.json"]
                )

    def test_every_model_tracked_in_the_repository_meets_the_contract(self):
        release.check_model_provenance(release.tracked_files())


class ClusterReleaseTest(unittest.TestCase):
    def test_build_real_archive_and_checksum(self):
        version = f"v1.2.3-test.{uuid.uuid4().hex}"
        output = ROOT / "dist-cluster-test"
        try:
            archive = release.build(version, output, commit="0" * 40)
            checksum_path = pathlib.Path(f"{archive}.sha256")
            self.assertEqual(
                checksum_path.read_text(),
                f"{hashlib.sha256(archive.read_bytes()).hexdigest()}  {archive.name}\n",
            )
            with tarfile.open(archive, "r:gz") as tar:
                names = {
                    member.name.removeprefix(f"trading-cluster-{version}/")
                    for member in tar.getmembers()
                    if member.isfile()
                }
            self.assertTrue(set(release.REQUIRED).issubset(names))
            self.assertIn("version.txt", names)
            for name in (
                "cluster-starter/README.md",
                "cluster-starter/ansible.cfg",
                "cluster-starter/playbooks/site.yml",
                "cluster-starter/inventory/example/hosts.yml",
                "cluster-starter/inventory/vault.example.yml",
                "cluster-starter/roles/postgresql/tasks/main.yml",
                "cluster-starter/tests/test_disk_guard.py",
            ):
                self.assertIn(name, names)
            self.assertFalse(any("cluster-starter/.gitignore" in name for name in names))
            with tarfile.open(archive, "r:gz") as tar:
                scripts = {
                    "scripts/postgresql-analytics-backup",
                    "scripts/postgresql-analytics-restore-check",
                }
                for name in scripts:
                    member = tar.getmember(f"trading-cluster-{version}/{name}")
                    self.assertEqual(member.mode, 0o755, name)
                unit = tar.getmember(
                    f"trading-cluster-{version}/deploy/postgresql-analytics-backup.timer"
                )
                self.assertEqual(unit.mode, 0o644)
        finally:
            for path in sorted(output.glob(f"trading-cluster-{version}*")):
                path.unlink()
            output.rmdir()

    def test_archive_is_deterministic(self):
        output = ROOT / "dist-cluster-test"
        try:
            first = release.build("v1.2.3-det", output, commit="0" * 40)
            second = release.build("v1.2.3-det", ROOT / "dist-cluster-test-2", commit="0" * 40)
            self.assertEqual(
                hashlib.sha256(first.read_bytes()).hexdigest(),
                hashlib.sha256(second.read_bytes()).hexdigest(),
            )
        finally:
            for path in (ROOT / "dist-cluster-test", ROOT / "dist-cluster-test-2"):
                for member in sorted(path.glob("*")):
                    member.unlink()
                path.rmdir()

    def test_excludes_pi_only_and_oversized_paths(self):
        for name in (
            "scripts/install_pi.sh",
            "scripts/create_pi_release.sh",
            "model/fine_tuned_trading_model/adapter_model.safetensors",
            "model/hailo_model.hef",
            "tests/test_trading_bot_risk.py",
            "src/__pycache__/trading_bot.cpython-314.pyc",
            "trade_journal.csv",
            ".env",
            "ansible/inventory/hosts.yml",
            "ansible/group_vars/paper_dashboard/vault.yml",
            "ansible/.vault_pass.txt",
            "ansible/files/dashboard.key",
            "cluster-starter/inventory/production/hosts.yml",
            "cluster-starter/inventory/example/group_vars/vault.yml",
            "cluster-starter/.gitignore",
            "cluster-starter/.venv/pyvenv.cfg",
            "cluster-starter/tests/__pycache__/test_disk_guard.cpython-314.pyc",
            "cluster-starter/roles/storage/handlers/main.sh",
        ):
            with self.subTest(name=name):
                self.assertFalse(release.allowed_path(name))

    def test_includes_cluster_paths(self):
        for name in (
            "docker/hailo-shadow.Dockerfile",
            "deploy/hailo-shadow.env.example",
            "src/hailo_service.py",
            "scripts/run_public_paper_daily_report.sh",
            "scripts/postgresql-analytics-backup",
            "scripts/postgresql-analytics-restore-check",
            "deploy/postgresql-analytics-backup.timer",
            "deploy/postgresql-analytics-restore-check.timer",
            "requirements-hailo-shadow.txt",
            "requirements-hailo-server.txt",
            "model/catboost_trading_model/catboost_model.cbm",
            "src/file_integrity.py",
            "src/model_release.py",
            "src/model_release_bundle.py",
            "scripts/manage_model_release.py",
            "scripts/fetch_model_release.py",
            "scripts/pack_model_release.py",
            "scripts/manage_shared_safety_store.py",
            "src/shared_safety_store.py",
            "src/trading_safety_store.py",
            ".env.paper_kraken.example",
            "ansible/README.md",
            "ansible/playbooks/dashboard.yml",
            "ansible/inventory/hosts.yml.example",
            "ansible/group_vars/paper_dashboard/vault.yml.example",
            "ansible/roles/public_paper_dashboard/templates/dashboard.env.j2",
            "cluster-starter/README.md",
            "cluster-starter/ansible.cfg",
            "cluster-starter/requirements.yml",
            "cluster-starter/inventory/example/hosts.yml",
            "cluster-starter/inventory/example/group_vars/all.yml",
            "cluster-starter/inventory/vault.example.yml",
            "cluster-starter/playbooks/site.yml",
            "cluster-starter/roles/k3s/templates/config.yml.j2",
            "cluster-starter/roles/storage/files/inspect_disk.py",
            "cluster-starter/tests/test_disk_guard.py",
        ):
            with self.subTest(name=name):
                self.assertTrue(release.allowed_path(name))

    def test_model_channel_is_required_in_the_cluster_archive(self):
        """A node must be able to validate, install and roll back a release.

        The reader, the integrity helper, the bundle format and both node-side
        CLIs are therefore required members of the cluster archive, not optional
        extras that a node might be missing when it has to recover.
        """
        names = set(release.collect())
        for required in (
            "src/file_integrity.py",
            "src/model_release.py",
            "src/model_release_bundle.py",
            "scripts/manage_model_release.py",
            "scripts/fetch_model_release.py",
        ):
            with self.subTest(name=required):
                self.assertIn(required, release.REQUIRED)
                self.assertIn(required, names)
        # Publishing stays on the workstation that builds a candidate; the
        # cluster archive does not have to carry the packer.
        self.assertNotIn("scripts/pack_model_release.py", release.REQUIRED)
        self.assertIn("scripts/pack_model_release.py", names)

    def test_shared_safety_store_is_required_in_the_cluster_archive(self):
        """Two nodes act on one kill switch, so a node must be able to inspect it.

        A cluster node that has to recover has no repository checkout: the store,
        its configuration, the monitoring marker and the only supported operator
        CLI have to be inside the archive it was installed from. Enabling the
        shared store stays an explicit opt-in, so the host-local file profile is
        unaffected.
        """
        names = set(release.collect())
        for required in (
            "src/risk_state.py",
            "src/shared_safety_config.py",
            "src/shared_safety_health.py",
            "src/shared_safety_store.py",
            "src/trading_safety_store.py",
            "src/live_staging_readiness.py",
            "scripts/manage_shared_safety_store.py",
            "scripts/check_live_staging_readiness.py",
        ):
            with self.subTest(name=required):
                self.assertIn(required, release.REQUIRED)
                self.assertIn(required, names)

    def test_bundled_model_is_allowed_but_only_packaged_when_tracked(self):
        """The optional decision model is packaged by policy, never by wishful thinking.

        ``model/catboost_trading_model`` is allowed so a conformant model can ship,
        while nothing may be asserted about it while the repository tracks no such
        files - that is what makes the provenance gate in ``collect()`` the only
        path a model can take into an archive.
        """
        self.assertTrue(release.allowed_path("model/catboost_trading_model/catboost_model.cbm"))
        names = set(release.collect())
        self.assertNotIn("model/catboost_trading_model/catboost_model.cbm", names)
        self.assertNotIn("model/catboost_trading_model/metadata.json", names)

    def test_rejects_unsafe_paths(self):
        for name in (
            "/etc/passwd",
            "../outside.py",
            "src/../README.md",
            ".git/config",
            ".env.local",
        ):
            with self.subTest(name=name):
                self.assertFalse(release.allowed_path(name))

    def test_rejects_credentials_and_real_env_files(self):
        for name, data in (
            ("deploy/hailo-shadow.env.example", b"HAILO_API_TOKEN=super-secret-token\n"),
            ("deploy/x.env.example", b"ANALYTICS_DB_PASSWORD=hunter2\n"),
            ("deploy/private.env", b"KRAKEN_API_KEY=abc\n"),
            ("src/trading_bot.py", b"-----BEGIN OPENSSH PRIVATE KEY-----\n"),
            ("ansible/group_vars/paper_dashboard/vault.yml.example", b"$ANSIBLE_VAULT;1.1;AES256\n"),
            ("ansible/group_vars/paper_dashboard/vars.yml.example", b"vault_public_paper_dashboard_password: hunter2\n"),
            ("ansible/roles/public_paper_dashboard/defaults/main.yml", b"public_paper_dashboard_api_key: abc123\n"),
            ("cluster-starter/inventory/example/group_vars/all.yml", b"postgresql_password: hunter2\n"),
            ("cluster-starter/roles/postgresql/tasks/main.yml", b"      password: super-secret\n"),
        ):
            with self.subTest(name=name), self.assertRaises(ValueError):
                release.check_content(name, data)

    def test_accepts_placeholder_env_templates(self):
        for name, data in (
            ("deploy/hailo-shadow.env.example", b"HAILO_API_TOKEN=\n"),
            ("deploy/x.env.example", b"DASHBOARD_PASSWORD=replace-with-a-long-random-password\n"),
            ("deploy/x.env.example", b"KRAKEN_API_KEY=REPLACE_WITH_KEY\n"),
            ("ansible/group_vars/paper_dashboard/vault.yml.example", b"vault_public_paper_dashboard_password: REPLACE_WITH_LONG_RANDOM_PASSWORD\n"),
            ("ansible/group_vars/paper_dashboard/vars.yml.example", b'public_paper_dashboard_password: "{{ vault_public_paper_dashboard_password }}"\n'),
            ("ansible/roles/public_paper_dashboard/defaults/main.yml", b'public_paper_dashboard_password: ""\n'),
            ("ansible/roles/public_paper_dashboard/templates/dashboard.env.j2", b"DASHBOARD_PASSWORD={{ public_paper_dashboard_password }}\n"),
            ("cluster-starter/inventory/example/hosts.yml", b"          ansible_host: REPLACE_WITH_MASTER_IP_OR_DNS\n"),
            ("cluster-starter/roles/postgresql/tasks/main.yml", b'    password: "{{ vault_postgresql_password }}"\n'),
            ("cluster-starter/roles/k3s/templates/config.yml.j2", b"token: {{ vault_k3s_token | to_json }}\n"),
        ):
            with self.subTest(name=name):
                release.check_content(name, data)

    def test_rejects_unsafe_versions(self):
        for version in ("../v1.0.0", "v1.0.0\nbad", "v1.0", "v01.0.0", "v1.0.0;echo", "1.0.0"):
            with self.subTest(version=version), self.assertRaises(ValueError):
                release.build(version, ROOT / "dist-cluster-test")

    def test_missing_required_file_fails(self):
        remaining = [name for name in release.REQUIRED if name != "docker/hailo-shadow.Dockerfile"]
        required = tuple(remaining) + ("docker/does-not-exist.Dockerfile",)
        with patch.object(release, "REQUIRED", required), self.assertRaises(ValueError) as caught:
            release.build("v1.2.3", ROOT / "dist-cluster-test")
        self.assertIn("does-not-exist.Dockerfile", str(caught.exception))

    def test_archive_content_matches_tracked_files(self):
        output = ROOT / "dist-cluster-test"
        version = f"v1.2.3-cmp.{uuid.uuid4().hex[:8]}"
        try:
            archive = release.build(version, output)
            files = release.collect()
            with tarfile.open(archive, "r:gz") as tar:
                for name, data in files.items():
                    if name == "version.txt":
                        continue
                    self.assertEqual(tar.extractfile(f"trading-cluster-{version}/{name}").read(), data)
        finally:
            for path in sorted(output.glob("*")):
                path.unlink()
            output.rmdir()


if __name__ == "__main__":
    unittest.main()
