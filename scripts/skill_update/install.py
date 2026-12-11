"""Install a reviewed candidate into one target directory, and roll an install back.

Writers serialize on one lock per target directory. The journal in each
backup directory records how far an install got, so the next command on the
same target can finish or abandon what a crash left behind.

Order of an install: verified backup, journal "backed-up", swap, verify,
bookkeeping, journal "installed". A rollback puts back only what the install
changed and ends "rolled-back". A target that is a repository copy takes the
registry lock before anything changes and holds it to the end, and its
bookkeeping moves the registry before it closes the record, so a refusal never
leaves the directory and the record disagreeing.
"""

import base64
import copy
import ctypes
import errno
import json
import os
import shutil
import stat
import subprocess
import sys
from contextlib import nullcontext
from datetime import datetime, timezone
from pathlib import Path

from . import candidate, registry
from .entries import other_checkout
from .errors import Refused, ToolError
from .lock import exclusive_lock
from .log import now_iso
from .tree import fingerprints, owner_files, read_dir, read_tree, tracked_paths, walked_paths

BACKED_UP, INSTALLED, ROLLED_BACK, ABANDONED = "backed-up", "installed", "rolled-back", "abandoned"
STAGED_PREFIX = ".skill-update-"
AT_FDCWD = -100
RENAME_SWAP = 0x00000002
RENAME_EXCHANGE = 2


def install(ctx, reference: str, target: Path, authorized_by: str, confirm: str, accept_license: bool) -> dict:
    """Install a settled candidate into `target`, which must be one of the copies the candidate recorded.

    The install never writes the candidate, so it takes no lock on it. It
    copies the candidate and checks the copy against the manifest: a candidate
    that someone settled further in the meantime is refused, not installed.
    """
    root, manifest = candidate.open_candidate(ctx, reference)
    real = _target_path(target)
    with exclusive_lock(ctx.target_lock(real), target=str(real), purpose="install"):
        candidate.check_integrity(root, manifest, "安装")
        _check_installable(manifest, confirm, accept_license)
        _require_this_checkout(ctx, real, "安装")
        with _registry_lock(ctx, real):
            _recover(ctx, real)
            _require_directory("安装", target, real)
            _check_target_safe(ctx, real, root)
            snapshot = _snapshot_for(manifest, real)
            current = fingerprints(_read_like(snapshot, real))
            if current != snapshot["files"]:
                raise Refused("安装已拒绝：目标目录在候选生成之后被改动过\n" + _describe(current, snapshot["files"])
                              + "\n请重新生成候选后再安装。")
            record = _new_record(ctx, manifest, root, real, target, authorized_by, snapshot)
            shadowed = sorted(set(record["keep"]) & set(record["after"]))
            if shadowed:
                raise Refused("安装已拒绝：目标目录里有不属于技能的文件，和候选要写入的文件同名: " + ", ".join(shadowed)
                              + "\n请先提交、移走或删除它们。")
            backup = ctx.backups / record["install_id"]
            copy_verified(real, backup / "before", record["before"])
            save_record(backup, record)
            staged = _stage(real, root, record)
            save_record(backup, record)
            copied = {path: file for path, file in read_tree(staged).items() if path in record["after"]}
            moved = fingerprints(read_tree(real))
            if fingerprints(copied) != record["after"]:
                _abandon(record, backup, staged)
                raise Refused(f"安装已拒绝：候选在复制期间被别的命令改动了，没有替换。备份在 {backup}\n"
                              "请重新审阅候选后再安装。")
            if moved != record["before"]:
                _abandon(record, backup, staged)
                raise Refused(f"安装已拒绝：目标目录在备份期间被别的进程改动，没有替换。备份在 {backup}")
            exchange(record, backup, staged, real)
            written = {path: file for path, file in read_tree(real).items() if path not in record["preserved"]}
            if fingerprints(written) != record["after"]:
                exchange(record, backup, staged, real)
                _abandon(record, backup, staged)
                raise ToolError(f"安装后校验失败，已换回原目录；备份在 {backup}")
            shutil.rmtree(str(staged), ignore_errors=True)
            finalize(ctx, record, backup)
            record["state"] = INSTALLED
            save_record(backup, record)
    return summary(record, backup)


def _abandon(record: dict, backup: Path, staged: Path) -> None:
    """Close an install that stopped before the target was swapped."""
    shutil.rmtree(str(staged), ignore_errors=True)
    record["state"] = ABANDONED
    save_record(backup, record)


def rollback(ctx, target: Path, install_id: str, authorized_by: str) -> dict:
    real = _target_path(target)
    with exclusive_lock(ctx.target_lock(real), target=str(real), purpose="rollback"):
        _require_this_checkout(ctx, real, "回滚")
        with _registry_lock(ctx, real):
            _recover(ctx, real)
            _require_directory("回滚", target, real)
            backup, record = _find_install(ctx, real, install_id)
            if record["state"] == ROLLED_BACK:
                return summary(record, backup)  # a repeated rollback, or one a crash had all but finished
            if fingerprints(read_tree(backup / "before")) != record["before"]:
                raise Refused(f"回滚已拒绝：备份 {backup / 'before'} 与安装时的记录不一致")
            current = read_tree(real)
            _check_untouched(current, record, backup)
            copy_verified(real, backup / "rolled_back", fingerprints(current))
            staged = _undone(real, backup / "before", record)
            if fingerprints(read_tree(real)) != fingerprints(current):
                shutil.rmtree(str(staged), ignore_errors=True)
                raise Refused(f"回滚已拒绝：目标目录在准备回滚期间被别的进程改动，没有替换。\n"
                              f"回滚前的目录内容另存在 {backup / 'rolled_back'}")
            exchange(record, backup, staged, real)
            if not _is_undone(read_tree(real), record, current):
                exchange(record, backup, staged, real)
                raise ToolError(f"回滚后校验失败，已换回安装后的目录；备份在 {backup}")
            shutil.rmtree(str(staged), ignore_errors=True)
            _close_rollback(ctx, record, backup, real, authorized_by)
    return summary(record, backup)


def summary(record: dict, backup: Path) -> dict:
    rolled_back = record["state"] == ROLLED_BACK
    return {
        "install_id": record["install_id"],
        "skill": record["skill"],
        "candidate_id": record["candidate_id"],
        "state": record["state"],
        "target": record["target"],
        "target_given": record["target_given"],
        "upstream": record["upstream"],
        "backup": str(backup),
        "files_written": len(record["after"]),
        "files_preserved": len(record["preserved"]),
        "registry": record["registry"]["result"] or "unchanged",
        "rolled_back_copy": (backup / "rolled_back").is_dir() if rolled_back else None,
        "note": record.get("note"),
        "authorized_by": record.get("rolled_back_by") if rolled_back else record["authorized_by"],
    }


def exchange(record: dict, backup: Path, staged: Path, target: Path) -> None:
    """Swap two directories in one step where the system allows it, otherwise with three renames.

    The three renames leave the target missing for a moment. The journal names
    the parked directory before the first rename, so the next command on this
    target completes or undoes the move after a crash in between.
    """
    if _atomic_exchange(staged, target):
        _swapped(record, backup, "atomic")
        return
    parked = staged.with_name(staged.name + ".old")
    record["swap"] = {"staged": str(staged), "parked": str(parked)}
    save_record(backup, record)
    os.rename(str(target), str(parked))
    try:
        os.rename(str(staged), str(target))
    except OSError:
        os.rename(str(parked), str(target))
        raise
    os.rename(str(parked), str(staged))
    record.pop("swap")
    _swapped(record, backup, "three-renames")


def _swapped(record: dict, backup: Path, method: str) -> None:
    """Note how the directory was swapped. A three-rename swap stays noted even when a later one was atomic."""
    if record.get("swap_method") != "three-renames":
        record["swap_method"] = method
    save_record(backup, record)


def _atomic_exchange(left: Path, right: Path) -> bool:
    """renamex_np(RENAME_SWAP) on macOS, renameat2(RENAME_EXCHANGE) on Linux. False when unsupported."""
    if sys.platform == "darwin":
        name, flags = "renamex_np", RENAME_SWAP
        argtypes = [ctypes.c_char_p, ctypes.c_char_p, ctypes.c_uint]
        arguments = (os.fsencode(str(left)), os.fsencode(str(right)), flags)
    elif sys.platform.startswith("linux"):
        name, flags = "renameat2", RENAME_EXCHANGE
        argtypes = [ctypes.c_int, ctypes.c_char_p, ctypes.c_int, ctypes.c_char_p, ctypes.c_uint]
        arguments = (AT_FDCWD, os.fsencode(str(left)), AT_FDCWD, os.fsencode(str(right)), flags)
    else:
        return False
    libc = ctypes.CDLL(None, use_errno=True)
    try:
        call = getattr(libc, name)
    except AttributeError:
        return False
    call.argtypes, call.restype = argtypes, ctypes.c_int
    if call(*arguments) == 0:
        return True
    code = ctypes.get_errno()
    if code in (errno.ENOSYS, errno.EINVAL, errno.ENOTSUP, errno.EOPNOTSUPP):
        return False
    raise OSError(code, os.strerror(code), str(right))


def _check_installable(manifest: dict, confirm: str, accept_license: bool) -> None:
    if confirm != manifest["candidate_id"]:
        raise Refused(f"安装已拒绝：--confirm 要写候选 ID {manifest['candidate_id']}，收到的是 {confirm}")
    left = candidate.pending(manifest)
    if left["conflicts"]:
        raise Refused(f"安装已拒绝：候选 {manifest['candidate_id']} 还有 {len(left['conflicts'])} 处冲突未处理: "
                      + "、".join(left["conflicts"]))
    license_state = manifest["license"]
    if left["license"] == "missing":
        raise Refused(f"安装已拒绝：候选里没有许可证文件 {license_state['path']}")
    if left["license"] == "changed-upstream" and not accept_license:
        raise Refused(f"安装已拒绝：上游改动了许可证 {license_state['path']} 的内容；确认可以接受后加 --accept-license-change")
    if left["lost"]:
        raise Refused("安装已拒绝：候选没有保住这些文件里的本地改动，而且没有确认记录: " + "、".join(left["lost"])
                      + "\n核对后用 resolve <候选> --accept-loss <文件> --reason \"...\" 登记，或重新生成候选。")
    if left["verify_required"] and not left["verified"]:
        verified = manifest["verify"]
        why = ("还没有校验过" if verified.get("at") is None else
               f"上次校验（{verified['at']}）没有通过" if not verified["ok"] else "上次校验之后又改动过")
        raise Refused(f"安装已拒绝：登记要求这个技能安装前先校验，候选{why}\n"
                      f"先运行: skill-update verify {manifest['skill']} --dir <候选目录>/files")


def _target_path(target: Path) -> Path:
    return Path(os.path.realpath(str(target)))


def _require_directory(action: str, given: Path, real: Path) -> None:
    if not real.is_dir():
        shown = f"{given}（指向 {real}）" if str(real) != str(given) else str(given)
        raise Refused(f"{action}已拒绝：{shown} 不是现存目录\n本工具只更新已有副本；首次安装请用仓库的安装脚本或手工复制。")


def _require_this_checkout(ctx, real: Path, action: str) -> None:
    """Refuse a target that lies in another checkout of this repository.

    From a worktree, a machine entry that links to the main checkout's copy of
    a skill looks like any other entry. Its files belong to that checkout, and
    so does the registry whose baseline has to move with them.
    """
    elsewhere = other_checkout(ctx.repo, real)
    if elsewhere:
        raise Refused(f"{action}已拒绝：{real} 在同一个仓库的另一个检出里（{elsewhere}）\n"
                      "在那里改动文件，那边的登记基线不会跟着变。请从那个检出运行本工具，目标写它的仓库副本。")


def _registry_lock(ctx, real: Path):
    """The registry lock while this target is a repository copy, whose install moves the tracked baseline."""
    if not _touches_registry(ctx, real):
        return nullcontext()
    return exclusive_lock(ctx.registry_lock(), what="登记文件", registry=str(ctx.registry_path), purpose="change-baseline")


def _touches_registry(ctx, real: Path) -> bool:
    return any(ctx.skill_dir(entry).resolve() == real for entry in ctx.registry["skills"])


def _check_target_safe(ctx, real: Path, root: Path) -> None:
    for name, forbidden in (("状态目录", ctx.home), ("候选目录", root)):
        if real == forbidden or forbidden in real.parents or real in forbidden.parents:
            raise Refused(f"安装已拒绝：目标目录 {real} 与{name} {forbidden} 重叠")
    if real == ctx.repo or real in ctx.repo.parents:
        raise Refused(f"安装已拒绝：目标目录 {real} 是仓库根目录或它的上级；本工具只替换一个技能目录")
    if not (real / "SKILL.md").is_file():
        raise Refused(f"安装已拒绝：{real} 里没有 SKILL.md，不像是技能目录")
    if (real / ".git").exists():
        raise Refused(f"安装已拒绝：{real} 自己是一个 git 仓库，不替换仓库根目录")


def _snapshot_for(manifest: dict, real: Path) -> dict:
    for copy in [manifest["source"]] + manifest["entries"]:
        if copy["realpath"] == str(real):
            return copy
    raise Refused(f"安装已拒绝：{real} 不在候选 {manifest['candidate_id']} 生成时记录的副本里。\n"
                  "候选只为生成它时存在的仓库副本和本机入口保存了快照；请重新生成候选。")


def _read_like(snapshot: dict, real: Path) -> dict:
    """Read the target with the same file set the snapshot used."""
    if snapshot["read"]["kind"] != "tracked":
        return read_tree(real)
    return read_dir(real, _tracked(real, snapshot["read"]["relpath"]))


def _tracked(real: Path, relpath: str) -> list:
    top = subprocess.run(["git", "-C", str(real), "rev-parse", "--show-toplevel"], capture_output=True, text=True)
    if top.returncode:
        raise Refused(f"{real} 不在 git 仓库里，无法按 git 跟踪文件核对")
    return tracked_paths(Path(top.stdout.strip()), relpath) or []


def _new_record(ctx, manifest: dict, root: Path, real: Path, target: Path, authorized_by: str, snapshot: dict) -> dict:
    after = {path: {key: item[key] for key in ("mode", "sha256", "size")}
             for path, item in manifest["files"].items() if "sha256" in item}
    return {
        "install_id": _install_id(),
        "skill": manifest["skill"],
        "candidate_id": manifest["candidate_id"],
        "candidate_root": str(root),
        "target": str(real),
        "target_given": str(target),
        "authorized_by": authorized_by,
        "created": now_iso(),
        "state": BACKED_UP,
        "upstream": {key: manifest["target"].get(key) for key in ("ref", "commit")},
        "read": snapshot["read"]["kind"],
        "relpath": snapshot["read"].get("relpath"),
        "before": fingerprints(read_tree(real)),
        "after": after,
        "keep": _kept_files(ctx, real, snapshot, manifest),
        "preserved": {},
        "registry": _registry_plan(ctx, manifest, root, real),
    }


def _kept_files(ctx, real: Path, snapshot: dict, manifest: dict) -> list:
    """Files in the target that are not the skill's own.

    Inside a repository these are the files git does not track. Elsewhere they
    are the files no copy of the skill has: neither in the repo copy when the
    candidate was made, nor written by an install this tool made. Finder's
    .DS_Store files are the owner's everywhere.
    """
    if snapshot["read"]["kind"] == "tracked":
        return sorted((set(walked_paths(real)) - set(_tracked(real, snapshot["read"]["relpath"]))) | set(owner_files(real)))
    return sorted((set(read_tree(real)) - set(manifest["source"]["files"]) - _written_before(ctx, str(real)))
                  | set(owner_files(real)))


def _written_before(ctx, target: str) -> set:
    """The files that installs still in place have written into this target."""
    return {path for _, record in _records(ctx) if record["target"] == target and record["state"] == INSTALLED
            for path in record["after"]}


def _registry_plan(ctx, manifest: dict, root: Path, real: Path) -> dict:
    """What the tracked baseline becomes if this target is the repo copy the registry describes.

    HTTP upstreams have no history, so the new upstream text is kept in the
    plan as well: it becomes the tracked baseline snapshot, and the previous
    snapshot is what a rollback writes back.
    """
    entry = ctx.load_skill(manifest["skill"])
    is_repo_copy = real == ctx.skill_dir(entry).resolve()
    plan = {"is_repo_copy": is_repo_copy, "written": None, "previous": None, "snapshot": None,
            "previous_snapshot": None, "result": None if is_repo_copy else "not-repo-copy"}
    if not is_repo_copy:
        return plan
    target, files = manifest["target"], manifest["target"]["files"]
    baseline = {"ref": target["ref"]}
    if manifest["upstream"]["type"] == "git":
        baseline["commit"] = target["commit"]
    else:
        baseline = {"ref": target.get("version") or target["ref"], "snapshot": registry.snapshot_dir(entry["name"], files)}
        plan["snapshot"] = _encoded(root / "sources" / "theirs", files)
        plan["previous_snapshot"] = {path: base64.b64encode(ctx.baseline_text(entry, path)).decode("ascii")
                                     for path in entry["baseline"]["files"]}
    baseline["files"] = {path: {key: item[key] for key in ("mode", "sha256", "git_blob") if key in item}
                         for path, item in files.items()}
    plan["written"] = baseline
    plan["previous"] = copy.deepcopy(entry["baseline"])
    return plan


def _encoded(directory: Path, files: dict) -> dict:
    return {path: base64.b64encode((directory / path).read_bytes()).decode("ascii") for path in files}


def _stage(real: Path, root: Path, record: dict) -> Path:
    """Build the new directory next to the target, keeping what in the target is not the skill's own."""
    staged = stage_from(real, root / "files")
    for path in owner_files(staged):  # Finder may have looked into the candidate
        (staged / path).unlink()
    for path in record["keep"]:
        (staged / path).parent.mkdir(parents=True, exist_ok=True)
        shutil.copy2(str(real / path), str(staged / path))
    _keep_empty_dirs(real, staged)
    _keep_modes(real, staged, record["after"])
    record["preserved"] = {path: item for path, item in fingerprints(read_tree(staged)).items()
                           if path not in record["after"]}
    return staged


def _keep_empty_dirs(real: Path, staged: Path) -> None:
    """Keep the directories of the target under which no file lies, such as one the owner left empty.

    No file stands for them, so neither the candidate nor the kept files
    bring them along. A directory whose files the candidate removes is not
    one of them: it goes with its files.
    """
    for base, dirnames, _ in os.walk(str(real), topdown=False):
        for name in dirnames:
            source = Path(base) / name
            target = staged / source.relative_to(real)
            if not source.is_symlink() and not target.exists() and not _holds_a_file(source):
                shutil.copytree(str(source), str(target), symlinks=True)


def _holds_a_file(directory: Path) -> bool:
    return any(item.is_symlink() or not item.is_dir() for item in directory.rglob("*"))


def _keep_modes(real: Path, staged: Path, written: dict) -> None:
    """A replaced file keeps the permission bits of the file it replaces, a replaced directory those of its own.

    Whether a file is executable follows the candidate; a file or directory
    that is new gets what the candidate was written with.
    """
    for base, dirnames, _ in os.walk(str(real)):
        for name in dirnames:
            source, target = Path(base) / name, staged / (Path(base) / name).relative_to(real)
            if not source.is_symlink() and target.is_dir() and not target.is_symlink():
                target.chmod(_permission_bits(source))
    for path, item in written.items():
        old, new = real / path, staged / path
        if old.is_file() and not old.is_symlink() and new.is_file() and not new.is_symlink() \
                and bool(_permission_bits(old) & 0o111) == (item["mode"] == "100755"):
            new.chmod(_permission_bits(old))


def _permission_bits(path: Path) -> int:
    return stat.S_IMODE(path.stat().st_mode)


def _removed(record: dict) -> set:
    """Files the install took out of the target: not written by it, and not kept aside either."""
    return set(record["before"]) - set(record["after"]) - set(record["preserved"])


def _same(current: dict, path: str, expected: dict) -> bool:
    return path in current and fingerprints({path: current[path]})[path] == expected[path]


def _check_untouched(current: dict, record: dict, backup: Path) -> None:
    """Refuse unless the target still shows exactly what the install left."""
    installed = {path: file for path, file in current.items() if path in record["after"]}
    changed = _describe(fingerprints(installed), record["after"])
    if changed:
        raise Refused("回滚已拒绝：目标目录在安装之后又被改动，不再是安装时的内容\n" + changed
                      + f"\n备份保留在 {backup / 'before'}，可人工比对后恢复。")
    recreated = [path for path in sorted(_removed(record)) if path in current and not _same(current, path, record["before"])]
    if recreated:
        raise Refused("回滚已拒绝：这些文件在安装时被移走，安装之后又出现了别的内容，回滚会覆盖它们\n  "
                      + "\n  ".join(recreated) + f"\n备份保留在 {backup / 'before'}，可人工比对后恢复。")


def _undone(real: Path, source: Path, record: dict) -> Path:
    """A copy of the target with the install undone.

    Every file the install replaced or removed comes back from the backup,
    every file it added goes, and nothing else changes. A directory the
    install made for an added file goes with it; one it took away with its
    files comes back as it was.
    """
    staged = stage_from(real, real)
    for base, dirnames, _ in os.walk(str(source)):
        for name in dirnames:
            was = Path(base) / name
            back = staged / was.relative_to(source)
            if not was.is_symlink() and not back.exists():
                back.mkdir(parents=True)
                shutil.copystat(str(was), str(back))
    for path in sorted((set(record["before"]) & set(record["after"])) | _removed(record)):
        (staged / path).parent.mkdir(parents=True, exist_ok=True)
        shutil.copy2(str(source / path), str(staged / path))
    for path in sorted(set(record["after"]) - set(record["before"])):
        (staged / path).unlink()
        _prune(staged / path, staged, source)
    return staged


def _prune(path: Path, staged: Path, before: Path) -> None:
    """Remove the empty directories a removed file leaves behind, down to one that was there before the install."""
    directory = path.parent
    while directory != staged and not next(directory.iterdir(), None) \
            and not (before / directory.relative_to(staged)).is_dir():
        directory.rmdir()
        directory = directory.parent


def _is_undone(now: dict, record: dict, current: dict) -> bool:
    before, added_by_install = record["before"], set(record["after"]) - set(record["before"])
    old = {path: file for path, file in now.items() if path in before}
    if [path for path in added_by_install if path in now]:
        return False
    # Everything the install neither wrote nor had removed must be as it was.
    rest = {path: file for path, file in now.items() if path not in before and path not in added_by_install}
    was = {path: file for path, file in current.items() if path not in before and path not in added_by_install}
    return fingerprints(old) == before and fingerprints(rest) == fingerprints(was)


def stage_from(real: Path, source: Path) -> Path:
    """Copy a directory to a hidden sibling of the target, ready to be swapped in."""
    staged = real.parent / f"{STAGED_PREFIX}{real.name}.{os.urandom(4).hex()}.new"
    shutil.rmtree(str(staged), ignore_errors=True)
    shutil.copytree(str(source), str(staged), symlinks=True)
    os.chmod(str(staged), os.stat(str(real)).st_mode & 0o7777)
    return staged


def leftovers(targets: list) -> list:
    """Staging directories a killed install or rollback left next to these targets. Removed by the next install
    or rollback on the same target, which is the only time it is known that no process is using them."""
    found = []
    for real in targets:
        found += sorted(str(path) for path in Path(real).parent.glob(f"{STAGED_PREFIX}{Path(real).name}.*.new*")
                        if path.is_dir())
    return found


def copy_verified(source: Path, destination: Path, expected: dict) -> None:
    destination.parent.mkdir(parents=True, exist_ok=True)
    shutil.rmtree(str(destination), ignore_errors=True)
    shutil.copytree(str(source), str(destination), symlinks=True)
    if fingerprints(read_tree(destination)) != expected:
        raise ToolError(f"复制后校验失败: {destination} 与 {source} 不一致")


def save_record(backup: Path, record: dict) -> None:
    temporary = backup / "install.json.tmp"
    temporary.write_text(json.dumps(record, indent=2, ensure_ascii=False) + "\n", encoding="utf-8")
    os.replace(str(temporary), str(backup / "install.json"))


def _records(ctx) -> list:
    found = []
    for path in sorted(ctx.backups.glob("*/install.json")):
        try:
            found.append((path.parent, json.loads(path.read_text(encoding="utf-8"))))
        except ValueError:
            continue
    return found


def _recover(ctx, real: Path) -> None:
    """Finish or abandon installs and rollbacks on this target that a crash left open.

    Then remove leftover staging directories, which are safe to delete once
    this process holds the target's lock.
    """
    for backup, record in _records(ctx):
        if record["target"] != str(real):
            continue
        if record.get("swap"):
            _finish_swap(record, backup, real, ctx.log)
        if record["state"] not in (BACKED_UP, INSTALLED, ROLLED_BACK) or not real.is_dir():
            continue
        if record["state"] == ROLLED_BACK:
            if record["registry"]["result"] == "updated" and record["registry"]["is_repo_copy"]:
                _close_rollback(ctx, record, backup, real, None, "登记基线没有随回滚恢复，现已补上")
                ctx.log.warn(f"上次回滚 {record['install_id']} 没有恢复登记基线，现已补上")
            continue
        current = fingerprints(read_tree(real))
        if record["state"] == INSTALLED:
            if current == record["before"] and record["before"] != record["after"]:
                by_tool = (backup / "rolled_back").is_dir()
                note = ("目录已是安装前的内容，回滚的记账在此补完" if by_tool else
                        "目录在补记之前已经被恢复成安装前的内容，不是本工具回滚的")
                _close_rollback(ctx, record, backup, real, None, note)
                ctx.log.warn(f"上次回滚 {record['install_id']} 在记账前中断，现已补完" if by_tool else
                             f"目标目录已是安装 {record['install_id']} 之前的内容，安装记录却还开着；已按回滚补记")
            continue
        if current == record["before"]:
            record["state"] = ABANDONED
            save_record(backup, record)
            ctx.log.warn(f"上次安装 {record['install_id']} 在替换目录前中断，目标未改动；备份保留在 {backup}")
            continue
        installed = {path: item for path, item in current.items() if path in record["after"]}
        if installed != record["after"]:
            raise Refused(f"目标目录与中断的安装 {record['install_id']} 对不上（既不是安装前也不是安装后的内容），"
                          f"请人工核对 {backup}")
        finalize(ctx, record, backup)
        record["state"] = INSTALLED
        save_record(backup, record)
        ctx.log.warn(f"上次安装 {record['install_id']} 在记账前中断，现已补完")
    for path in real.parent.glob(f"{STAGED_PREFIX}{real.name}.*.new*"):
        shutil.rmtree(str(path), ignore_errors=True)


def _finish_swap(record: dict, backup: Path, real: Path, log) -> None:
    """Complete or undo a three-rename swap that a crash interrupted."""
    parked, staged = Path(record["swap"]["parked"]), Path(record["swap"]["staged"])
    if not real.exists() and parked.is_dir():
        os.rename(str(parked), str(real))
    elif parked.is_dir():
        os.rename(str(parked), str(staged))
    record.pop("swap")
    save_record(backup, record)
    log.warn(f"上次替换 {real.name} 时中断，现已接续，请核对这次安装或回滚的结果")


def finalize(ctx, record: dict, backup: Path) -> None:
    """Bookkeeping once the target holds the new content. Safe to repeat."""
    _change_baseline(ctx, record, "install")
    ctx.log.event("install", skill=record["skill"], install_id=record["install_id"], target=record["target"],
                  candidate=record["candidate_id"], upstream=record["upstream"], backup=str(backup),
                  by=record["authorized_by"])


def _close_rollback(ctx, record: dict, backup: Path, real: Path, authorized_by, note: str = None) -> None:
    """Bookkeeping of a rollback whose directory is back.

    The registry goes first. A refusal there leaves the record open, so the
    next command on this target tries again instead of taking the rollback for done.
    """
    _restore_registry(ctx, record)
    ctx.log.event("rollback", skill=record["skill"], install_id=record["install_id"], target=str(real),
                  by=authorized_by, note=note)
    record.update(state=ROLLED_BACK, rolled_back_at=now_iso(), rolled_back_by=authorized_by)
    if note:
        record["note"] = note
    save_record(backup, record)


def _restore_registry(ctx, record: dict) -> None:
    _change_baseline(ctx, record, "rollback")


BASELINE_FIELDS = {"install": ("previous", "written", "snapshot"),
                   "rollback": ("written", "previous", "previous_snapshot")}
BASELINE_RESULT = {"install": "updated", "rollback": "restored"}


def _change_baseline(ctx, record: dict, action: str) -> None:
    """Move one skill's tracked baseline between the previous and the written one.

    HTTP upstreams have no history, so the baseline names snapshot files. Each
    snapshot lives in a directory named by its content: it is written before
    the registry is saved and removed once the saved registry no longer names
    it, so no interruption leaves a snapshot that disagrees with the registry.
    A baseline that changed since the candidate was generated is left alone and
    reported.
    """
    plan = record["registry"]
    if not plan["is_repo_copy"]:
        return
    was, becomes, snapshot = (plan[field] for field in BASELINE_FIELDS[action])
    with exclusive_lock(ctx.registry_lock(), what="登记文件", registry=str(ctx.registry_path), purpose="change-baseline"):
        data = registry.load(ctx.registry_path, require_baseline=False)
        entry = registry.skill(data, record["skill"])
        plan["result"] = BASELINE_RESULT[action]
        if entry["baseline"] == becomes:
            plan["result"] = "unchanged"
            registry.prune_snapshots(ctx.registry_dir, ctx.registry_path)  # a crash can come between saving and pruning
            return
        if entry["baseline"] != was:
            plan["result"] = "skipped"
            ctx.log.warn(f"登记里 {record['skill']} 的基线在候选生成之后被改动过，{action} 没有覆盖它；"
                         f"请人工核对 {ctx.registry_path}")
            return
        if snapshot:
            registry.write_snapshot(ctx.registry_dir, becomes["snapshot"],
                                    {path: base64.b64decode(encoded) for path, encoded in snapshot.items()})
        entry["baseline"] = copy.deepcopy(becomes)
        registry.validate(data, ctx.registry_dir)
        registry.save(ctx.registry_path, data)
        registry.prune_snapshots(ctx.registry_dir, ctx.registry_path)
        ctx.log.info(f"登记里 {record['skill']} 的基线已改为 {becomes['ref']}")


def _install_id() -> str:
    """The time down to the microsecond, then a random tail. Ids sort in the order the installs happened,
    also for two installs of one target inside the same second (a crash and the retry)."""
    stamp = datetime.now(timezone.utc).strftime("%Y%m%d-%H%M%S-%f")
    return f"{stamp}-{os.urandom(3).hex()}"


def _find_install(ctx, real: Path, install_id: str):
    """The record a rollback undoes: the one named, or else the newest install still in place.

    An attempt that stopped before the swap (abandoned) put nothing into the
    directory, so it is passed over.
    """
    matches = [(backup, record) for backup, record in _records(ctx)
               if record["target"] == str(real) and (not install_id or record["install_id"] == install_id)]
    if not matches:
        raise Refused(f"回滚已拒绝：{real} 没有 {install_id} 这条安装记录" if install_id else f"回滚已拒绝：{real} 没有安装记录")
    in_place = [item for item in matches if item[1]["state"] == INSTALLED]
    if install_id or in_place:
        return _newest(in_place or matches)
    done = [item for item in matches if item[1]["state"] == ROLLED_BACK]
    if done:
        return _newest(done)  # a rollback that is already done is a successful no-op
    states = "、".join(f"{record['install_id']}（{record['state']}）"
                      for _, record in sorted(matches, key=lambda item: item[1]["install_id"]))
    raise Refused(f"回滚已拒绝：{real} 的安装记录都已结束，没有停在目录里的安装可回滚: {states}")


def _newest(items: list):
    return max(items, key=lambda item: item[1]["install_id"])  # an id starts with its time, to the microsecond


def _describe(current: dict, expected: dict) -> str:
    lines = [f"  改动: {path}" for path in sorted(set(current) & set(expected)) if current[path] != expected[path]]
    lines += [f"  多出: {path}" for path in sorted(set(current) - set(expected))]
    lines += [f"  缺少: {path}" for path in sorted(set(expected) - set(current))]
    return "\n".join(lines)
