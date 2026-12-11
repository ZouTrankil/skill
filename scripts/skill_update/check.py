"""Read-only comparison of the repo copies, their baselines, the upstreams and the local entries."""

from pathlib import Path

from . import __version__, install
from .entries import default_entry_roots, discover, configured_entries, other_checkout
from .errors import ToolError
from .log import now_iso
from .registry import declared_files
from .source import open_source
from .tree import Ref, diff_refs, read_tree, sha256
from .upstream import UpstreamUnavailable

MODIFIED, ADDED, REMOVED = "modified", "added", "removed"


def run(ctx, names) -> dict:
    result = {
        "tool": "skill-update",
        "version": __version__,
        "generated_at": now_iso(),
        "offline": ctx.offline,
        "repo": str(ctx.repo),
        "state_home": str(ctx.home),
        "skills": [],
        "errors": [],
    }
    for entry in ctx.selected(names):
        try:
            result["skills"].append(_skill(ctx, entry))
        except ToolError as error:
            result["errors"].append({"skill": entry["name"], "error": str(error)})
            result["skills"].append({"name": entry["name"], "origin": entry["origin"], "repo_path": entry["repo_path"],
                                     "status": "error", "error": str(error)})
    result["summary"] = _summary(result)
    ctx.log.event("check", offline=ctx.offline, summary=result["summary"])
    return result


def _summary(result: dict) -> dict:
    external = [skill for skill in result["skills"] if skill["origin"] == "external"]
    local = [skill for skill in result["skills"] if skill["origin"] == "local"]
    return {
        "external": len(external),
        "local": len(local),
        "update_available": [s["name"] for s in external if s["status"] == "update_available"],
        "up_to_date": [s["name"] for s in external if s["status"] == "up_to_date"],
        "entry_differs": [s["name"] for s in result["skills"] if "entry_differs" in s.get("reasons", [])],
        "errors": result["errors"],
    }


def _skill(ctx, entry: dict) -> dict:
    repo_tree = read_tree(ctx.skill_dir(entry), ctx.repo, entry["repo_path"])
    found = discover(entry["name"], ctx.skill_dir(entry), repo_tree,
                     default_entry_roots(ctx.extra_roots), configured_entries(ctx.home, entry["name"]))
    copies = [ctx.skill_dir(entry).resolve()] + [Path(item["realpath"]) for item in found["entries"] if item["realpath"]]
    result = {
        "name": entry["name"],
        "origin": entry["origin"],
        "repo_path": entry["repo_path"],
        "entries": found["entries"],
        "warnings": list(found["errors"]) + _surroundings(ctx, copies),
    }
    if entry["origin"] == "local":
        result["status"] = "ok"
        result["reasons"] = _entry_reasons(found["entries"])
        return result
    upstream = _external(ctx, entry, repo_tree)
    result["warnings"] += upstream.pop("warnings")
    result.update(upstream)
    result["reasons"] = result.pop("_reasons") + _entry_reasons(found["entries"])
    return result


def _surroundings(ctx, copies: list) -> list:
    """What lies next to the copies and is not theirs: another checkout of this repository, a staging directory
    a killed install left. Both are reported, never touched: check changes nothing outside the state directory."""
    found = []
    for real in copies:
        elsewhere = other_checkout(ctx.repo, real)
        if elsewhere:
            found.append(f"{real} 在同一个仓库的另一个检出里（{elsewhere}）。从本检出安装或回滚会改动那边的文件，"
                         "那边的登记不变，工具会拒绝；请在那个检出里运行。")
    for path in install.leftovers(copies):
        found.append(f"上次安装或回滚中断，在 {path} 留下一个临时目录（目标的一份完整副本，未跟踪）。"
                     "对那个目标运行 install 或 rollback 时会自动清理，也可以直接删除。")
    return found


def _entry_reasons(entries: list) -> list:
    reasons = []
    if any(entry["relation"] == "differs" for entry in entries):
        reasons.append("entry_differs")
    if any(entry["relation"] == "broken" for entry in entries):
        reasons.append("entry_broken")
    return reasons


def _external(ctx, entry: dict, repo_tree: dict) -> dict:
    with open_source(ctx, entry) as source:
        result = {"warnings": source.warnings}
        upstream = entry["upstream"]
        result["upstream"] = {
            "type": upstream["type"],
            "url": upstream.get("url") or sorted(upstream["files"].values())[0],
            "subpath": upstream.get("subpath"),
            "paths": upstream.get("paths"),
            "baseline": dict(source.baseline),
            "latest_release": source.latest and dict(source.latest),
            "head": source.head and dict(source.head),
            "unreleased": source.unreleased,
            "fetched_at": source.fetched_at,
            "stale": source.stale,
        }
        if source.latest is None:
            result["status"] = "error"
            result["_reasons"] = ["no_release"]
            return result
        result["baseline_to_release"] = _changes(ctx, diff_refs(source.base_refs, source.release_refs), source)
        if source.unreleased:
            result["release_to_head"] = {"commits": source.unreleased["commits"], "files": source.unreleased["files"]}
        local_refs = {path: Ref(file.mode, source.oid_of(file.data)) for path, file in repo_tree.items()}
        local = diff_refs(source.base_refs, local_refs)
        actual = sorted(set(item["path"] for item in local["modified"]) | set(local["only_in_left"]) | set(local["only_in_right"]))
        # The license file needs no declaration of its own, but it is a local
        # addition only when the baseline does not have it as it is now.
        declared = set(declared_files(entry)) | ({entry["license"]} & set(actual) if entry.get("license") else set())
        result["local"] = {
            "vs_baseline": {
                "same": local["same"],
                "files": _status_list(local),
            },
            "declared": sorted(declared),
            "undeclared": sorted(set(actual) - declared),
            "stale_declarations": sorted(declared - set(actual)),
        }
        result["license"] = _license(ctx, entry, repo_tree)
        result["status"] = "up_to_date" if result["baseline_to_release"]["same"] else "update_available"
        result["_reasons"] = []
        if result["status"] == "update_available":
            result["_reasons"].append("latest_release_differs")
        if upstream["type"] == "http":
            result["version"] = {
                "baseline": source.version_of(source.files("base")),
                "latest": source.version_of(source.files("release")),
            }
            if result["version"]["latest"] == result["version"]["baseline"] and result["status"] == "update_available":
                result["_reasons"].append("content_changed_without_version_bump")
        if source.unreleased and source.unreleased["commits"]:
            result["_reasons"].append("unreleased_commits")
        result["_reasons"] += _local_reasons(result["local"], result["license"])
        return result


def _local_reasons(local: dict, license_state: dict) -> list:
    reasons = []
    if local["undeclared"]:
        reasons.append("undeclared_local_changes")
    if local["stale_declarations"]:
        reasons.append("stale_declaration")
    if license_state["status"] == "missing":
        reasons.append("license_missing")
    return reasons


def _status_list(diff: dict) -> list:
    items = [{"path": item["path"], "status": MODIFIED, "content": item["content"], "mode": item["mode"]}
             for item in diff["modified"]]
    items += [{"path": path, "status": status, "content": True, "mode": None}
              for status, paths in ((ADDED, diff["only_in_right"]), (REMOVED, diff["only_in_left"])) for path in paths]
    return sorted(items, key=lambda item: item["path"])


def _changes(ctx, diff: dict, source) -> dict:
    """File list of a tree comparison, with line counts for modified text files."""
    items = _status_list(diff)
    modified = [item["path"] for item in items if item["status"] == MODIFIED]
    before = _quiet_files(source, "base", modified)
    after = _quiet_files(source, "release", modified)
    for item in items:
        item["lines"] = None
        if item["path"] in before and item["path"] in after:
            try:
                item["lines"] = ctx.plumbing.numstat(before[item["path"]].data, after[item["path"]].data)
            except OSError:
                item["lines"] = None
    return {"same": diff["same"], "files": items}


def _quiet_files(source, side: str, paths: list) -> dict:
    try:
        return source.files(side, paths)
    except (UpstreamUnavailable, ToolError) as error:
        source.warnings.append(f"未取到 {side} 文件内容，行数统计跳过: {error}")
        return {}


def _license(ctx, entry: dict, repo_tree: dict) -> dict:
    path = entry.get("license")
    if not path:
        return {"path": None, "status": "none"}
    local = repo_tree.get(path)
    if local is None:
        return {"path": path, "status": "missing"}
    recorded = entry["baseline"]["files"].get(path)
    unchanged = recorded is None or recorded["sha256"] == sha256(local.data)
    return {"path": path, "status": "unchanged" if unchanged else "changed_locally"}
