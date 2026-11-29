"""Offline checks for the Windows background entrypoint."""

import contextlib
import io
import os
from pathlib import Path
import sqlite3
import subprocess
import sys
from tempfile import TemporaryDirectory
import unittest
from unittest.mock import patch


class ServerConfigTests(unittest.TestCase):
    def setUp(self):
        temp = TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.root = Path(temp.name)
        self.secrets = self.root / "secrets.env"

    def test_loads_literal_values_and_ignores_blank_lines_and_comments(self):
        from ada_server.config import load_secrets_file

        self.secrets.write_text(
            "  # comment\n\nADA_TOKEN=long-token==\nGROQ_API_KEY=key#not-a-comment\n"
            "OPENCODE_SERVER_PASSWORD=future-password\n", encoding="utf-8-sig",
        )
        self.assertEqual(load_secrets_file(self.secrets), {
            "ADA_TOKEN": "long-token==", "GROQ_API_KEY": "key#not-a-comment",
            "OPENCODE_SERVER_PASSWORD": "future-password",
        })

    def test_malformed_secret_lines_fail_without_echoing_input(self):
        from ada_server.config import load_secrets_file

        for line in ("private-value", "BAD KEY=private-value", "ADA_TOKEN= ",
                     "ADA_TOKEN=private-value\nADA_TOKEN=other-private-value"):
            with self.subTest(line=line):
                self.secrets.write_text(line, encoding="utf-8")
                with self.assertRaisesRegex(ValueError, r"line [12]") as error:
                    load_secrets_file(self.secrets)
                self.assertNotIn("private-value", str(error.exception))

    def test_accepts_only_loopback(self):
        from ada_server.config import ServerConfig

        self.assertEqual(ServerConfig().host, "127.0.0.1")
        for host in ("127.0.0.1", "localhost", "::1", "0.0.0.0", "8.8.8.8", "::"):
            with self.subTest(host=host):
                if host in ("127.0.0.1", "localhost", "::1"):
                    self.assertEqual(ServerConfig(host=host).host, host)
                else:
                    with self.assertRaisesRegex(ValueError, "loopback"):
                        ServerConfig(host=host)

    def test_missing_file_token_fails_before_building_runtime(self):
        from ada_server.config import ServerConfig
        from ada_server_main import build_app

        output = io.StringIO()
        with (patch.dict(os.environ, {"ADA_TOKEN": "untrusted-ambient-token"}),
              contextlib.redirect_stdout(output), contextlib.redirect_stderr(output)):
            with self.assertRaisesRegex(ValueError, "ADA_TOKEN") as error:
                build_app(ServerConfig(state_db_path=self.root / "state.db"),
                          {"GROQ_API_KEY": "private-provider-secret"})
        self.assertNotIn("private-provider-secret", str(error.exception))
        self.assertEqual(output.getvalue(), "")
        self.assertFalse((self.root / "state.db").exists())

    def test_startup_failure_works_without_console_streams(self):
        self.secrets.write_text("GROQ_API_KEY=private-provider-secret\n", encoding="utf-8")
        log = self.root / "server.log"
        result = subprocess.run(
            [sys.executable, "-B", "-c",
             "import sys; sys.stdout = sys.stderr = None; "
             "from ada_server_main import main; sys.exit(main())",
            "--provider", "Local", "--log-file", str(log)],
            env={**os.environ, "ADA_SECRETS_FILE": str(self.secrets)},
            capture_output=True, timeout=10,
        )
        self.assertEqual((result.returncode, result.stdout, result.stderr), (1, b"", b""))
        report = log.read_text(encoding="utf-8")
        self.assertIn("ADA_TOKEN", report)
        self.assertNotIn("private-provider-secret", report)

    def test_short_token_rejection_preserves_state(self):
        entrypoint = Path(__file__).resolve().parents[1] / "ada_server_main.py"
        token = "short-sample"
        self.secrets.write_text(f"ADA_TOKEN={token}\n", encoding="utf-8")
        existing = self.root / "existing.db"
        with contextlib.closing(sqlite3.connect(existing)) as db:
            db.execute("CREATE TABLE sentinel (id INTEGER)")
            db.commit()

        for db_path in (self.root / "absent.db", existing):
            with self.subTest(db=db_path.name):
                before = db_path.read_bytes() if db_path.exists() else None
                log = db_path.with_suffix(".log")
                result = subprocess.run(
                    [sys.executable, "-B", str(entrypoint), "--provider", "local",
                     "--secrets-file", str(self.secrets), "--state-db", str(db_path),
                     "--log-file", str(log)],
                    capture_output=True, timeout=10,
                )
                self.assertEqual((result.returncode, result.stdout, result.stderr), (1, b"", b""))
                report = log.read_text(encoding="utf-8")
                self.assertIn("ADA_TOKEN", report)
                self.assertNotIn(token, report)
                self.assertEqual(db_path.read_bytes() if db_path.exists() else None, before)
