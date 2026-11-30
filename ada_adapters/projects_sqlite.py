"""Local authorization records; only exact Git roots can be registered."""

from contextlib import closing, contextmanager
from datetime import datetime, timezone
import os
from pathlib import Path
import re
import sqlite3
import subprocess
from threading import Condition, Lock
from uuid import uuid4

from ada_core import AuthorizedProject

_HEX_COMMIT_RE = re.compile(r"[0-9a-fA-F]{40}|[0-9a-fA-F]{64}")
_INVALID_REF_CHARS = set(" ~^:?*[\\")


class _ProjectGate:
    """Per-project reader-writer gate with writer preference."""

    def __init__(self):
        self._cond = Condition()
        self._readers = 0
        self._writer = False
        self._waiting_writers = 0
        self.refs = 0

    def acquire_shared(self):
        with self._cond:
            while self._writer or self._waiting_writers:
                self._cond.wait()
            self._readers += 1

    def release_shared(self):
        with self._cond:
            self._readers -= 1
            if self._readers == 0:
                self._cond.notify_all()

    def acquire_exclusive(self):
        with self._cond:
            self._waiting_writers += 1
            try:
                while self._writer or self._readers:
                    self._cond.wait()
                self._writer = True
            finally:
                self._waiting_writers -= 1

    def release_exclusive(self):
        with self._cond:
            self._writer = False
            self._cond.notify_all()


_GATES_LOCK = Lock()
_PROJECT_GATES: dict[tuple[str, str], _ProjectGate] = {}


@contextmanager
def _project_gate(db_key: str, project_id: str, *, exclusive: bool):
    key = (db_key, project_id)
    with _GATES_LOCK:
        gate = _PROJECT_GATES.get(key)
        if gate is None:
            gate = _ProjectGate()
            _PROJECT_GATES[key] = gate
        gate.refs += 1
    try:
        if exclusive:
            gate.acquire_exclusive()
        else:
            gate.acquire_shared()
        try:
            yield
        finally:
            if exclusive:
                gate.release_exclusive()
            else:
                gate.release_shared()
    finally:
        with _GATES_LOCK:
            gate.refs -= 1
            if gate.refs == 0 and _PROJECT_GATES.get(key) is gate:
                del _PROJECT_GATES[key]


def _valid_git_head(text: str) -> bool:
    if _HEX_COMMIT_RE.fullmatch(text):
        return True
    if not text.startswith("ref: "):
        return False
    ref = text[5:]
    if not ref.startswith("refs/") or ".." in ref or "@{" in ref:
        return False
    if any(ord(ch) < 0x20 or ord(ch) == 0x7F or ch in _INVALID_REF_CHARS for ch in ref):
        return False
    parts = ref.split("/")
    return len(parts) >= 2 and all(
        part and not part.startswith(".") and not part.endswith(".") and not part.endswith(".lock")
        for part in parts
    )


def _local_resolve(path: Path) -> Path:
    if not path.drive.startswith("\\\\"):
        resolved = path.resolve(strict=True)
        if not resolved.drive.startswith("\\\\"):
            return resolved
    raise ValueError("Path must be local.")


def _run_git(root: Path, *args: str) -> subprocess.CompletedProcess[str]:
    return subprocess.run(
        ["git", "-C", str(root), *args],
        capture_output=True, text=True, encoding="utf-8", timeout=5, check=False,
    )


def _verify_git_repo(root: Path, git: Path, metadata: Path) -> None:
    rev = _run_git(
        root, "rev-parse", "--path-format=absolute",
        "--show-toplevel", "--git-dir", "--git-common-dir",
        "--is-bare-repository", "--is-inside-work-tree",
    )
    lines = rev.stdout.splitlines()
    if rev.returncode != 0 or len(lines) != 5 or lines[3] != "false" or lines[4] != "true":
        raise ValueError("Git did not confirm an active worktree at this root.")
    if (str(_local_resolve(Path(lines[0]))) != str(root)
            or str(_local_resolve(Path(lines[1]))) != str(git)
            or str(_local_resolve(Path(lines[2]))) != str(metadata)):
        raise ValueError("Git effective paths do not match the project root.")

    cfg = _run_git(root, "config", "--includes", "--null", "--get-regexp", r"^core\.(bare|worktree)$")
    if cfg.returncode not in (0, 1):
        raise ValueError("Git configuration is invalid.")
    if cfg.returncode == 1:
        return
    has_bare = False
    worktree_target: str | None = None
    for entry in cfg.stdout.split("\0"):
        if not entry:
            continue
        key, _, value = entry.partition("\n")
        if key == "core.bare":
            has_bare = True
        elif key == "core.worktree":
            worktree_target = value
    if has_bare:
        bare = _run_git(root, "config", "--includes", "--type=bool", "--get", "core.bare")
        if bare.returncode != 0 or bare.stdout.strip() != "false":
            raise ValueError("Bare Git repositories are not eligible.")
    if worktree_target is not None:
        if not worktree_target or worktree_target.startswith(("//", "\\\\")) or str(_local_resolve(git / worktree_target)) != str(root):
            raise ValueError("Git worktree does not match the project root.")


def _check_git_env(root: Path, git: Path, metadata: Path) -> None:
    for variable, expected in (("GIT_WORK_TREE", root), ("GIT_DIR", git), ("GIT_COMMON_DIR", metadata)):
        if variable in os.environ:
            value = os.environ[variable]
            if not value or value.startswith(("//", "\\\\")) or str(_local_resolve(Path(value))) != str(expected):
                raise ValueError(f"{variable} redirects outside the authorized Git root.")


def _read_git_pointer(file_path: Path, *, prefix: str = "") -> str:
    raw = file_path.read_text(encoding="utf-8").rstrip("\r\n")
    if prefix:
        if not raw.startswith(prefix):
            raise ValueError
        raw = raw.removeprefix(prefix)
    if not raw or "\n" in raw or "\r" in raw or raw.startswith(("//", "\\\\")):
        raise ValueError
    return raw


def project_root(path: str | Path) -> Path:
    try:
        root = _local_resolve(Path(path))
        git = root / ".git"
        if root == root.parent or str(root) == str(Path.home().resolve()) or str(_local_resolve(git)) != str(git):
            raise ValueError
        if git.is_file():
            git = _local_resolve(root / _read_git_pointer(git, prefix="gitdir: "))
        head, common = git / "HEAD", git / "commondir"
        head_text = head.read_text(encoding="utf-8").rstrip("\r\n") if head.is_file() else ""
        if head_text and _valid_git_head(head_text):
            linked = os.path.lexists(common)
            backlink = git / "gitdir"
            if linked or (git != root / ".git" and os.path.lexists(backlink)):
                if _local_resolve(git / _read_git_pointer(backlink)) != root / ".git":
                    raise ValueError("Git metadata does not point back to the project root.")
            metadata = _local_resolve(git / _read_git_pointer(common)) if linked else git
            if (metadata / "objects").is_dir() and (metadata / "refs").is_dir():
                _check_git_env(root, git, metadata)
                _verify_git_repo(root, git, metadata)
                return root
    except (OSError, RuntimeError, ValueError, subprocess.SubprocessError):
        pass
    raise ValueError("Project must be a local Git root with its own .git file or directory, not a home or drive root.")


def _now() -> str:
    return datetime.now(timezone.utc).isoformat(timespec="microseconds")


def _default_database() -> Path:
    variable, fallback = ("LOCALAPPDATA", "AppData/Local") if os.name == "nt" else ("XDG_DATA_HOME", ".local/share")
    directory = Path(os.environ.get(variable, ""))
    if not directory.is_absolute() or directory.anchor.startswith(("//", "\\\\")):
        directory = Path.home() / fallback
    if not directory.is_absolute() or directory.anchor.startswith(("//", "\\\\")):
        raise ValueError("Project authorization requires a local user data directory.")
    directory = directory.resolve()
    app_dir = directory / "ada"
    path = app_dir / "projects.db"
    resolved = path.resolve()
    if (directory.anchor.startswith(("//", "\\\\")) or app_dir.is_symlink() or path.is_symlink()
            or os.path.normcase(str(resolved)) != os.path.normcase(str(path))):
        raise ValueError("Project authorization database must stay in the local user data directory.")
    if any((ancestor / ".git").exists() for ancestor in (resolved.parent, *resolved.parent.parents)):
        raise ValueError("Project authorization database cannot reside inside a Git repository.")
    return resolved


class SqliteProjectAllowlistStore:
    def __init__(self, db_path: str | Path | None = None):
        self._path = _default_database() if db_path is None else Path(db_path).absolute()
        self._default_path = db_path is None
        self._gate_key = os.path.normcase(str(self._path.resolve()))

    @contextmanager
    def _connect(self, *, create=False):
        if not create and not self._path.exists():
            yield None
            return
        if create and self._default_path:
            self._path.parent.mkdir(mode=0o700, parents=True, exist_ok=True)
        database = self._path.as_uri() + ("?mode=rwc" if create else "?mode=rw")
        with closing(sqlite3.connect(database, uri=True, timeout=5.0)) as db, db:
            db.execute("PRAGMA busy_timeout = 5000")
            if create:
                db.execute("BEGIN IMMEDIATE")
                db.execute("""CREATE TABLE IF NOT EXISTS authorized_projects (
                    project_id TEXT NOT NULL PRIMARY KEY, alias TEXT NOT NULL UNIQUE,
                    canonical_path TEXT NOT NULL UNIQUE, created_at TEXT NOT NULL, last_used_at TEXT NOT NULL
                )""")
            has_table = create or db.execute(
                "SELECT 1 FROM sqlite_schema WHERE type = 'table' AND name = 'authorized_projects'",
            ).fetchone()
            yield db if has_table else None

    def add_project(self, path: str | Path, alias: str | None = None) -> AuthorizedProject:
        root = project_root(path)
        alias = root.name if alias is None else alias.strip()
        if not alias:
            raise ValueError("Project alias cannot be empty.")
        stamp = _now()
        project = AuthorizedProject(uuid4().hex, alias, str(root), stamp, stamp)
        try:
            with self._connect(create=True) as db:
                # IDs and aliases share the CLI's identifier namespace.
                result = db.execute("""INSERT INTO authorized_projects
                    SELECT ?, ?, ?, ?, ? WHERE NOT EXISTS (
                        SELECT 1 FROM authorized_projects WHERE project_id = ? OR alias = ?
                    )""", (project.project_id, alias, str(root), stamp, stamp, alias, project.project_id))
                if not result.rowcount:
                    raise sqlite3.IntegrityError
        except sqlite3.IntegrityError:
            raise ValueError("Project path or alias is already registered.") from None
        return project

    def list_projects(self) -> tuple[AuthorizedProject, ...]:
        with self._connect() as db:
            if db is None:
                return ()
            rows = db.execute("SELECT * FROM authorized_projects ORDER BY last_used_at DESC, alias ASC")
            return tuple(AuthorizedProject(*row) for row in rows)

    def get_project(self, project_id: str) -> AuthorizedProject | None:
        with self._connect() as db:
            if db is None:
                return None
            row = db.execute("SELECT * FROM authorized_projects WHERE project_id = ?", (project_id,)).fetchone()
        return AuthorizedProject(*row) if row else None

    def touch_last_used(self, project_id: str) -> bool:
        with self._connect() as db:
            return self._touch(db, project_id)

    @staticmethod
    def _touch(db, project_id):
        return db is not None and bool(db.execute(
            "UPDATE authorized_projects SET last_used_at = ? WHERE project_id = ?", (_now(), project_id),
        ).rowcount)

    @contextmanager
    def admit_task(self, project_id: str):
        with _project_gate(self._gate_key, project_id, exclusive=False):
            project = self.get_project(project_id)

            def mark_used() -> bool:
                try:
                    return self.touch_last_used(project_id)
                except sqlite3.Error:
                    return False

            yield project, mark_used

    def remove_project(self, identifier: str) -> bool:
        with self._connect() as db:
            if db is None:
                return False
            rows = db.execute(
                "SELECT project_id FROM authorized_projects WHERE ? IN (project_id, alias)",
                (identifier,),
            ).fetchall()
        if len(rows) != 1:
            return False
        project_id = rows[0][0]
        with _project_gate(self._gate_key, project_id, exclusive=True):
            with self._connect() as db:
                return db is not None and bool(db.execute("""DELETE FROM authorized_projects
                    WHERE project_id = ? AND ? IN (project_id, alias) AND 1 = (
                        SELECT COUNT(*) FROM authorized_projects WHERE ? IN (project_id, alias)
                    )""", (project_id, identifier, identifier)).rowcount)
