from contextlib import closing, redirect_stderr, redirect_stdout
from io import StringIO
from pathlib import Path
import sqlite3
from tempfile import TemporaryDirectory
from threading import Event, Thread
import unittest
from unittest.mock import patch

import ada_projects
from ada_adapters import projects_sqlite
from ada_adapters.projects_sqlite import SqliteProjectAllowlistStore


def make_git_metadata(path):
    (path / "objects").mkdir(parents=True)
    (path / "refs").mkdir()
    (path / "HEAD").write_text("ref: refs/heads/main\n", encoding="ascii")


class ProjectAllowlistTests(unittest.TestCase):
    def setUp(self):
        self.root = Path(self.enterContext(TemporaryDirectory())).resolve()
        self.db = self.root / "ada_state.db"
        self.store = SqliteProjectAllowlistStore(self.db)

    def test_rejects_missing_roots_and_children_without_their_own_git(self):
        make_git_metadata(self.root / ".git")
        (self.root / "child").mkdir()
        for path in (self.root / "missing", self.root / "child"):
            with self.subTest(path=path), self.assertRaises(ValueError):
                self.store.add_project(path)
        with patch("pathlib.Path.home", return_value=self.root), self.assertRaises(ValueError):
            self.store.add_project(self.root)
        self.assertEqual(self.store.list_projects(), ())

    def test_git_markers_and_canonical_home(self):
        marker = self.root / ".git"
        marker.touch()
        with self.assertRaises(ValueError):
            self.store.add_project(self.root)
        marker.write_text("gitdir: missing\n", encoding="ascii")
        with self.assertRaises(ValueError):
            self.store.add_project(self.root)
        gitdir = self.root / "metadata"
        make_git_metadata(gitdir)
        marker.write_text("gitdir: metadata\n", encoding="ascii")
        with patch("pathlib.Path.home", return_value=gitdir / ".."), self.assertRaises(ValueError):
            self.store.add_project(self.root)

    def test_persists_git_directory_and_file_sorts_and_removes(self):
        first, second = (self.root / name for name in ("zeta", "alpha"))
        first.mkdir()
        second.mkdir()
        make_git_metadata(first / ".git")
        worktree = self.root / "worktree"
        worktree.mkdir()
        (worktree / "commondir").write_text("../zeta/.git\n", encoding="ascii")
        (worktree / "HEAD").write_text("ref: refs/heads/main\n", encoding="ascii")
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
        make_git_metadata(self.root / ".git")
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
            make_git_metadata(root / ".git")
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

    def test_validates_git_head_refs_and_allows_unicode_branches(self):
        git = self.root / ".git"
        make_git_metadata(git)
        for bad_head in (
            "ref: refs/../../bad\n",
            "ref: refs/heads/bad..name\n",
            "ref: refs/heads/bad.lock\n",
            "ref: refs/heads/bad/\n",
            "ref: refs/heads/bad name\n",
            "ref: refs/heads/bad@{1}\n",
            "ref: refs/\n",
        ):
            (git / "HEAD").write_text(bad_head, encoding="utf-8")
            with self.subTest(head=bad_head), self.assertRaises(ValueError):
                self.store.add_project(self.root)
        (git / "HEAD").write_text("ref: refs/heads/café\n", encoding="utf-8")
        project = self.store.add_project(self.root, "cafe")
        self.assertEqual(project.canonical_path, str(self.root))
        self.assertTrue(self.store.remove_project(project.project_id))
        (git / "HEAD").write_text("a" * 40 + "\n", encoding="utf-8")
        detached = self.store.add_project(self.root, "detached")
        self.assertEqual(detached.canonical_path, str(self.root))

    def test_admit_task_serializes_same_project_without_blocking_unrelated_projects(self):
        first, second, third = (self.root / name for name in ("first", "second", "third"))
        for root in (first, second, third):
            make_git_metadata(root / ".git")
        p1 = self.store.add_project(first, "first")
        p2 = self.store.add_project(second, "second")
        admitted, release, removal_started, removed_p1 = Event(), Event(), Event(), Event()
        worker_errors = []

        def hold_admission():
            try:
                with self.store.admit_task(p1.project_id) as (project, mark_used):
                    self.assertEqual(project, p1)
                    admitted.set()
                    self.assertTrue(release.wait(3))
                    self.assertTrue(mark_used())
            except BaseException as error:
                worker_errors.append(error)

        def remove_first():
            try:
                removal_started.set()
                if self.store.remove_project(p1.project_id):
                    removed_p1.set()
            except BaseException as error:
                worker_errors.append(error)

        holder = Thread(target=hold_admission)
        remover = Thread(target=remove_first)
        holder.start()
        try:
            self.assertTrue(admitted.wait(2))
            self.assertTrue(self.store.remove_project(p2.project_id))
            p3 = self.store.add_project(third, "third")
            with self.store.admit_task(p3.project_id) as (other, mark_other_used):
                self.assertEqual(other, p3)
                self.assertTrue(mark_other_used())
            remover.start()
            self.assertTrue(removal_started.wait(1))
            self.assertFalse(removed_p1.wait(0.15), "Removal overtook same-project admission")
        finally:
            release.set()
            holder.join(3)
            if remover.ident is not None:
                remover.join(3)
        self.assertEqual(worker_errors, [])
        self.assertTrue(removed_p1.is_set())
        self.assertIsNone(self.store.get_project(p1.project_id))
        self.assertEqual(self.store.get_project(p3.project_id).alias, p3.alias)
        self.assertEqual([p.name for p in self.root.glob("*.admission-*.db")], [])

    def test_long_database_filename_admits_and_removes_without_sidecars(self):
        repo = self.root / "repo"
        make_git_metadata(repo / ".git")
        long_db = self.root / ("a" * 180 + ".db")
        store = SqliteProjectAllowlistStore(long_db)
        project = store.add_project(repo, "long")
        with store.admit_task(project.project_id) as (admitted, mark_used):
            self.assertEqual(admitted, project)
            self.assertTrue(mark_used())
        self.assertTrue(store.remove_project(project.project_id))
        self.assertEqual([p.name for p in self.root.glob("*.admission-*.db")], [])

    def test_removal_does_not_follow_a_reused_alias(self):
        make_git_metadata(self.root / ".git")
        second = self.root / "second"
        make_git_metadata(second / ".git")
        first = self.store.add_project(self.root, "work")
        real_gate = projects_sqlite._project_gate

        def rebind(*args, **kwargs):
            with patch.object(projects_sqlite, "_project_gate", real_gate):
                self.assertTrue(self.store.remove_project(first.project_id))
                self.store.add_project(second, first.alias)
            return real_gate(*args, **kwargs)

        with patch.object(projects_sqlite, "_project_gate", side_effect=rebind):
            self.assertFalse(self.store.remove_project(first.alias))
        self.assertEqual([project.canonical_path for project in self.store.list_projects()], [str(second)])
