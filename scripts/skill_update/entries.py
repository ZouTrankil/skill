"""Machine entry copies: where else this machine keeps a copy of a skill."""

import json
import os
from pathlib import Path

from .errors import ToolError, Usage
from .gitio import run
from .tree import Unsupported, diff_trees, read_tree


def codex_home() -> Path:
    return Path(os.environ.get("CODEX_HOME") or Path.home() / ".codex")


def default_entry_roots(extra_roots=None) -> list:
    home = Path.home()
    roots = [home / ".agents" / "skills", codex_home() / "skills", home / ".claude" / "skills"]
    return roots + [Path(root).expanduser() for root in extra_roots or []]


def configured_entries(state_home: Path, name: str) -> list:
    """Extra entry paths from the machine-local entries.json in the state directory."""
    config = state_home / "entries.json"
    if not config.is_file():
        return []
    try:
        data = json.loads(config.read_text(encoding="utf-8"))
    except ValueError as error:
        raise Usage(f"{config} 不是合法 JSON: {error}")
    return [Path(path).expanduser() for path in data.get(name, [])]


def entry_result(path: Path, repo_copy: Path, repo_tree: dict):
    """Compare one installed entry with the repo copy. Returns None when there is no entry.

    An entry that sits inside a git checkout is read by its tracked files, the
    same way as the repo copy, so local state files do not count as differences.
    """
    if not path.is_symlink() and not path.exists():
        return None
    result = {"path": str(path), "kind": "link" if path.is_symlink() else "copy",
              "link_target": os.readlink(str(path)) if path.is_symlink() else None,
              "realpath": None, "relation": "not-directory", "read": {"kind": "all"}, "differences": None}
    real = path.resolve()
    if not real.is_dir():
        if path.is_symlink():
            result["relation"] = "broken"
        return result
    result["realpath"] = str(real)
    if real == repo_copy.resolve():
        result["relation"] = "same"
        return result
    top = git_top(real)
    if top:
        result["read"] = {"kind": "tracked", "relpath": os.path.relpath(str(real), str(top))}
    tree = read_tree(real, top, result["read"].get("relpath")) if top else read_tree(real)
    differences = diff_trees(repo_tree, tree)
    result["differences"] = {
        "modified": [item["path"] for item in differences["modified"]],
        "missing_in_entry": differences["only_in_left"],
        "extra_in_entry": differences["only_in_right"],
    }
    result["relation"] = "same" if differences["same"] else "differs"
    return result


def git_top(directory: Path):
    """The root of the git checkout that holds directory, or None."""
    result = run(["git", "-C", str(directory), "rev-parse", "--show-toplevel"])
    if result.returncode:
        return None
    return Path(result.stdout.decode("utf-8", "surrogateescape").strip())


def other_checkout(repo: Path, directory: Path):
    """The top directory of the checkout holding `directory` when it is `repo`'s repository in another checkout.

    Read from a worktree, a link to the main checkout's copy of a skill looks
    like any other entry. Its files belong to that checkout, and so does the
    registry that would have to change with them.
    """
    mine, theirs = _checkout(repo), _checkout(directory)
    if not mine or not theirs or mine[0] != theirs[0] or mine[1] == theirs[1]:
        return None
    return theirs[1]


def _checkout(directory: Path):
    """(common git directory, top directory) of the checkout holding `directory`, or None."""
    result = run(["git", "-C", str(directory), "rev-parse", "--path-format=absolute", "--git-common-dir", "--show-toplevel"])
    if result.returncode:
        return None
    common, top = result.stdout.decode("utf-8", "surrogateescape").strip().splitlines()[-2:]
    return Path(common).resolve(), Path(top).resolve()


def discover(name: str, repo_copy: Path, repo_tree: dict, roots: list, extra: list) -> dict:
    """Return {"entries": [...], "errors": [...]} for every place that holds this skill."""
    entries, errors = [], []
    for path in [root / name for root in roots] + [Path(item) for item in extra]:
        try:
            found = entry_result(path, repo_copy, repo_tree)
        except Unsupported as error:
            errors.append(f"{path}: {error}")
            continue
        if found:
            entries.append(found)
    return {"entries": entries, "errors": errors}
