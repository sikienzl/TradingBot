import unittest
from pathlib import Path

from scripts.check_deployment_config import find_violations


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


if __name__ == "__main__":
    unittest.main()
