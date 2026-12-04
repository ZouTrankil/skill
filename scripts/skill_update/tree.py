import hashlib
import os
import stat
from pathlib import Path

from .errors import ToolError
from .gitio import run

SKIP_NAMES = {".git", ".DS_Store"}
JUNK = ".DS_Store"
EXEC = 0o100755
PLAIN = 0o100644


class Unsupported(ToolError):
    pass


class File:
    __slots__ = ("mode", "data")

    def __init__(self, mode: int, data: bytes):
        self.mode = mode
        self.data = data


class Ref:
    """A file known only by mode and upstream blob id."""

    __slots__ = ("mode", "oid")

    def __init__(self, mode: int, oid: str):
        self.mode = mode
        self.oid = oid


def sha256(data: bytes) -> str:
    return hashlib.sha256(data).hexdigest()


def git_blob_id(data: bytes, algorithm: str = "sha1") -> str:
    digest = hashlib.new(algorithm)
    digest.update(b"blob %d\0" % len(data))
    digest.update(data)
    return digest.hexdigest()


def algorithm_of(oid: str) -> str:
    return "sha256" if len(oid) == 64 else "sha1"


def tracked_paths(repo: Path, relpath: str) -> list:
    """The files under relpath that belong to the repository: tracked, or new and not ignored.

    Ignored files and Finder's .DS_Store are the owner's own (caches, local
    state) and never travel with the skill. A tracked file deleted from the
    working tree is still listed; read_dir leaves it out.
    """
    result = run(["git", "-C", repo, "ls-files", "-co", "--exclude-standard", "-z", "--", relpath])
    if result.returncode:
        return None
    prefix = relpath.strip("/") + "/"
    names = result.stdout.decode("utf-8", "surrogateescape").split("\0")
    return sorted(name[len(prefix):] for name in names if name.startswith(prefix) and os.path.basename(name) != JUNK)


def owner_files(root: Path) -> list:
    """Finder's .DS_Store files under root. They are never compared and never replaced, only left where they are."""
    return sorted(set(walked_paths(root, skip={".git"})) - set(walked_paths(root)))


def walked_paths(root: Path, skip: set = None) -> list:
    """The files under root, without the names in skip: .git and .DS_Store unless told otherwise."""
    skip = SKIP_NAMES if skip is None else skip
    found = []
    for dirpath, dirnames, filenames in os.walk(root):
        kept = []
        for name in sorted(dirnames):
            if name in skip:
                continue
            if os.path.islink(os.path.join(dirpath, name)):
                raise Unsupported(f"{os.path.join(dirpath, name)} 是符号链接，不处理")
            kept.append(name)
        dirnames[:] = kept
        base = os.path.relpath(dirpath, root)
        for name in sorted(filenames):
            if name in skip:
                continue
            found.append(name if base == "." else f"{base}/{name}")
    return found


def read_dir(root: Path, paths: list) -> dict:
    files = {}
    for rel in paths:
        path = root / rel
        try:
            info = path.lstat()
        except FileNotFoundError:
            continue  # git still lists the file, the working tree no longer has it
        if not stat.S_ISREG(info.st_mode):
            raise Unsupported(f"{path} 不是普通文件，不处理")
        files[rel] = File(EXEC if info.st_mode & 0o111 else PLAIN, path.read_bytes())
    return files


def read_tree(root: Path, repo: Path = None, relpath: str = None) -> dict:
    """Read a skill directory. Inside a repository only tracked files count."""
    paths = tracked_paths(repo, relpath) if repo is not None else None
    if paths == []:
        paths = None
    if paths is None:
        paths = walked_paths(root)
    return read_dir(root, paths)


def fingerprints(tree: dict, blob_algorithm: str = None) -> dict:
    result = {}
    for path, file in sorted(tree.items()):
        entry = {"mode": f"{file.mode:o}", "sha256": sha256(file.data), "size": len(file.data)}
        if blob_algorithm:
            entry["git_blob"] = git_blob_id(file.data, blob_algorithm)
        result[path] = entry
    return result


def refs_from_fingerprint(files: dict) -> dict:
    return {path: Ref(int(entry["mode"], 8), entry["git_blob"]) for path, entry in files.items()}


def same_file(left: File, right: File) -> bool:
    return left.data == right.data and left.mode == right.mode


def diff_refs(left: dict, right: dict) -> dict:
    """Compare two {path: Ref} trees, reported from the left side's point of view."""
    modified = [
        {"path": path, "mode": [f"{left[path].mode:o}", f"{right[path].mode:o}"] if left[path].mode != right[path].mode else None,
         "content": left[path].oid != right[path].oid}
        for path in sorted(left) if path in right and (left[path].oid != right[path].oid or left[path].mode != right[path].mode)
    ]
    return {
        "modified": modified,
        "only_in_left": sorted(path for path in left if path not in right),
        "only_in_right": sorted(path for path in right if path not in left),
        "same": not modified and left.keys() == right.keys(),
    }


def diff_trees(left: dict, right: dict) -> dict:
    """Compare two {path: File} trees, reported from the left side's point of view."""
    left_refs = {path: Ref(file.mode, sha256(file.data)) for path, file in left.items()}
    right_refs = {path: Ref(file.mode, sha256(file.data)) for path, file in right.items()}
    return diff_refs(left_refs, right_refs)


def write_tree(root: Path, tree: dict) -> None:
    for path, file in sorted(tree.items()):
        target = root / path
        target.parent.mkdir(parents=True, exist_ok=True)
        target.write_bytes(file.data)
        target.chmod(0o755 if file.mode == EXEC else 0o644)
