"""Everything a command needs: the registry, the state directory and the log."""

import atexit
import os
import shutil
import tempfile
from pathlib import Path

from . import registry
from .errors import ToolError
from .gitio import GIT_MIN, Plumbing, git_version
from .lock import lock_file_for
from .log import Logger

LOG_FILE = "logs/skill-update.jsonl"


def default_state_home() -> Path:
    value = os.environ.get("SKILL_UPDATE_HOME")
    if value:
        return Path(value).expanduser()
    xdg = os.environ.get("XDG_STATE_HOME")
    root = Path(xdg).expanduser() if xdg else Path.home() / ".local" / "state"
    return root / "skill-update"


class Context:
    def __init__(self, repo: Path, registry_path: Path, home: Path, offline: bool, extra_roots: list,
                 log: Logger, require_baseline: bool = True):
        if git_version() < GIT_MIN:
            raise ToolError(f"需要 git {'.'.join(map(str, GIT_MIN))} 或更新版本")
        self.repo = repo
        self.registry_path = registry_path
        self.home = home
        self.offline = offline
        self.extra_roots = extra_roots
        self.log = log
        self.snapshots = {}
        self.registry = registry.load(registry_path, require_baseline, self.snapshots)
        (home / "tmp").mkdir(parents=True, exist_ok=True)
        scratch = Path(tempfile.mkdtemp(prefix="skill-update-", dir=str(home / "tmp")))
        atexit.register(shutil.rmtree, str(scratch), True)
        self.plumbing = Plumbing(scratch)

    @property
    def registry_dir(self) -> Path:
        return self.registry_path.parent

    @property
    def staging(self) -> Path:
        return self.home / "staging"

    @property
    def backups(self) -> Path:
        return self.home / "backups"

    @property
    def upstream_dir(self) -> Path:
        return self.home / "upstream"

    def skill_dir(self, entry: dict) -> Path:
        return self.repo / entry["repo_path"]

    def _lock(self, kind: str, key: str) -> Path:
        return lock_file_for(self.home / "locks", kind, key)

    def upstream_lock(self, name: str) -> Path:
        return self._lock("upstream", name)

    def target_lock(self, realpath: Path) -> Path:
        return self._lock("target", str(realpath))

    def candidate_lock(self, root: Path) -> Path:
        return self._lock("candidate", os.path.realpath(str(root)))

    def registry_lock(self) -> Path:
        return self._lock("registry", str(self.registry_path.resolve()))

    def baseline_text(self, entry: dict, path: str) -> bytes:
        """One file of an HTTP skill's baseline snapshot, as it was checked to be when this command started."""
        digest = entry["baseline"]["files"][path]["sha256"]
        found = self.snapshots.get((entry["name"], path, digest))
        return found if found is not None else (self.registry_dir / entry["baseline"]["snapshot"] / path).read_bytes()

    def load_skill(self, name: str) -> dict:
        return registry.skill(self.registry, name)

    def selected(self, names) -> list:
        if not names:
            return list(self.registry["skills"])
        return [self.load_skill(name) for name in names]
