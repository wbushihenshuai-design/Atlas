from __future__ import annotations

import sys
import tempfile
import unittest
from pathlib import Path

sys.dont_write_bytecode = True
REPO = Path(__file__).resolve().parents[3]
DELIVERY = REPO / "delivery"
if str(DELIVERY) not in sys.path:
    sys.path.insert(0, str(DELIVERY))

from security_gate import filename_finding, scan_content, scan_paths, scan_repository  # noqa: E402


class SecretGateTests(unittest.TestCase):
    def test_sensitive_paths_and_high_confidence_content_are_detected_without_disclosure(self):
        with tempfile.TemporaryDirectory(prefix="atlas-security-gate-") as name:
            root = Path(name)
            (root / "config.json").write_text("{}\n", encoding="utf-8")
            (root / ".env.production").write_text("SYNTHETIC=1\n", encoding="utf-8")
            (root / "safe.txt").write_text("ordinary text\n", encoding="utf-8")
            (root / "token.txt").write_text("sk-" + "a" * 24 + "\n", encoding="utf-8")
            findings, stats = scan_paths(root, ["config.json", ".env.production", "safe.txt", "token.txt"])
            self.assertEqual(stats["scanned_files"], 4)
            self.assertEqual({item["rule"] for item in findings}, {"runtime-config", "environment-file", "api-token"})
            serialized = str(findings)
            self.assertNotIn("sk-" + "a" * 24, serialized)
            self.assertTrue(all(len(item["match_sha256"]) == 64 for item in findings if item["match_sha256"]))

    def test_examples_are_allowed_but_private_keys_and_runtime_data_are_not(self):
        self.assertIsNone(filename_finding("config.example.json"))
        self.assertIsNone(filename_finding(".env.example"))
        self.assertEqual(filename_finding("data/atlas.db")["rule"], "sensitive-suffix")
        self.assertEqual(filename_finding("client.pem")["rule"], "sensitive-suffix")
        key = "-----BEGIN " + "PRIVATE KEY-----"
        findings = scan_content("synthetic.txt", key.encode("ascii"))
        self.assertEqual(findings[0]["rule"], "private-key")
        self.assertNotIn(key, str(findings))

    def test_current_tracked_tree_and_delivery_candidates_pass_gate(self):
        report = scan_repository(REPO)
        self.assertEqual(report["tracked"]["findings"], [])
        self.assertEqual(report["delivery_candidates"]["findings"], [])
        self.assertTrue(report["gitignore"]["ok"], report["gitignore"])
        self.assertTrue(report["ok"])


if __name__ == "__main__":
    unittest.main()
