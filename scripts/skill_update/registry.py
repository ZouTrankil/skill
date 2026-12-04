"""The registry: one tracked entry per skill, holding where a copy came from and what it should be."""

import hashlib
import json
import os
import re
import shutil
from pathlib import Path

from .errors import Usage
from .tree import sha256

SCHEMA = 1
SNAPSHOTS = "baselines"
LOAD_ATTEMPTS = 5
DEFAULT_RELEASE_TAG = r"^v?(\d+)\.(\d+)\.(\d+)$"
NAME = re.compile(r"^[a-z0-9]+(-[a-z0-9]+)*$")
UPSTREAM_TYPES = ("git", "http")
COMMIT = re.compile(r"[0-9a-f]{40}|[0-9a-f]{64}")


class RegistryError(Usage):
    pass


def load(path: Path, require_baseline: bool = True, keep: dict = None) -> dict:
    """Read the registry and check it. Snapshot contents read on the way go into `keep`, by skill, path and digest.

    A writer saves the registry first and removes the snapshot directory it
    stopped pointing to right after. A reader that read the registry just
    before that save finds a snapshot failing its check, so it reads again.
    """
    try:
        raw = path.read_bytes()
        data = json.loads(raw)
    except FileNotFoundError:
        raise RegistryError(f"找不到登记文件 {path}")
    except ValueError as error:
        raise RegistryError(f"登记文件不是合法 JSON: {path}: {error}")
    for attempt in range(LOAD_ATTEMPTS):
        try:
            validate(data, path.parent, require_baseline, keep)
            return data
        except RegistryError:
            if attempt + 1 >= LOAD_ATTEMPTS or not _changed(path, raw):
                raise
            try:
                raw = path.read_bytes()
                data = json.loads(raw)
            except (OSError, ValueError):
                raise RegistryError(f"登记文件在读取时被改动，现在读不到或不是合法 JSON: {path}") from None


def _changed(path: Path, before: bytes) -> bool:
    try:
        return path.read_bytes() != before
    except OSError:
        return False


def snapshot_dir(name: str, files: dict) -> str:
    """Where an HTTP skill's baseline snapshot lives: a directory named by the content it holds.

    A snapshot directory is written once and never changed, and the saved
    registry is the one step that makes a snapshot the baseline. An interruption
    therefore leaves the old or the new baseline whole, never a mixture.
    """
    digest = hashlib.sha256("".join(f"{path}\0{files[path]['sha256']}\n" for path in sorted(files)).encode())
    return f"{SNAPSHOTS}/{name}/{digest.hexdigest()[:16]}"


def write_snapshot(registry_dir: Path, snapshot: str, content: dict) -> None:
    """Write the files of one snapshot. Repeating it completes one a crash cut short."""
    for path, data in content.items():
        target = registry_dir / snapshot / path
        target.parent.mkdir(parents=True, exist_ok=True)
        target.write_bytes(data)


def prune_snapshots(registry_dir: Path, path: Path) -> list:
    """Remove the snapshot directories the saved registry in `path` does not point to. Returns what went.

    Nothing here is worth failing a finished write for, so a directory that
    will not go is left for the next write.
    """
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return []
    kept = {entry.get("baseline", {}).get("snapshot") for entry in data.get("skills", [])}
    root = registry_dir / SNAPSHOTS
    removed = []
    for skill in sorted(root.glob("*")) if root.is_dir() else []:
        for directory in sorted(skill.iterdir()):
            if directory.is_dir() and not directory.is_symlink() and f"{SNAPSHOTS}/{skill.name}/{directory.name}" not in kept:
                shutil.rmtree(str(directory), ignore_errors=True)
                removed.append(f"{SNAPSHOTS}/{skill.name}/{directory.name}")
    return removed


def save(path: Path, data: dict) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    temporary = path.with_name(f".{path.name}.tmp-{os.getpid()}")
    temporary.write_text(dumps(data) + "\n", encoding="utf-8")
    os.replace(temporary, path)


def dumps(value, level: int = 0) -> str:
    """JSON with objects one field per line and lists of scalars on one line, so the file stays easy to read."""
    pad, inner = "  " * level, "  " * (level + 1)
    if isinstance(value, dict) and value:
        body = ",\n".join(f"{inner}{json.dumps(key, ensure_ascii=False)}: {dumps(item, level + 1)}" for key, item in value.items())
        return "{\n" + body + "\n" + pad + "}"
    if isinstance(value, list) and value and not all(_scalar(item) for item in value):
        return "[\n" + ",\n".join(f"{inner}{dumps(item, level + 1)}" for item in value) + "\n" + pad + "]"
    return json.dumps(value, ensure_ascii=False)


def _scalar(value) -> bool:
    return value is None or isinstance(value, (str, int, float, bool))


def validate(data, registry_dir: Path, require_baseline: bool = True, keep: dict = None) -> None:
    if not isinstance(data, dict) or data.get("schema") != SCHEMA or not isinstance(data.get("skills"), list):
        raise RegistryError("登记文件顶层需要 schema = 1 和 skills 列表")
    names = set()
    for entry in data["skills"]:
        if not isinstance(entry, dict) or not NAME.match(str(entry.get("name", ""))):
            raise RegistryError(f"技能名不合法: {entry.get('name') if isinstance(entry, dict) else entry}")
        if entry["name"] in names:
            raise RegistryError(f"技能重复登记: {entry['name']}")
        names.add(entry["name"])
        _validate_entry(entry, registry_dir, require_baseline, keep)


def skill(registry: dict, name: str) -> dict:
    for entry in registry["skills"]:
        if entry["name"] == name:
            return entry
    raise RegistryError(f"登记里没有技能 {name}")


def release_tag_pattern(entry: dict):
    return re.compile(entry.get("release_tag") or DEFAULT_RELEASE_TAG)


def version_key(tag: str, pattern):
    match = pattern.match(tag)
    return tuple(int(part) for part in match.groups()) if match else None


def declared_files(entry: dict) -> list:
    found = []
    for adjustment in entry.get("local_adjustments", []):
        found += adjustment["files"]
    return sorted(set(found))


def _relative(container: dict, field: str, owner: str, allow_missing: bool = False):
    value = container.get(field)
    if value is None and allow_missing:
        return None
    text = str(value)
    parts = text.split("/")
    if not text or text.startswith("/") or "\\" in text or ".." in parts or text.startswith("~"):
        raise RegistryError(f"{owner}.{field} 必须是相对路径，不能含 .. 或绝对路径: {text}")
    return text


def _is_relative(path: str) -> bool:
    return bool(path) and not path.startswith("/") and "\\" not in path and ".." not in path.split("/")


def _validate_entry(entry: dict, registry_dir: Path, require_baseline: bool, keep: dict = None) -> None:
    _relative(entry, "repo_path", entry["name"])
    if entry.get("origin") == "local":
        return
    if entry.get("origin") != "external":
        raise RegistryError(f"{entry['name']}.origin 只能是 external 或 local")
    upstream = entry.get("upstream")
    if not isinstance(upstream, dict) or upstream.get("type") not in UPSTREAM_TYPES:
        raise RegistryError(f"{entry['name']}.upstream.type 只能是 git 或 http")
    if upstream["type"] == "git":
        if not str(upstream.get("url", "")).startswith(("https://", "http://", "git://", "ssh://", "file://")):
            raise RegistryError(f"{entry['name']}.upstream.url 不是仓库地址")
        subpath = _relative(upstream, "subpath", f"{entry['name']}.upstream", allow_missing=True)
        paths = upstream.get("paths")
        if paths is not None and (not isinstance(paths, list) or not paths
                                  or not all(_is_relative(str(path)) for path in paths)):
            raise RegistryError(f"{entry['name']}.upstream.paths 需要是相对路径的列表")
        if not subpath and not paths:
            raise RegistryError(f"{entry['name']}.upstream 需要 subpath 或 paths 指明技能在上游的位置")
    else:
        files = upstream.get("files")
        if not isinstance(files, dict) or not files:
            raise RegistryError(f"{entry['name']}.upstream.files 需要 {{本地路径: 地址}}")
        for path, url in files.items():
            if not str(url).startswith(("https://", "http://")):
                raise RegistryError(f"{entry['name']}.upstream.files[{path}] 不是 http(s) 地址")
            if not _is_relative(path):
                raise RegistryError(f"{entry['name']}.upstream.files 的键必须是相对路径: {path}")
    _relative(entry, "license", entry["name"], allow_missing=True)
    for adjustment in entry.get("local_adjustments", []):
        if not isinstance(adjustment, dict) or not adjustment.get("files") or not adjustment.get("summary"):
            raise RegistryError(f"{entry['name']}.local_adjustments 的每项需要 files 和 summary")
        if not all(_is_relative(path) for path in adjustment["files"]):
            raise RegistryError(f"{entry['name']}.local_adjustments 的 files 必须是相对路径")
    verify = entry.get("verify")
    if verify is not None and (not isinstance(verify, dict) or verify.get("kind") != "am"
                               or not _is_relative(str(verify.get("cli", ""))) or not _is_relative(str(verify.get("sample", "")))):
        raise RegistryError(f"{entry['name']}.verify 需要 kind = \"am\"、cli 和 sample（相对路径）")
    if require_baseline:
        _validate_baseline(entry, registry_dir, keep)


def _validate_baseline(entry: dict, registry_dir: Path, keep: dict = None) -> None:
    owner = f"{entry['name']}.baseline"
    upstream = entry["upstream"]
    baseline = entry.get("baseline")
    if not isinstance(baseline, dict) or not baseline.get("ref") or not isinstance(baseline.get("files"), dict) or not baseline["files"]:
        raise RegistryError(f"{owner} 需要 ref 和 files 指纹；先运行 pin")
    if upstream["type"] == "git" and not COMMIT.fullmatch(str(baseline.get("commit", ""))):
        raise RegistryError(f"{owner} 缺少 commit；先运行 pin")
    for path, fingerprint in baseline["files"].items():
        if not isinstance(fingerprint, dict) or not re.fullmatch(r"[0-9a-f]{64}", str(fingerprint.get("sha256", ""))):
            raise RegistryError(f"{owner}.files[{path}] 缺少 sha256")
        if upstream["type"] == "git" and not COMMIT.fullmatch(str(fingerprint.get("git_blob", ""))):
            raise RegistryError(f"{owner}.files[{path}] 缺少 git_blob")
    if upstream["type"] != "http":
        return
    snapshot = _relative(baseline, "snapshot", owner)
    if set(baseline["files"]) != set(upstream["files"]):
        raise RegistryError(f"{owner}.files 必须与 upstream.files 的路径一致")
    for path, fingerprint in baseline["files"].items():
        source = registry_dir / snapshot / path
        try:
            content = source.read_bytes()
        except OSError:
            raise RegistryError(f"{entry['name']}: 基线快照 {snapshot}/{path} 缺失或读不到")
        if sha256(content) != fingerprint["sha256"]:
            raise RegistryError(f"{entry['name']}: 基线快照 {snapshot}/{path} 缺失或指纹不符")
        if keep is not None:
            keep[(entry["name"], path, fingerprint["sha256"])] = content
