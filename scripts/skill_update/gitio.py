import os
import subprocess
from pathlib import Path


class GitError(Exception):
    def __init__(self, argv, code, stderr):
        tail = stderr.decode("utf-8", "replace").strip().splitlines()[-1:] or [""]
        super().__init__(f"{' '.join(argv[:3])}… 退出码 {code}: {tail[0]}")
        self.argv = argv
        self.code = code
        self.stderr = stderr


def run(argv, cwd=None, env=None, stdin=None, timeout=None) -> subprocess.CompletedProcess:
    return subprocess.run(
        [str(a) for a in argv], cwd=cwd, env=env, input=stdin,
        stdout=subprocess.PIPE, stderr=subprocess.PIPE, timeout=timeout,
    )


def git_version() -> tuple:
    result = run(["git", "--version"])
    if result.returncode:
        raise GitError(["git", "--version"], result.returncode, result.stderr)
    parts = result.stdout.decode("utf-8", "replace").split()
    try:
        return tuple(int(p) for p in parts[2].split(".")[:2])
    except (IndexError, ValueError):
        return (0, 0)


GIT_MIN = (2, 35)

PLUMBING_ENV = {
    "GIT_CONFIG_NOSYSTEM": "1",
    "GIT_CONFIG_GLOBAL": os.devnull,
    "GIT_ATTR_NOSYSTEM": "1",
    "GIT_TERMINAL_PROMPT": "0",
    "LC_ALL": "C",
}
NO_LAZY_FETCH = "GIT_NO_LAZY_FETCH"


def plumbing_env(extra: dict = None) -> dict:
    env = {k: v for k, v in os.environ.items() if not k.startswith("GIT_")}
    env.update(PLUMBING_ENV)
    env.update(extra or {})
    return env


class Plumbing:
    """Git commands that read only the files given on the command line.

    They run from a scratch directory outside any repository, with system and
    user configuration disabled, so no external diff driver can be triggered.
    """

    def __init__(self, scratch: Path):
        self.scratch = scratch

    def merge_file(self, ours: bytes, base: bytes, theirs: bytes, labels) -> tuple:
        paths = []
        for name, data in zip(("ours", "base", "theirs"), (ours, base, theirs)):
            path = self.scratch / name
            path.write_bytes(data)
            paths.append(path)
        argv = ["git", "merge-file", "-p", "--zdiff3"]
        for label in labels:
            argv += ["-L", label.decode("utf-8") if isinstance(label, bytes) else str(label)]
        result = run(argv + paths, cwd=self.scratch, env=plumbing_env())
        if result.returncode > 127:
            raise GitError(argv, result.returncode, result.stderr)
        return result.stdout, result.returncode

    def numstat(self, old: bytes, new: bytes) -> tuple:
        (self.scratch / "old").write_bytes(old)
        (self.scratch / "new").write_bytes(new)
        result = run(["git", "diff", "--no-index", "--numstat", "--no-renames", "old", "new"],
                     cwd=self.scratch, env=plumbing_env())
        if result.returncode not in (0, 1):
            raise GitError(["git", "diff", "--numstat"], result.returncode, result.stderr)
        added, removed = result.stdout.decode().split()[:2]
        return (int(added), int(removed)) if added.isdigit() else None

    def diff_dirs(self, left: Path, right: Path, context: int = 3) -> bytes:
        """A unified diff of two directories that share a parent. Each file is headed by its path from there,
        so the report never shows where this machine keeps its temporary directory."""
        argv = ["git", "diff", "--no-index", "--no-color", "--no-ext-diff", f"--unified={context}",
                "--no-renames", left.name, right.name]
        result = run(argv, cwd=str(left.parent), env=plumbing_env())
        if result.returncode not in (0, 1):
            raise GitError(argv, result.returncode, result.stderr)
        return result.stdout
