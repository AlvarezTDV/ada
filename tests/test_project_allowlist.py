from contextlib import closing, redirect_stderr, redirect_stdout
from io import StringIO
from pathlib import Path
import sqlite3
from tempfile import TemporaryDirectory
import unittest
from unittest.mock import patch

import ada_projects
from ada_adapters.projects_sqlite import SqliteProjectAllowlistStore


class ProjectAllowlistTests(unittest.TestCase):
    def setUp(self):
        self.root = Path(self.enterContext(TemporaryDirectory())).resolve()
        self.db = self.root / "ada_state.db"
        self.store = SqliteProjectAllowlistStore(self.db)

    def test_rejects_missing_roots_and_children_without_their_own_git(self):
        (self.root / ".git").mkdir()
        (self.root / "child").mkdir()
        for path in (self.root / "missing", self.root / "child"):
            with self.subTest(path=path), self.assertRaises(ValueError):
                self.store.add_project(path)
        with patch("pathlib.Path.home", return_value=self.root), self.assertRaises(ValueError):
            self.store.add_project(self.root)
        self.assertEqual(self.store.list_projects(), ())

    def test_persists_git_directory_and_file_sorts_and_removes(self):
        first, second = (self.root / name for name in ("zeta", "alpha"))
        first.mkdir()
        second.mkdir()
        (first / ".git").mkdir()
        (second / ".git").write_text("gitdir: ../worktree", encoding="utf-8")
        with patch("ada_adapters.projects_sqlite._now", return_value="2026-11-29T12:00:00+00:00"):
            zeta = self.store.add_project(first / ".." / "zeta")
            alpha = self.store.add_project(second, "alpha")
        self.store = SqliteProjectAllowlistStore(self.db)
        self.assertEqual(self.store.list_projects(), (alpha, zeta))
        self.assertEqual(zeta.canonical_path, str(first))
        with patch("ada_adapters.projects_sqlite._now", return_value="2026-11-29T12:01:00+00:00"):
            self.assertTrue(self.store.touch_last_used(zeta.project_id))
        updated = self.store.get_project(zeta.project_id)
        self.assertEqual(updated.created_at, zeta.created_at)
        self.assertGreater(updated.last_used_at, zeta.last_used_at)
        self.assertEqual(self.store.list_projects(), (updated, alpha))
        self.assertTrue(self.store.remove_project("alpha"))
        self.assertTrue(self.store.remove_project(zeta.project_id))
        self.assertFalse(self.store.remove_project(zeta.project_id))
        self.assertIsNone(self.store.get_project(zeta.project_id))
        self.assertEqual(self.store.list_projects(), ())

    def test_cli_add_list_and_remove_use_the_local_database(self):
        (self.root / ".git").mkdir()
        out, err = StringIO(), StringIO()
        with redirect_stdout(out), redirect_stderr(err):
            self.assertEqual(ada_projects.main(["add", str(self.root), "--alias", "ada"], self.db), 0)
            self.assertEqual(ada_projects.main(["list"], self.db), 0)
            self.assertEqual(ada_projects.main(["remove", "ada"], self.db), 0)
            self.assertEqual(ada_projects.main(["remove", "ada"], self.db), 1)
        self.assertIn(str(self.root), out.getvalue())
        self.assertIn("ada", err.getvalue())
        self.assertEqual(self.store.list_projects(), ())

    def test_alias_cannot_shadow_another_project_id(self):
        first, second = self.root / "first", self.root / "second"
        for root in (first, second):
            (root / ".git").mkdir(parents=True)
        first_project = self.store.add_project(first)
        before = self.db.read_bytes()
        out, err = StringIO(), StringIO()
        with redirect_stdout(out), redirect_stderr(err):
            code = ada_projects.main(["add", str(second), "--alias", first_project.project_id], self.db)
        self.assertEqual((code, out.getvalue()), (1, ""))
        self.assertIn("already registered", err.getvalue())
        self.assertEqual(self.db.read_bytes(), before)
        self.assertEqual(self.store.list_projects(), (first_project,))

    def test_first_rejected_add_does_not_modify_existing_db(self):
        db = self.root / "existing.db"
        with closing(sqlite3.connect(db)) as sql:
            sql.execute("CREATE TABLE unrelated (id INTEGER)")
        before = db.read_bytes()
        out, err = StringIO(), StringIO()
        with redirect_stdout(out), redirect_stderr(err):
            status = ada_projects.main(["add", str(self.root / "missing")], db)
        self.assertEqual((status, out.getvalue()), (1, ""))
        self.assertIn("local Git root", err.getvalue())
        self.assertEqual(db.read_bytes(), before)
