import hashlib
import importlib.util
import pathlib
import unittest
import uuid
import zipfile
from unittest.mock import patch

ROOT = pathlib.Path(__file__).resolve().parents[3]
spec = importlib.util.spec_from_file_location(
    "cluster_starter_release", ROOT / ".github/scripts/cluster_starter_release.py"
)
release = importlib.util.module_from_spec(spec)
spec.loader.exec_module(release)


class ReleaseTest(unittest.TestCase):
    def test_build_real_starter_and_checksum(self):
        source = ROOT / "cluster-starter"
        paths = sorted(
            path.relative_to(ROOT).as_posix()
            for path in source.rglob("*")
            if path.is_file() and release.allowed_path(path.relative_to(source).as_posix())
        )
        tracked = ("\0".join(paths) + "\0").encode()
        version = f"v1.2.3-test.{uuid.uuid4().hex}"
        archive = ROOT / f"cluster-starter-{version}.zip"
        checksum_path = archive.with_suffix(".zip.sha256")
        try:
            with patch.object(release.subprocess, "check_output", return_value=tracked):
                release.build(version, ROOT)
            checksum = checksum_path.read_text()
            self.assertEqual(checksum, f"{hashlib.sha256(archive.read_bytes()).hexdigest()}  {archive.name}\n")
            with zipfile.ZipFile(archive) as zipped:
                self.assertEqual(
                    set(zipped.namelist()),
                    {f"cluster-starter-{version}/{p.removeprefix('cluster-starter/')}" for p in paths},
                )
        finally:
            archive.unlink(missing_ok=True)
            checksum_path.unlink(missing_ok=True)

    def test_rejects_private_paths(self):
        for path in ("inventory/private/hosts.yml", "inventory/example/group_vars/vault.yml",
                     "roles/x/files/.env", "roles/x/../vault.yml", "roles/x/private.pem"):
            with self.subTest(path=path):
                self.assertFalse(release.allowed_path(path))

    def test_rejects_credentials_and_non_placeholder_inventory(self):
        for name, data in (
            ("roles/x/tasks/main.yml", b"password: actual-password\n"),
            ("roles/x/tasks/main.yml", b"-----BEGIN OPENSSH PRIVATE KEY-----\n"),
            ("inventory/vault.example.yml", b"vault_k3s_token: real-token\n"),
            ("inventory/example/hosts.yml", b"ansible_host: 192.0.2.1\n"),
        ):
            with self.subTest(name=name), self.assertRaises(ValueError):
                release.check_content(name, data)

    def test_rejects_unsafe_versions(self):
        for version in ("../v1.0.0", "v1.0.0\nbad", "v1.0", "v01.0.0", "v1.0.0;echo"):
            with self.subTest(version=version), self.assertRaises(ValueError):
                release.build(version, ROOT)

    def test_build_rejects_tracked_private_inventory(self):
        names = [f"cluster-starter/{name}" for name in release.REQUIRED]
        names.append("cluster-starter/inventory/private/hosts.yml")
        tracked = ("\0".join(names) + "\0").encode()
        with patch.object(release.subprocess, "check_output", return_value=tracked), \
                self.assertRaisesRegex(ValueError, "Unexpected starter path"):
            release.build("v1.2.3", ROOT)


class ContentStageTest(unittest.TestCase):
    """Pins each extracted check_content stage to the behaviour of the original body."""

    VAULT = (
        "vault_k3s_token: REPLACE_WITH_TOKEN\n"
        "vault_postgresql_password: REPLACE_WITH_PW\n"
        "vault_nas_credentials: REPLACE_WITH_NAS\n"
        "vault_hailo_license: REPLACE_WITH_LIC\n"
    )
    HOSTS = (
        "node1:\n"
        "  ansible_host: REPLACE_WITH_IP1\n"
        "  k3s_node_name: REPLACE_WITH_NAME1\n"
        "node2:\n"
        "  ansible_host: REPLACE_WITH_IP2\n"
        "  k3s_node_name: REPLACE_WITH_NAME2\n"
        "ansible_user: REPLACE_WITH_USER\n"
    )

    def group_vars(self, **overrides):
        lines = []
        for key in sorted(release.EXAMPLE_PLACEHOLDERS):
            value = overrides.pop(key, f"REPLACE_WITH_{key.upper()}")
            lines.append(f"{key}: {value}\n")
        if overrides:
            raise AssertionError(f"unknown placeholder keys: {sorted(overrides)}")
        lines.append("  - REPLACE_WITH_NODE1:9100\n")
        lines.append("  - REPLACE_WITH_NODE2:9100\n")
        return "".join(lines)

    def test_decode_returns_the_text_and_keeps_bom(self):
        self.assertEqual(release._decode_starter_text("README.md", "hallo ✓\n".encode()), "hallo ✓\n")
        self.assertEqual(release._decode_starter_text("README.md", b""), "")
        self.assertEqual(release._decode_starter_text("a.yml", "\ufeffx: 1\n".encode()), "\ufeffx: 1\n")

    def test_decode_rejects_non_utf8_with_the_starter_message(self):
        with self.assertRaisesRegex(ValueError, "Non-text file in starter: roles/x/files/blob.bin"):
            release._decode_starter_text("roles/x/files/blob.bin", b"\xff\xfe\x80")

    def test_decode_chains_the_decode_error(self):
        try:
            release._decode_starter_text("a.yml", b"\x80")
        except ValueError as exc:
            self.assertIsInstance(exc.__cause__, UnicodeDecodeError)
        else:  # pragma: no cover - the raise above is required
            self.fail("expected ValueError")

    def test_credential_scan_rejects_marker_material(self):
        for text in (
            "-----BEGIN OPENSSH PRIVATE KEY-----\n",
            "$ANSIBLE_VAULT;1.1;AES256\n",
            "token: ghp_" + "a" * 36 + "\n",
            "github_pat_" + "c" * 25 + "\n",
            "AKIA0123456789ABCDEF\n",
        ):
            with self.subTest(text=text[:24]), self.assertRaisesRegex(
                ValueError, "Possible credential material in roles/x/tasks/main.yml"
            ):
                release._reject_credential_material("roles/x/tasks/main.yml", text)

    def test_credential_scan_rejects_literal_assignment_values(self):
        for text in (
            "password: hunter2\n",
            "api_key: 'hunter2'\n",
            '  db_passwd   :    secret   \n',
            "my-token: literal\n",
            "API_KEY: SECRET\n",
            "password: hunter2 # inline comment\n",
            "password: REPLACE\n",
            "password: XREPLACE_WITH_A\n",
        ):
            with self.subTest(text=text.strip()), self.assertRaisesRegex(
                ValueError, "Possible literal credential in roles/x/tasks/main.yml"
            ):
                release._reject_credential_material("roles/x/tasks/main.yml", text)

    def test_credential_scan_accepts_placeholders_templates_and_blanks(self):
        for text in (
            "password:\n",
            'password: ""\n',
            "password: REPLACE_WITH_PW\n",
            "token: REPLACE_WITH_X extra\n",
            "token: '{{ vault_secret }}'\n",
            "token: {{vault_secret}}\n",
            "hostname: literal-host\n",
            "\n\n",
        ):
            with self.subTest(text=text.strip()):
                self.assertIsNone(release._reject_credential_material("a.yml", text))

    def test_credential_scan_stops_at_the_first_literal_value(self):
        with self.assertRaisesRegex(ValueError, "Possible literal credential in a.yml"):
            release._reject_credential_material("a.yml", "password: REPLACE_WITH_A\ntoken: literal\n")

    def test_vault_stage_requires_four_placeholder_keys(self):
        self.assertIsNone(release._reject_unplaceholdered_vault_keys(self.VAULT))
        variants = {
            "three keys": self.VAULT.replace("vault_hailo_license: REPLACE_WITH_LIC\n", ""),
            "five keys": self.VAULT + "vault_extra: REPLACE_WITH_E\n",
            "literal value": self.VAULT.replace("REPLACE_WITH_NAS", "secret"),
            "short prefix": self.VAULT.replace("REPLACE_WITH_NAS", "REPLACE"),
            "quoted value": self.VAULT.replace("REPLACE_WITH_NAS", '"REPLACE_WITH_NAS"'),
            "indented key": self.VAULT.replace("vault_postgresql_password", "  vault_postgresql_password"),
            "uppercase key": self.VAULT.replace("vault_k3s_token", "VAULT_k3s_token"),
            "trailing comment": self.VAULT.replace(
                "vault_k3s_token: REPLACE_WITH_TOKEN", "vault_k3s_token: REPLACE_WITH_TOKEN # note"
            ),
        }
        for label, text in variants.items():
            with self.subTest(case=label), self.assertRaisesRegex(
                ValueError, "Vault example must contain four placeholder values"
            ):
                release._reject_unplaceholdered_vault_keys(text)

    def test_vault_stage_accepts_extra_padding_and_digit_keys(self):
        text = self.VAULT.replace("vault_k3s_token: REPLACE_WITH_TOKEN", "vault_k3s_token:   REPLACE_WITH_TOKEN  ")
        text = text.replace("vault_k3s_token", "vault_k3s_token2")
        self.assertIsNone(release._reject_unplaceholdered_vault_keys(text))

    def test_hosts_stage_counts_and_placeholders(self):
        self.assertIsNone(release._reject_unplaceholdered_hosts_values(self.HOSTS))
        variants = {
            "one host": self.HOSTS.replace(
                "node2:\n  ansible_host: REPLACE_WITH_IP2\n  k3s_node_name: REPLACE_WITH_NAME2\n", ""
            ),
            "three hosts": self.HOSTS.replace(
                "ansible_user:", "node3:\n  ansible_host: REPLACE_WITH_IP3\n  k3s_node_name: REPLACE_WITH_N3\nansible_user:"
            ),
            "two users": self.HOSTS.replace(
                "ansible_user: REPLACE_WITH_USER\n", "ansible_user: REPLACE_WITH_U1\nansible_user: REPLACE_WITH_U2\n"
            ),
            "literal host": self.HOSTS.replace("ansible_host: REPLACE_WITH_IP1", "ansible_host: 192.0.2.1"),
            "missing user": self.HOSTS.replace("ansible_user: REPLACE_WITH_USER\n", ""),
            "missing node name": self.HOSTS.replace("  k3s_node_name: REPLACE_WITH_NAME1\n", ""),
            "short prefix": self.HOSTS.replace("ansible_host: REPLACE_WITH_IP1", "ansible_host: REPLACE"),
        }
        for label, text in variants.items():
            with self.subTest(case=label), self.assertRaisesRegex(
                ValueError, "Example inventory (ansible_host|k3s_node_name|ansible_user) must use placeholders"
            ):
                release._reject_unplaceholdered_hosts_values(text)

    def test_group_vars_stage_requires_every_variable(self):
        self.assertIsNone(release._reject_unplaceholdered_group_vars(self.group_vars()))
        key = "k3s_version"
        variants = {
            "missing key": self.group_vars().replace(f"{key}: REPLACE_WITH_{key.upper()}\n", ""),
            "literal value": self.group_vars(**{key: "v1.31.4"}),
            "substring placeholder": self.group_vars(**{key: "XREPLACE_WITHA"}),
            "renamed key": self.group_vars().replace(f"{key}: ", f"{key}X: "),
        }
        for label, text in variants.items():
            with self.subTest(case=label), self.assertRaisesRegex(
                ValueError, "Example variable k3s_version must use a placeholder"
            ):
                release._reject_unplaceholdered_group_vars(text)

    def test_group_vars_stage_checks_prometheus_targets(self):
        variants = {
            "one target": self.group_vars().replace("  - REPLACE_WITH_NODE2:9100\n", ""),
            "three targets": self.group_vars() + "  - REPLACE_WITH_NODE3:9100\n",
            "literal target": self.group_vars().replace("  - REPLACE_WITH_NODE1:9100", "  - node1:9100"),
            "other port": self.group_vars().replace("  - REPLACE_WITH_NODE1:9100", "  - REPLACE_WITH_NODE1:9101"),
            "deeper indent": self.group_vars().replace("  - REPLACE_WITH_NODE1:9100", "    - REPLACE_WITH_NODE1:9100"),
        }
        for label, text in variants.items():
            with self.subTest(case=label), self.assertRaisesRegex(
                ValueError, "Example Prometheus targets must use placeholders"
            ):
                release._reject_unplaceholdered_group_vars(text)

    def test_group_vars_placeholder_set_is_checked_completely(self):
        for key in sorted(release.EXAMPLE_PLACEHOLDERS):
            with self.subTest(key=key):
                text = self.group_vars(**{key: "literal"})
                with self.assertRaisesRegex(ValueError, f"Example variable {key} must use a placeholder"):
                    release._reject_unplaceholdered_group_vars(text)

    def test_check_content_only_runs_the_stage_for_its_own_file(self):
        # A vault-shaped file under another name is only credential-scanned, not placeholder-checked.
        self.assertIsNone(release.check_content("roles/x/tasks/vault.example.yml", self.VAULT.encode()))
        self.assertIsNone(release.check_content("README.md", self.group_vars().encode()))
        # and the real names do run their stage
        with self.assertRaisesRegex(ValueError, "Vault example must contain four placeholder values"):
            release.check_content("inventory/vault.example.yml", b"vault_a: REPLACE_WITH_A\n")
        with self.assertRaisesRegex(ValueError, "Example inventory ansible_host must use placeholders"):
            release.check_content("inventory/example/hosts.yml", b"ansible_host: 192.0.2.1\n")
        # EXAMPLE_PLACEHOLDERS is a set, so only the shared message tail is stable here.
        with self.assertRaisesRegex(ValueError, "Example variable .* must use a placeholder"):
            release.check_content("inventory/example/group_vars/all.yml", b"nas_share: /mnt/nas\n")

    def test_check_content_rejects_non_text_before_any_stage(self):
        with self.assertRaisesRegex(ValueError, "Non-text file in starter: inventory/vault.example.yml"):
            release.check_content("inventory/vault.example.yml", b"\xff\xfe")

    def test_check_content_accepts_the_shipped_example_files(self):
        for name in ("inventory/vault.example.yml", "inventory/example/hosts.yml", "inventory/example/group_vars/all.yml"):
            data = (ROOT / "cluster-starter" / name).read_bytes()
            with self.subTest(name=name):
                self.assertIsNone(release.check_content(name, data))


if __name__ == "__main__":
    unittest.main()
