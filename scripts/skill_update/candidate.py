"""Generate a candidate in the staging area and keep its manifest, reports and sources coherent."""

import json
import os
import re
import secrets
import shutil
from collections import Counter
from datetime import datetime, timezone
from pathlib import Path

from . import __version__, build, merge3, report
from .entries import configured_entries, default_entry_roots, discover, git_top
from .errors import Refused, ToolError, Usage
from .log import now_iso
from .source import open_source
from .tree import fingerprints, read_tree, sha256, write_tree

MANIFEST = "manifest.json"
RESOLVED = "resolved"
CONFLICTED = "conflicted"
DIFF = "diff"
PATCH_NOTE = "# 字符串字面量里的 \\n 转义按换行展开显示。仅供审阅，不能直接 git apply。\n"


def new_candidate_id(ref: str) -> str:
    stamp = datetime.now(timezone.utc).strftime("%Y%m%d-%H%M%S")
    return f"{stamp}-{re.sub(r'[^A-Za-z0-9._-]', '_', ref)}-{secrets.token_hex(3)}"


def create(ctx, entry: dict, ref: str = None) -> tuple:
    """Build a candidate for one external skill. Returns its directory and manifest."""
    if entry["origin"] != "external":
        raise Usage(f"{entry['name']} 是本仓库维护的技能，没有上游")
    repo_dir = ctx.skill_dir(entry)
    ours = read_tree(repo_dir, ctx.repo, entry["repo_path"])
    if not ours:
        raise ToolError(f"{repo_dir} 下没有文件")
    with open_source(ctx, entry) as source:
        if source.latest is None and ref is None:
            raise Usage(f"{entry['name']}: 上游没有匹配的发布 tag，用 --ref 指定")
        if ref:
            source.at(ref)
        base, theirs = source.files("base"), source.files("release")
        found = discover(entry["name"], repo_dir, ours, default_entry_roots(ctx.extra_roots),
                         configured_entries(ctx.home, entry["name"]))
        target = {**source.target, "version": source.version_of(theirs), "files": source.fingerprints("release")}
        baseline, warnings = dict(source.baseline), list(source.warnings)
    nonce = secrets.token_hex(4)
    labels = {"ours": f"local {nonce}", "base": f"baseline {baseline['ref']} {nonce}",
              "theirs": f"upstream {target['ref']} {nonce}"}
    built = build.build(base, ours, theirs, merge3.Labels(*labels.values()), ctx.plumbing)
    upstream = entry["upstream"]
    manifest = {
        "schema": 1,
        "tool_version": __version__,
        "candidate_id": new_candidate_id(target["ref"]),
        "skill": entry["name"],
        "created": now_iso(),
        "nonce": nonce,
        "labels": labels,
        "upstream": {"type": upstream["type"], "url": upstream.get("url") or sorted(upstream["files"].values())[0],
                     "subpath": upstream.get("subpath"), "paths": upstream.get("paths")},
        "base": baseline,
        "target": target,
        "source": {"repo": str(ctx.repo), "repo_path": entry["repo_path"], "realpath": str(repo_dir.resolve()),
                   "read": {"kind": "tracked", "relpath": entry["repo_path"]}, "files": fingerprints(ours)},
        "entries": _entry_snapshots(found["entries"], repo_dir),
        "warnings": warnings + list(found["errors"]),
        "files": {record["path"]: record for record in built["files"]},
        "conflicts": built["conflicts"],
        "adjustments": {
            "declared": [{"files": list(item["files"]), "summary": item["summary"]}
                         for item in entry.get("local_adjustments", [])],
            "files": built["adjustments"],
        },
        "license": _license(entry, built["tree"]),
        "resolutions": [],
        "verify": {"required": bool(entry.get("verify")), "ok": None, "at": None, "findings": [], "files": {}},
    }
    root = ctx.staging / entry["name"] / manifest["candidate_id"]
    root.mkdir(parents=True)
    try:
        write_tree(root / "files", built["tree"])
        _save_sources(root, "ours", ours)
        _save_sources(root, "theirs", theirs)
        for conflict in built["conflicts"]:
            if conflict["kind"] in ("content", "file"):
                _write_review(root, conflict, built["tree"][conflict["file"]].data, labels)
        manifest = refresh(ctx, root, manifest)
    except BaseException:
        shutil.rmtree(root, ignore_errors=True)
        raise
    ctx.log.event("candidate", skill=entry["name"], candidate=root.name, upstream=target["ref"],
                  conflicts=len(manifest["conflicts"]), root=str(root))
    return root, manifest


def view(root: Path, manifest: dict) -> dict:
    """The compact form of a candidate used on the command line. manifest.json in the directory has everything."""
    target, left = manifest["target"], pending(manifest)
    accepted = {item["file"] for item in manifest["resolutions"] if item["kind"] == "lost-adjustment"}
    return {
        "candidate_id": manifest["candidate_id"],
        "skill": manifest["skill"],
        "root": str(root),
        "report": str(root / "report.md"),
        "status": manifest["status"],
        "upstream": {key: target.get(key) for key in ("ref", "commit", "version", "is_latest_release")},
        "baseline": {key: manifest["base"].get(key) for key in ("ref", "commit")},
        "files": {path: record["status"] for path, record in sorted(manifest["files"].items())},
        "conflicts": [{key: item.get(key) for key in ("id", "file", "kind", "position", "suggestion", "resolved")}
                      for item in manifest["conflicts"]],
        "adjustments": {
            "declared": [{"files": item["files"], "summary": item["summary"], "status": item["status"]}
                         for item in manifest["adjustments"]["declared"]],
            "files": {path: {**{key: info[key] for key in ("status", "total", "in_upstream", "missing", "missing_in_upstream",
                                                           "deleted", "deleted_in_upstream", "back", "back_in_upstream",
                                                           "duplicated")},
                             "accepted": path in accepted}
                      for path, info in sorted(manifest["adjustments"]["files"].items())},
        },
        "license": manifest["license"],
        "warnings": manifest["warnings"],
        "resolutions": manifest["resolutions"],
        "verify": {**{key: manifest["verify"].get(key) for key in ("required", "ok", "at")}, "current": left["verified"]},
        "todo": _todo(left),
    }


def pending(manifest: dict) -> dict:
    """What still keeps a candidate from being installed."""
    accepted = {item["file"] for item in manifest["resolutions"] if item["kind"] == "lost-adjustment"}
    verified = manifest["verify"]
    return {
        "conflicts": [item["id"] for item in manifest["conflicts"] if not item["resolved"]],
        "lost": [path for path, info in sorted(manifest["adjustments"]["files"].items())
                 if info["status"] in ("dropped", "restored") and path not in accepted],
        "license": manifest["license"]["status"],
        "verify_required": bool(verified["required"]),
        "verified": bool(verified["ok"] and verified["files"] == content_marks(manifest)),
    }


def content_marks(manifest: dict) -> dict:
    """The hash of every file the candidate holds. Files the candidate drops have none."""
    return {path: item["sha256"] for path, item in manifest["files"].items() if item.get("sha256")}


def _todo(left: dict) -> list:
    """The pending items as ordered steps."""
    steps = []
    if left["conflicts"]:
        steps.append({"step": "resolve", "conflicts": left["conflicts"]})
    if left["lost"]:
        steps.append({"step": "accept-loss", "files": left["lost"]})
    if left["license"] == "missing":
        steps.append({"step": "license-missing"})
    if left["verify_required"] and not left["verified"]:
        steps.append({"step": "verify"})
    return steps


def refresh(ctx, root: Path, manifest: dict) -> dict:
    """Recompute what depends on the candidate files, then rewrite manifest, patches and report."""
    tree = read_tree(root / "files")
    for path, record in manifest["files"].items():
        record["lines"] = None
        if path not in tree:
            continue
        record.update(mode=f"{tree[path].mode:o}", sha256=sha256(tree[path].data), size=len(tree[path].data))
        original = root / "sources" / "ours" / path
        if original.is_file() and original.read_bytes() != tree[path].data:
            record["lines"] = ctx.plumbing.numstat(original.read_bytes(), tree[path].data)
    open_conflicts = [item for item in manifest["conflicts"] if not item["resolved"]]
    conflicted = {item["file"] for item in open_conflicts}
    for path, info in manifest["adjustments"]["files"].items():
        upstream = _line_hashes(root / "sources" / "theirs" / path)
        local = _line_hashes(root / "sources" / "ours" / path)
        info.update(build.adjustment_status(info, tree[path].data if path in tree else b"", path in conflicted, upstream, local))
    manifest["adjustments"]["declared"] = [_declared(item, manifest) for item in manifest["adjustments"]["declared"]]
    manifest["status"] = CONFLICTED if open_conflicts else RESOLVED if manifest["resolutions"] else "clean"
    manifest["todo"] = _todo(pending(manifest))
    write_patches(ctx, root, manifest)
    save(root, manifest)
    (root / "report.md").write_text(report.candidate_report(manifest), encoding="utf-8")
    return manifest


def save(root: Path, manifest: dict) -> None:
    temporary = root / f".{MANIFEST}.tmp"
    temporary.write_text(json.dumps(manifest, indent=2, ensure_ascii=False) + "\n", encoding="utf-8")
    os.replace(temporary, root / MANIFEST)


def open_candidate(ctx, reference: str) -> tuple:
    root = Path(reference)
    if not (root / MANIFEST).is_file():
        matches = sorted({*ctx.staging.glob(f"*/{reference}"), *ctx.staging.glob(f"*/{root.name}")})
        if len(matches) != 1:
            raise Usage(f"找不到唯一的候选 {reference}（在 {ctx.staging} 下查找）")
        root = matches[0]
    return root, json.loads((root / MANIFEST).read_text(encoding="utf-8"))


def integrity_errors(root: Path, manifest: dict) -> list:
    """Ways the candidate files differ from what the manifest recorded."""
    tree = read_tree(root / "files")
    expected = manifest["files"]
    errors = [f"多出的文件 {path}" for path in sorted(set(tree) - set(expected))]
    for path, record in sorted(expected.items()):
        if "sha256" not in record:
            continue  # a file the candidate drops
        if path not in tree:
            errors.append(f"缺少文件 {path}")
        elif sha256(tree[path].data) != record["sha256"] or f"{tree[path].mode:o}" != record["mode"]:
            errors.append(f"文件与 manifest 记录不符: {path}")
    return errors


def write_patches(ctx, root: Path, manifest: dict) -> None:
    for name, side, title in (("changes.diff", "ours", "本地副本 → 候选"), ("adjustments.diff", "theirs", "上游发布 → 候选")):
        head = (f"# skill-update 差异：{title}（{manifest['skill']} {manifest['target']['ref']}，候选 {manifest['candidate_id']}）\n"
                + PATCH_NOTE).encode()
        (root / name).write_bytes(head + ctx.plumbing.diff_dirs(*_diff_sides(ctx, root, manifest, side)))
    touched = sorted({item["file"] for item in manifest["resolutions"]})
    if touched:
        left, right = _pair(ctx.plumbing.scratch, "resolve")
        for path in touched:
            if (root / CONFLICTED / path).is_file():
                _expanded_copy(root / CONFLICTED / path, left / path)
            if (root / "files" / path).is_file():  # taking the upstream side of a deleted file leaves no file
                _expanded_copy(root / "files" / path, right / path)
        (root / "resolution.diff").write_bytes(
            "# skill-update 差异：处理前的候选 → 处理后的候选（冲突的选择和人工替换）\n".encode() + ctx.plumbing.diff_dirs(left, right))


def _diff_sides(ctx, root: Path, manifest: dict, side: str) -> tuple:
    """Copies of the changed files as the report shows them, long lines split. The diff heads each file with
    `old/` and `new/`, which is why both live under one parent."""
    left, right = _pair(ctx.plumbing.scratch, side)
    for path in manifest["files"]:
        original, candidate = root / "sources" / side / path, root / "files" / path
        if not original.is_file() and not candidate.is_file():
            continue
        if original.is_file() and candidate.is_file() and original.read_bytes() == candidate.read_bytes():
            continue
        if original.is_file():
            _expanded_copy(original, left / path)
        if candidate.is_file():
            _expanded_copy(candidate, right / path)
    return left, right


def _pair(scratch: Path, name: str) -> tuple:
    """Two empty directories, `old` and `new`, for the files one diff compares. They exist even when nothing differs."""
    left, right = scratch / DIFF / name / "old", scratch / DIFF / name / "new"
    shutil.rmtree(str(left.parent), ignore_errors=True)
    left.mkdir(parents=True)
    right.mkdir()
    return left, right


def _expanded_copy(source: Path, target: Path) -> None:
    target.parent.mkdir(parents=True, exist_ok=True)
    target.write_bytes(merge3.expand(source.read_bytes()))


def _save_sources(root: Path, side: str, sources: dict) -> None:
    write_tree(root / "sources" / side, sources)


def _write_review(root: Path, conflict: dict, content: bytes, labels: dict) -> None:
    target = root / "conflicts" / f"{conflict['id']}-{conflict['file'].replace('/', '__')}.txt"
    target.parent.mkdir(parents=True, exist_ok=True)
    target.write_text(report.conflict_review(conflict, content, labels), encoding="utf-8")


def _entry_snapshots(entries: list, repo_dir: Path) -> list:
    """Every machine entry except the repo copy itself, with the kind of read its snapshot used."""
    source = str(repo_dir.resolve())
    snapshots = []
    for item in entries:
        if not item["realpath"] or item["realpath"] == source:
            continue
        read = item["read"]
        tree = read_tree(Path(item["realpath"])) if read["kind"] == "all" else entry_tree(item)
        snapshots.append({"path": item["path"], "realpath": item["realpath"], "relation": item["relation"],
                          "read": {key: read[key] for key in ("kind", "relpath") if key in read},
                          "files": fingerprints(tree)})
    return snapshots


def entry_tree(item: dict) -> dict:
    """Read one entry the way its snapshot was taken."""
    real = Path(item["realpath"])
    if item["read"]["kind"] == "all":
        return read_tree(real)
    top = git_top(real)
    return read_tree(real, top, item["read"]["relpath"]) if top else read_tree(real)


def _license(entry: dict, tree: dict) -> dict:
    path = entry.get("license")
    if not path:
        return {"path": None, "status": "none"}
    if path not in tree:
        return {"path": path, "status": "missing"}
    recorded = entry["baseline"]["files"].get(path)
    if recorded and recorded["sha256"] != sha256(tree[path].data):
        return {"path": path, "status": "changed-upstream"}
    return {"path": path, "status": "present"}


def _declared(item: dict, manifest: dict) -> dict:
    """A declared adjustment is absorbed once the upstream release has every line the copy added and has
    deleted every line the copy deleted, so nothing local is left in its files. A deleted line the release
    still has stays a local adjustment."""
    files = [manifest["adjustments"]["files"][path] for path in item["files"] if path in manifest["adjustments"]["files"]]
    if any(info["status"] == "pending" for info in files):
        state = "pending"
    elif files and all((info["total"] or info["deleted"]) and not info["duplicated"]
                       and info["in_upstream"] == info["total"] and info["deleted_in_upstream"] == 0 for info in files):
        state = "absorbed"
    else:
        state = "kept"
    return dict(item, status=state)


def _line_hashes(path: Path) -> Counter:
    """How often each virtual line occurs in a file."""
    if not path.is_file():
        return Counter()
    return Counter(sha256(line) for line in merge3.split_lines(merge3.expand(path.read_bytes())))


def check_integrity(root: Path, manifest: dict, what: str) -> None:
    errors = integrity_errors(root, manifest)
    if errors:
        raise Refused(f"{what}已拒绝：候选 {manifest['candidate_id']} 在生成后被改动:\n  " + "\n  ".join(errors))
