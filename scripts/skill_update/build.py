"""Combine baseline, local copy and new upstream into one candidate tree."""

from collections import Counter

from . import merge3
from .tree import File, sha256

CONFLICT = "conflict"


def build(base: dict, ours: dict, theirs: dict, labels: merge3.Labels, plumbing) -> dict:
    """Return {tree, files, conflicts, adjustments}.

    tree holds the candidate files. Where both sides changed the same lines it
    holds the conflict between markers, and the conflict is listed as well.
    """
    tree, files, conflicts = {}, [], []
    for path in sorted(set(base) | set(ours) | set(theirs)):
        file, record, found = _one(path, base.get(path), ours.get(path), theirs.get(path), labels, plumbing)
        if file is not None:
            tree[path] = file
        files.append(record)
        conflicts += [_renumber(block, len(conflicts) + 1, path) for block in found]
    adjustments = {
        path: local_changes(ours[path].data, base[path].data if path in base else b"")
        for path in ours if path not in base or ours[path].data != base[path].data
    }
    return {"tree": tree, "files": files, "conflicts": conflicts, "adjustments": adjustments}


def _renumber(block: dict, first: int, path: str) -> dict:
    """Give a conflict an id that is unique in the whole candidate, not only in its file."""
    def name(number: int) -> str:
        return f"c{first + number - 1}"

    item = {key: value for key, value in block.items() if key not in ("n", "found")}
    if item.get("suggestion") and "with" in item["suggestion"]:
        item["suggestion"] = {**item["suggestion"], "with": name(item["suggestion"]["with"])}
    if "linked" in item:
        item["linked"] = name(item["linked"])
    return {**item, "id": name(block["n"]), "file": path, "resolved": None}


def _one(path: str, base: File, ours: File, theirs: File, labels: merge3.Labels, plumbing) -> tuple:
    record = {"path": path, "in": {"base": base is not None, "ours": ours is not None, "theirs": theirs is not None}}
    conflicts = []
    content, status = _content(base, ours, theirs, labels, plumbing, conflicts)
    if content is None:
        return None, record | {"status": status}, conflicts
    mode, note, clash = _mode(base and base.mode, ours and ours.mode, theirs and theirs.mode)
    if clash:
        conflicts.append({"n": len(conflicts) + 1, "kind": "mode", "modes": {"ours": f"{ours.mode:o}", "theirs": f"{theirs.mode:o}"}})
        status = CONFLICT
    return File(mode, content), record | {"status": status, "mode_note": note}, conflicts


def _content(base: File, ours: File, theirs: File, labels: merge3.Labels, plumbing, conflicts: list) -> tuple:
    if ours is None and theirs is None:
        return None, "removed-both"
    if ours is None:
        if base is None:
            return theirs.data, "added-upstream"
        if theirs.data == base.data:
            return None, "removed-local"
        conflicts.append({"n": len(conflicts) + 1, "kind": "deleted-local", "modes": {"theirs": f"{theirs.mode:o}"}})
        return None, CONFLICT
    if theirs is None:
        if base is None:
            return ours.data, "added-local"
        if ours.data == base.data:
            return None, "removed-upstream"
        conflicts.append({"n": len(conflicts) + 1, "kind": "deleted-upstream", "modes": {"ours": f"{ours.mode:o}"}})
        return ours.data, CONFLICT
    if ours.data == theirs.data:
        return ours.data, "unchanged" if base is not None and ours.data == base.data else "identical-change"
    if base is not None:
        if ours.data == base.data:
            return theirs.data, "upstream"
        if theirs.data == base.data:
            return ours.data, "local"
    merged = merge3.merge(ours.data, base.data if base else b"", theirs.data, plumbing, labels)
    if merged["clean"]:
        return merged["content"], "merged"
    if merged["binary"]:
        conflicts.append({"n": len(conflicts) + 1, "kind": "binary", "modes": {"ours": f"{ours.mode:o}", "theirs": f"{theirs.mode:o}"}})
        return ours.data, CONFLICT
    conflicts += merged["blocks"]
    return merged["content"], CONFLICT


def _mode(base, ours, theirs) -> tuple:
    """The mode of the file in the candidate, and whether both sides changed it.

    The side that changed the mode wins. When only the local copy changed it,
    the local mode is kept and the record says so.
    """
    if ours == theirs:
        return ours, None, False
    if base == ours:
        return theirs, None, False
    if base == theirs:
        return ours, None if None in (ours, theirs) else f"本地模式 {ours:o} 保留（上游 {theirs:o}）", False
    return ours, None, True


def local_changes(ours: bytes, base: bytes) -> dict:
    """The local copy's own edit of one file: a hash for each virtual line it added or changed, and for each it deleted.

    Blank lines do not count. They carry nothing of the local copy, and a
    merged file has as many of them as both sides together.
    """
    mine = [line for line in merge3.split_lines(merge3.expand(ours)) if line.strip()]
    was = [line for line in merge3.split_lines(merge3.expand(base)) if line.strip()]
    added, removed = Counter(mine) - Counter(was), Counter(was) - Counter(mine)
    return {"added": [sha256(line) for line in sorted(added) for _ in range(added[line])],
            "removed": [sha256(line) for line in sorted(removed) for _ in range(removed[line])]}


def adjustment_status(changes: dict, content: bytes, pending: bool, upstream=frozenset(), local=None) -> dict:
    """How the local copy's own edit fared in one candidate file.

    kept: the candidate still shows the whole edit. dropped: lines the local
    copy added are missing. restored: lines the local copy deleted are back.
    deleted_in_upstream counts deleted lines the release still has, which
    stay a local difference.
    pending: the file still carries unresolved conflicts. duplicated counts
    lines that now occur more often than in the local copy, which happens when
    upstream added the same line somewhere else. Upstream and local are the
    line hashes of the two files, to tell where a line lives and how often.
    """
    added, removed = changes["added"], changes["removed"]
    status = {"status": "kept", "total": len(added), "in_upstream": 0, "missing": 0, "missing_in_upstream": 0,
              "deleted": len(removed), "deleted_in_upstream": 0, "back": 0, "back_in_upstream": 0, "duplicated": 0}
    status["in_upstream"] = sum(1 for digest in added if digest in upstream)
    status["deleted_in_upstream"] = sum(1 for digest in removed if digest in upstream)
    if pending:
        return dict(status, status="pending")
    have = Counter(sha256(line) for line in merge3.split_lines(merge3.expand(content)))
    missing = [digest for digest in added if digest not in have]
    back = [digest for digest in removed if digest in have]
    status.update(missing=len(missing), missing_in_upstream=sum(1 for digest in missing if digest in upstream),
                  back=len(back), back_in_upstream=sum(1 for digest in back if digest in upstream),
                  duplicated=sum(1 for digest in added if have[digest] > local[digest] and digest in upstream))
    return dict(status, status="dropped" if missing else "restored" if back else "kept")
