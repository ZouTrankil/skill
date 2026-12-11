"""Apply the operator's choices to a candidate that still carries conflicts."""

import shutil
from pathlib import Path

from . import candidate, report
from .errors import Refused, ToolError
from .log import now_iso
from .lock import exclusive_lock
from .tree import PLAIN, File, read_tree, write_tree

CONTENT_KINDS = ("content", "file")
SIDES = ("ours", "theirs")
LOST = ("dropped", "restored")


def resolve(ctx, reference: str, sides: dict, take_suggested: bool, replacements: dict, accept_loss: list,
            reason: str) -> tuple:
    """Apply the operator's choices. Returns the candidate's directory and updated manifest.

    Conflicts that get no choice here stay open. A later call can finish them.
    """
    root, manifest = candidate.open_candidate(ctx, reference)
    with exclusive_lock(ctx.candidate_lock(root), candidate=str(root), purpose="resolve"):
        candidate.check_integrity(root, manifest, "处理冲突")
        _resolve(ctx, root, manifest, sides, take_suggested, replacements, accept_loss, reason)
    return root, manifest


def _resolve(ctx, root: Path, manifest: dict, sides: dict, take_suggested: bool, replacements: dict,
             accept_loss: list, reason: str) -> None:
    adjusted = manifest["adjustments"]["files"]
    kept = [path for path in accept_loss if adjusted.get(path, {}).get("status") not in LOST]
    if kept:
        raise Refused("--accept-loss 只能用于本地改动没有保住的文件（状态是“有丢失”或“本地删除的行又回来了”）: "
                      + "、".join(kept))
    if (accept_loss or replacements) and not reason:
        raise Refused("--replace 和 --accept-loss 需要 --reason 写明依据")
    replaced = {path: Path(file) for path, file in replacements.items()}
    for path, file in replaced.items():
        if path not in manifest["files"]:
            raise Refused(f"--replace 只能用于候选里已有的文件: {path}")
        if not file.is_file():
            raise Refused(f"--replace 的来源不是文件: {file}")
    unresolved = [item for item in manifest["conflicts"] if not item["resolved"]]
    if not unresolved and not replaced and not accept_loss:
        return
    by_id = {item["id"]: item for item in manifest["conflicts"]}
    choice, follow = _choices(unresolved, by_id, sides, take_suggested, replaced)
    tree = read_tree(root / "files")
    touched = set(replaced) | {by_id[name]["file"] for name in choice}
    original = {path: tree[path].data if path in tree else None for path in touched}
    resolutions = []
    for conflict in sorted(unresolved, key=lambda item: (item["file"], -item.get("offset", 0))):
        path = conflict["file"]
        if path in replaced:
            resolutions.append((conflict, "manual", reason))
        elif conflict["id"] in choice:
            side = choice[conflict["id"]]
            if _apply(conflict, side, tree, root):
                manifest["files"].pop(path, None)
            resolutions.append((conflict, side, _why(conflict, side, sides, follow, reason)))
    for path, file in replaced.items():
        data = file.read_bytes()
        if manifest["labels"]["ours"].encode() in data:
            manifest["warnings"] = manifest["warnings"] + [f"{path} 的替换文件里还有冲突标记"]
        tree[path] = File(tree[path].mode if path in tree else PLAIN, data)
    resolutions.sort(key=lambda item: (item[0]["file"], item[0].get("offset", 0)))
    for path, data in original.items():
        if data is not None:
            target = root / candidate.CONFLICTED / path
            target.parent.mkdir(parents=True, exist_ok=True)
            target.write_bytes(data)
    shutil.rmtree(root / "files")
    write_tree(root / "files", tree)
    for conflict, side, why in resolutions:
        conflict["resolved"] = {"side": side, "reason": why, "at": now_iso()}
        if conflict["file"] in manifest["files"]:
            manifest["files"][conflict["file"]]["status"] = candidate.RESOLVED
        manifest["resolutions"].append({"id": conflict["id"], "file": conflict["file"], "kind": conflict["kind"],
                                        "side": side, "reason": why, "at": conflict["resolved"]["at"]})
    for path in sorted(replaced):
        manifest["resolutions"].append({"id": None, "file": path, "kind": "manual-edit", "side": "manual",
                                        "reason": reason, "at": now_iso()})
        if path in manifest["files"]:
            manifest["files"][path]["status"] = "manual"
    for path in accept_loss:
        manifest["resolutions"].append({"id": None, "file": path, "kind": "lost-adjustment", "side": None,
                                        "accepted": adjusted[path]["status"], "reason": reason, "at": now_iso()})
    ctx.log.event("resolve", skill=manifest["skill"], candidate=manifest["candidate_id"],
                  resolutions=[{"id": item["id"], "file": item["file"], "side": side} for item, side, _ in resolutions],
                  accepted=list(accept_loss))
    candidate.refresh(ctx, root, manifest)


def _choices(unresolved: list, by_id: dict, sides: dict, take_suggested: bool, replaced: dict) -> tuple:
    """The side each open conflict takes, and the conflict it follows there.

    Two conflicts that hold the two positions of one stretch of text must take
    the same side, or the text is lost or duplicated. Choosing one chooses both.
    """
    choice = {}
    unknown = sorted(set(sides) - {item["id"] for item in unresolved})
    if unknown:
        raise Refused("--side 指向的冲突不存在或已经处理过: " + "、".join(unknown))
    for conflict in unresolved:
        side = sides.get(conflict["id"])
        if side is None and take_suggested and conflict.get("suggestion"):
            side = conflict["suggestion"]["side"]
        if side is not None:
            if side not in SIDES:
                raise Refused(f"--side 的取值只能是 ours 或 theirs: {conflict['id']}={side}")
            choice[conflict["id"]] = side
    follow = {}
    for name, side in list(choice.items()):
        for partner in _partners(by_id[name]):
            mate = by_id[partner]
            taken = choice.get(partner) or (mate["resolved"] or {}).get("side")
            if taken is not None and taken != side:
                raise Refused(f"冲突 {name} 和 {partner}（{mate['file']}）是同一段文本的两个位置，必须选同一侧；"
                              f"{partner} 已经定为 {taken}，{name} 不能选 {side}")
            if taken is None and mate["file"] not in replaced:
                choice[partner] = side
                follow[partner] = name
    return choice, follow


def _partners(conflict: dict) -> list:
    suggestion = conflict.get("suggestion") or {}
    return [suggestion["with"]] if "with" in suggestion else [conflict["linked"]] if "linked" in conflict else []


def _why(conflict: dict, side: str, sides: dict, follow: dict, reason: str) -> str:
    if conflict["id"] in follow:
        return f"与 {follow[conflict['id']]} 是同一段文本的两个位置，随之选择" + ("本地" if side == "ours" else "上游")
    if conflict["id"] not in sides and conflict.get("suggestion"):
        return "采用工具建议：" + report.because(conflict["suggestion"])
    return reason or "人工选择" + ("本地" if side == "ours" else "上游")


def _apply(conflict: dict, side: str, tree: dict, root: Path) -> bool:
    """Put one side's text in place of the conflict. Returns True when the file was removed."""
    path, kind = conflict["file"], conflict["kind"]
    if kind in CONTENT_KINDS:
        data = tree[path].data
        section = conflict["sections"][side]
        tree[path] = File(tree[path].mode, data[:conflict["offset"]] + data[section["offset"]:section["offset"] + section["length"]]
                          + data[conflict["offset"] + conflict["length"]:])
    elif kind in ("binary", "deleted-local"):
        if side == "theirs":
            tree[path] = File(int(conflict["modes"][side], 8), (root / "sources" / "theirs" / path).read_bytes())
    elif kind == "deleted-upstream":
        if side == "theirs":
            del tree[path]
            return True
    elif kind == "mode":
        tree[path] = File(int(conflict["modes"][side], 8), tree[path].data)
    else:
        raise ToolError(f"未知的冲突类型 {kind}")
    return False
