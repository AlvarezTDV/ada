"""Local authorization records; only exact Git roots can be registered."""

from contextlib import closing, contextmanager
from datetime import datetime, timezone
import os
from pathlib import Path
import re
import sqlite3
from threading import Condition, Lock
from uuid import uuid4

from ada_core import AuthorizedProject

_HEX_COMMIT_RE = re.compile(r"[0-9a-fA-F]{40}|[0-9a-fA-F]{64}")
_INVALID_REF_CHARS = set(" ~^:?*[\\")
_GIT_SECTION = re.compile(r'\[([a-z0-9.-]+)(?:[ \t]+("(?:[^"\\]|\\.)*"))?[ \t]*\](.*)', re.I | re.ASCII)
_GIT_KEY = re.compile(r"([a-z][a-z0-9-]*)[ \t]*(?:=(.*))?", re.I | re.ASCII)
_GIT_VALUE = re.compile(r'(?:[^"\\]|\\[btn"\\]|"(?:[^"\\]|\\[btn"\\])*")*')
_GIT_ESCAPES = {"b": "\b", "t": "\t", "n": "\n", '"': '"', "\\": "\\"}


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


def _git_config_lines(text: str):
    line = []
    quoted = escaped = comment = False
    for char in text + "\n":
        if char == "\n":
            if escaped:
                line.pop()
                escaped = False
                continue
            yield "".join(line).strip()
            line.clear()
            quoted = comment = False
        elif not comment:
            if not (escaped or quoted) and char in "#;":
                comment = True
                continue
            line.append(char)
            if escaped:
                escaped = False
            elif char == "\\":
                escaped = True
            elif char == '"':
                quoted = not quoted
    if line:
        raise ValueError("Unterminated Git config continuation.")


def _git_config_path(base: Path, value: str, *, allow_home: bool = False) -> Path:
    if not value or value.startswith(("%(", "//", "\\\\")):
        raise ValueError("Git config path must be an unambiguous local path.")
    if value.startswith("~"):
        if not allow_home or not value.startswith(("~/", "~\\")):
            raise ValueError("Git config path must be an unambiguous local path.")
        return Path.home().resolve() / value[2:]
    path = Path(value)
    if path.anchor and not path.is_absolute():
        raise ValueError("Git config path must be an unambiguous local path.")
    return base / path


def _decode_git_value(raw: str | None) -> str | None:
    if raw is None:
        return None
    if not _GIT_VALUE.fullmatch(raw):
        raise ValueError("Invalid Git config value.")
    return re.sub(r'\\(.)|"', lambda m: _GIT_ESCAPES[m[1]] if m[1] else "", raw.strip())


def _parse_git_bool(raw: str | None) -> bool:
    if raw is None:
        return True
    value = (_decode_git_value(raw) or "").lower()
    if value in {"", "false", "no", "off"} or re.fullmatch(r"[+-]?(?:0+|0x0+)[kmg]?", value):
        return False
    if value in {"true", "yes", "on"} or re.fullmatch(r"[+-]?(?:[1-9][0-9]*|0x[0-9a-f]+)[kmg]?", value):
        return True
    raise ValueError("Invalid Git boolean value.")


def _glob_to_regex(pattern: str, *, ignore_case: bool) -> re.Pattern[str]:
    out = ["^"]
    i, n = 0, len(pattern)
    while i < n:
        if pattern[i:i + 3] == "**/":
            out.append("(?:.*/)?")
            i += 3
        elif pattern[i:i + 2] == "**":
            out.append(".*")
            i += 2
        elif pattern[i] == "*":
            out.append("[^/]*")
            i += 1
        elif pattern[i] == "?":
            out.append("[^/]")
            i += 1
        else:
            out.append(re.escape(pattern[i]))
            i += 1
    out.append("$")
    return re.compile("".join(out), re.IGNORECASE if ignore_case else 0)


def _include_if_matches(condition: str, git: Path, config_dir: Path, head_text: str) -> bool:
    if condition.startswith(("gitdir:", "gitdir/i:")):
        ignore_case = condition.startswith("gitdir/i:") or os.name == "nt"
        raw_pat = condition.split(":", 1)[1].replace("\\", "/")
        if raw_pat.startswith("~/"):
            pat = Path.home().resolve().as_posix().rstrip("/") + "/" + raw_pat[2:]
        elif raw_pat.startswith("./"):
            pat = config_dir.as_posix().rstrip("/") + "/" + raw_pat[2:]
        elif raw_pat.startswith("/") or (len(raw_pat) >= 2 and raw_pat[1] == ":"):
            pat = raw_pat
        else:
            pat = "**/" + raw_pat
        if pat.endswith("/"):
            pat += "**"
        regex = _glob_to_regex(pat, ignore_case=ignore_case)
        git_posix = git.as_posix().rstrip("/")
        return bool(regex.match(git_posix) or regex.match(git_posix + "/"))
    if condition.startswith("onbranch:"):
        if not head_text.startswith("ref: refs/heads/"):
            return False
        branch = head_text.removeprefix("ref: refs/heads/")
        pat = condition.removeprefix("onbranch:")
        if pat.endswith("/"):
            pat += "**"
        return bool(_glob_to_regex(pat, ignore_case=False).match(branch))
    raise ValueError("Unsupported Git includeIf condition.")


def _check_git_configs(root: Path, git: Path, metadata: Path, head_text: str) -> None:
    count = 0
    bare = False
    worktree_val: str | None = None
    format_version = 0
    worktree_config_ext = False

    def check(path: Path, depth: int, *, allow_extensions: bool) -> None:
        nonlocal count, bare, worktree_val, format_version, worktree_config_ext
        try:
            config = _local_resolve(path)
        except FileNotFoundError:
            return
        count += 1
        if depth > 10 or count > 32 or not config.is_file():
            raise ValueError("Git config include limit exceeded or not a regular file.")
        limit = 256 * 1024
        with config.open("rb") as stream:
            data = stream.read(limit + 1)
        if len(data) > limit or b"\0" in data:
            raise ValueError("Invalid or oversized Git config.")
        section = ""
        subsection: str | None = None
        for line in _git_config_lines(data.decode("utf-8-sig").replace("\r\n", "\n")):
            if line.startswith("["):
                header = _GIT_SECTION.fullmatch(line)
                if header is None:
                    raise ValueError("Invalid Git config section.")
                name, raw_sub, tail = header.groups()
                section = name.lower()
                subsection = re.sub(r"\\(.)", r"\1", raw_sub[1:-1]) if raw_sub is not None else None
                line = tail.strip()
            if not line:
                continue
            entry = _GIT_KEY.fullmatch(line)
            if entry is None or not section:
                raise ValueError("Invalid Git config entry.")
            key, raw_value = entry[1].lower(), entry[2]
            if section == "core" and subsection is None:
                if key == "bare":
                    bare = _parse_git_bool(raw_value)
                elif key == "worktree":
                    worktree_val = _decode_git_value(raw_value) or ""
                elif key == "repositoryformatversion" and allow_extensions:
                    val = _decode_git_value(raw_value)
                    if val is None:
                        raise ValueError("Invalid repositoryformatversion.")
                    format_version = int(val)
            elif section == "extensions" and subsection is None and key == "worktreeconfig" and allow_extensions:
                worktree_config_ext = _parse_git_bool(raw_value)
            elif key == "path" and section == "include" and subsection is None:
                val = _decode_git_value(raw_value) or ""
                check(_git_config_path(config.parent, val, allow_home=True), depth + 1, allow_extensions=allow_extensions)
            elif key == "path" and section == "includeif" and subsection is not None:
                if _include_if_matches(subsection, git, config.parent, head_text):
                    val = _decode_git_value(raw_value) or ""
                    check(_git_config_path(config.parent, val, allow_home=True), depth + 1, allow_extensions=allow_extensions)

    check(metadata / "config", 0, allow_extensions=True)
    if format_version >= 1 and worktree_config_ext:
        check(git / "config.worktree", 0, allow_extensions=False)
    if bare:
        raise ValueError("Bare Git repositories are not eligible.")
    if worktree_val is not None and str(_local_resolve(_git_config_path(git, worktree_val))) != str(root):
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
            metadata = _local_resolve(git / _read_git_pointer(common)) if common.is_file() else git
            if (metadata / "objects").is_dir() and (metadata / "refs").is_dir():
                _check_git_env(root, git, metadata)
                _check_git_configs(root, git, metadata, head_text)
                return root
    except (OSError, RuntimeError, ValueError):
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
