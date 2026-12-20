import stat
import unittest
from pathlib import Path

from scripts.check_deployment_config import (
    find_violations,
    is_address_checked_file,
    main,
    message_violations,
)


class DeploymentConfigCheckTests(unittest.TestCase):
    def test_allows_generic_service_account(self):
        self.assertEqual(
            find_violations(
                Path("deploy/example.service"),
                "[Service]\nUser=trading\nGroup=trading\n",
            ),
            [],
        )

    def test_rejects_non_generic_service_account_and_private_address(self):
        violations = find_violations(
            Path("deploy/example.service"),
            "[Service]\nUser=siegfried\nGroup=trading\n"
            "ExecStart=ssh siegfried@192.168.1.15\n",
        )

        self.assertEqual(len(violations), 3)
        self.assertTrue(any("User must be trading" in item for item in violations))
        self.assertTrue(any("SSH target must use trading" in item for item in violations))
        self.assertTrue(any("192.168.1.15" in item for item in violations))

    def test_rejects_private_address_in_documentation(self):
        """Docs are published, so a node address in prose leaks like one in a unit."""
        violations = find_violations(
            Path("docs/CLUSTER_ARCHITECTURE.md"),
            "| `rasp-clu-01` | `192.168.62.74` | Bot host. |\n"
            "    subgraph BotNode[CM5 rasp-clu-01 - 192.168.62.75]\n",
        )

        self.assertEqual(len(violations), 2)
        self.assertTrue(
            all("hard-coded non-loopback IPv4 address" in item for item in violations)
        )
        self.assertEqual([item.split(":")[0] for item in violations], ["1", "2"])

    def test_allows_loopback_and_bind_wildcard_in_documentation(self):
        self.assertEqual(
            find_violations(
                Path("docs/MONITORING.md"),
                "The tunnel listens on `127.0.0.1:18001` and the dashboard "
                "binds `0.0.0.0` only in the example override.\n",
            ),
            [],
        )

    def test_allows_hostname_only_topology_documentation(self):
        self.assertEqual(
            find_violations(
                Path("docs/CLUSTER_ARCHITECTURE.md"),
                "| `rasp-clu-01` | Bot/paper host. |\n"
                "| `rasp-clu-02` | Hailo inference host. |\n",
            ),
            [],
        )

    def test_does_not_address_check_unrelated_source_files(self):
        """Lockfiles and fixtures hold dotted numbers that are not addresses."""
        self.assertEqual(
            find_violations(
                Path("tests/test_public_paper_dashboard.py"),
                'ALLOWED_NETWORKS = "10.1.0.0/24,10.2.0.0/24"\n',
            ),
            [],
        )
        self.assertEqual(
            find_violations(Path("uv.lock"), 'version = "13.4.1.3"\n'),
            [],
        )

    def test_allows_loopback_and_required_node_exporter_root(self):
        self.assertEqual(
            find_violations(
                Path("deploy/node-exporter-textfile.service"),
                "[Service]\nUser=root\nExecStart=/bin/ln -s 127.0.0.1\n",
            ),
            [],
        )

    def test_rejects_private_address_in_release_notes(self):
        """release_notes/vX.txt is published verbatim as a Release notes asset."""
        violations = find_violations(
            Path("release_notes/v1.0.99.txt"),
            "Install the package on rasp-clu-01 (192.168.62.74) first.\n",
        )
        self.assertEqual(len(violations), 1)
        self.assertIn("hard-coded non-loopback IPv4 address", violations[0])

    def test_release_notes_are_address_checked_but_requirement_lists_are_not(self):
        self.assertTrue(is_address_checked_file(Path("release_notes/v1.0.38.txt")))
        self.assertFalse(is_address_checked_file(Path("requirements-pi.txt")))
        self.assertFalse(is_address_checked_file(Path("catboost_info/tmp/x.txt")))


class CommitMessageCheckTests(unittest.TestCase):
    """Commit messages and pull request text are published like the code is."""

    def test_rejects_site_local_address_in_commit_message(self):
        violations = message_violations(
            "Refer to the bot node by hostname\n\n"
            "The recorder on 192.168.62.74 kept writing candles.\n"
        )
        self.assertEqual(len(violations), 1)
        self.assertIn("192.168.62.74", violations[0])
        self.assertTrue(violations[0].startswith("3:"))

    def test_rejects_other_site_local_ranges(self):
        text = "10.20.30.40 172.16.9.9 169.254.1.1\n"
        self.assertEqual(len(message_violations(text)), 3)

    def test_only_the_private_part_of_the_172_block_is_rejected(self):
        """A /12 is bounded, so an address just outside it stays clean."""
        self.assertEqual(len(message_violations("172.16.0.1 172.31.255.255")), 2)
        self.assertEqual(message_violations("172.15.255.255 172.32.0.1"), [])

    def test_allows_hostnames_versions_and_public_addresses_in_messages(self):
        """Free text carries four-part versions; only site-local ranges leak."""
        self.assertEqual(
            message_violations(
                "Bump catboost to 1.2.3.4 and onnxruntime to 9.26.0.51\n\n"
                "Checked against rasp-clu-01, 127.0.0.1:18001 and 0.0.0.0.\n"
                "Public endpoint 203.0.113.7 is unrelated documentation.\n"
            ),
            [],
        )


class PublishedStringCheckTests(unittest.TestCase):
    """A pull request title becomes a merge commit subject; a branch name is public."""

    def test_pr_title_with_site_local_address_fails_the_check(self):
        self.assertEqual(
            main(["--pr-title", "Point the tunnel at 192.168.62.74"]),
            1,
        )

    def test_branch_name_with_site_local_address_fails_the_check(self):
        self.assertEqual(main(["--branch-name", "fix/tunnel-192.168.62.74"]), 1)

    def test_clean_title_and_branch_name_pass(self):
        self.assertEqual(
            main(
                [
                    "--pr-title",
                    "Refer to rasp-clu-01 by hostname, not 203.0.113.7",
                    "--branch-name",
                    "chore/scrub-node-addresses",
                ]
            ),
            0,
        )


class LocalHookTests(unittest.TestCase):
    """The commit-msg hook is the local half of the same rule."""

    def test_commit_msg_hook_runs_the_deployment_check(self):
        hook = Path(".githooks/commit-msg")
        self.assertTrue(hook.is_file(), "the commit-msg hook is missing")
        self.assertTrue(
            hook.stat().st_mode & stat.S_IXUSR,
            "the commit-msg hook is not executable",
        )
        text = hook.read_text(encoding="utf-8")
        self.assertIn("scripts/check_deployment_config.py", text)
        self.assertIn("--message-file", text)

    def test_pre_commit_hook_checks_the_branch_name(self):
        hook = Path(".githooks/pre-commit")
        self.assertTrue(hook.is_file(), "the pre-commit hook is missing")
        self.assertTrue(
            hook.stat().st_mode & stat.S_IXUSR,
            "the pre-commit hook is not executable",
        )
        text = hook.read_text(encoding="utf-8")
        self.assertIn("--staged", text)
        self.assertIn("--branch-name", text)
        self.assertIn("git symbolic-ref", text)


if __name__ == "__main__":
    unittest.main()
