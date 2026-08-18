import os
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

import server


class ServerTests(unittest.TestCase):
    def test_cdp_only_accepts_loopback(self):
        self.assertEqual(server._cdp_base("http://127.0.0.1:9223"), "http://127.0.0.1:9223")
        with self.assertRaises(ValueError):
            server._cdp_base("http://192.0.2.10:9223")

    def test_allowed_path_rejects_escape(self):
        with tempfile.TemporaryDirectory() as temporary:
            root = Path(temporary) / "allowed"
            root.mkdir()
            file = root / "file.txt"
            file.write_text("ok", encoding="utf-8")
            with patch.dict(os.environ, {server.ROOTS_ENV: str(root)}):
                self.assertEqual(server._allowed_path(str(file)), file.resolve())
                with self.assertRaises(PermissionError):
                    server._allowed_path(str(Path(temporary) / "outside.txt"), must_exist=False)

    def test_secret_scanner(self):
        with tempfile.TemporaryDirectory() as temporary:
            project = Path(temporary)
            (project / ".env").write_text("PASSWORD=x", encoding="utf-8")
            (project / "safe.py").write_text("print('ok')", encoding="utf-8")
            findings = server._secret_findings(project)
            self.assertTrue(any(".env" in item for item in findings))

    def test_ref_validation(self):
        self.assertIn("data-nik-mcp-ref", server._ref_expression("e12", "return true;"))
        with self.assertRaises(ValueError):
            server._ref_expression("body", "return true;")


if __name__ == "__main__":
    unittest.main()
