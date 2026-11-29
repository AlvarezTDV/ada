"""Local authorization records; only exact Git roots can be registered."""

from contextlib import closing, contextmanager
from datetime import datetime, timezone
from pathlib import Path
import re
import sqlite3
from uuid import uuid4

from ada_core import AuthorizedProject


def _local_resolve(path: Path) -> Path:
    if not path.drive.startswith("\\\\"):
        resolved = path.resolve(strict=True)
        if not resolved.drive.startswith("\\\\"):
            return resolved
    raise ValueError("Path must be local.")


def project_root(path: str | Path) -> Path:
    try:
        root = _local_resolve(Path(path))
        git = root / ".git"
        if root in (root.parent, Path.home().resolve()) or str(_local_resolve(git)) != str(git):
            raise ValueError
        if git.is_file():
            pointer = git.read_text(encoding="utf-8").strip()
            if not pointer.startswith("gitdir: "):
                raise ValueError
            git = _local_resolve(root / pointer.removeprefix("gitdir: "))
        head, common = git / "HEAD", git / "commondir"
        if head.is_file() and re.fullmatch(r"ref: refs/\S+|[0-9a-fA-F]{40}|[0-9a-fA-F]{64}",
                                          head.read_text(encoding="ascii").strip()):
            metadata = _local_resolve(git / common.read_text(encoding="utf-8").strip()) if common.is_file() else git
            if (metadata / "objects").is_dir() and (metadata / "refs").is_dir():
                return root
    except (OSError, RuntimeError, ValueError):
        pass
    raise ValueError("Project must be a local Git root with its own .git file or directory, not a home or drive root.")


def _now() -> str:
    return datetime.now(timezone.utc).isoformat(timespec="microseconds")


class SqliteProjectAllowlistStore:
    def __init__(self, db_path: str | Path = "ada_state.db"):
        self._path = Path(db_path).absolute()

    @contextmanager
    def _connect(self, *, create=False):
        if not create and not self._path.exists():
            yield None
            return
        database = self._path.as_uri() + ("?mode=rwc" if create else "?mode=rw")
        with closing(sqlite3.connect(database, uri=True)) as db, db:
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
        with self._connect() as db:
            if db is not None:
                db.execute("BEGIN IMMEDIATE")
            project = self.get_project(project_id) if db is not None else None
            yield project, lambda: self._touch(db, project_id)

    def remove_project(self, identifier: str) -> bool:
        with self._connect() as db:
            return db is not None and bool(db.execute("""DELETE FROM authorized_projects
                WHERE ? IN (project_id, alias) AND 1 = (
                    SELECT COUNT(*) FROM authorized_projects WHERE ? IN (project_id, alias)
                )""", (identifier, identifier)).rowcount)
