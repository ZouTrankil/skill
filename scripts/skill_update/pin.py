"""pin: record the baseline, the upstream content a local copy was derived from."""

from pathlib import Path

from . import registry
from .errors import ToolError, Usage
from .lock import exclusive_lock
from .source import make_upstream
from .tree import Ref, diff_refs, read_tree, sha256
from .upstream import UpstreamUnavailable


def run(ctx, names, ref: str, snapshots: dict) -> list:
    """Write each named skill's baseline into the registry. Returns one report per skill.

    Every baseline is found before anything is written. Snapshot files go in
    place before the registry is saved, and a directory the saved registry does
    not point to is removed after, so each baseline on disk is always whole.
    """
    results, texts = [], {}
    with exclusive_lock(ctx.registry_lock(), what="登记文件", registry=str(ctx.registry_path), purpose="pin"):
        ctx.registry = registry.load(ctx.registry_path, require_baseline=False)
        try:
            for entry in ctx.selected(names):
                if entry["origin"] != "external":
                    raise Usage(f"{entry['name']} 是本仓库维护的技能，没有上游基线")
                with exclusive_lock(ctx.upstream_lock(entry["name"]), skill=entry["name"], purpose="pin"):
                    entry["baseline"], content = _pin(ctx, entry, ref, snapshots)
                if content:
                    texts[entry["baseline"]["snapshot"]] = content
                results.append(_report(ctx, entry, entry["baseline"]))
            for snapshot, content in texts.items():
                registry.write_snapshot(ctx.registry_dir, snapshot, content)
            registry.validate({"schema": registry.SCHEMA, "skills": [item for item in ctx.registry["skills"] if item.get("baseline")]},
                              ctx.registry_dir)
            registry.save(ctx.registry_path, ctx.registry)
            ctx.log.event("pin", skills=[item["name"] for item in results], refs=[item["baseline"]["ref"] for item in results])
        finally:
            registry.prune_snapshots(ctx.registry_dir, ctx.registry_path)
    return results


def _pin(ctx, entry: dict, ref: str, snapshots: dict) -> tuple:
    """The baseline, and for an HTTP upstream the snapshot files it names."""
    if entry["upstream"]["type"] == "git":
        return _git(ctx, entry, ref)
    return _http(ctx, entry, snapshots)


def _git(ctx, entry: dict, ref: str) -> tuple:
    upstream = make_upstream(ctx, entry)
    upstream.ensure()
    if not ctx.offline:
        try:
            upstream.refresh()
        except UpstreamUnavailable as error:
            ctx.log.warn(f"{entry['name']}: 刷新上游失败，基线取自缓存（{upstream.fetched_at()}）: {error}")
    ref = ref or entry.get("baseline", {}).get("ref")
    if not ref:
        raise Usage(f"{entry['name']}: 需要 --ref 指定基线对应的上游 tag 或提交")
    info = upstream.commit(ref)
    refs = upstream.tree(info["commit"])
    blobs = upstream.blobs([item.oid for item in refs.values()])
    files = {path: {"mode": f"{item.mode:o}", "sha256": sha256(blobs[item.oid]), "git_blob": item.oid}
             for path, item in refs.items()}
    return {"ref": ref, "commit": info["commit"], "files": files}, {}


def _http(ctx, entry: dict, snapshots: dict) -> tuple:
    """HTTP upstreams keep no history, so the operator supplies the text the copy was derived from."""
    content = {}
    for path in entry["upstream"]["files"]:
        if path not in snapshots:
            raise Usage(f"{entry['name']}: 需要 --snapshot {path}=<保存着上游当时正文的文件>")
        content[path] = Path(snapshots[path]).expanduser().read_bytes()
    files = {path: {"mode": "100644", "sha256": sha256(data)} for path, data in content.items()}
    return {"ref": "pinned", "snapshot": registry.snapshot_dir(entry["name"], files), "files": files}, content


def _report(ctx, entry: dict, baseline: dict) -> dict:
    """The baseline plus how the repo copy differs from it: that difference is the local adjustments."""
    ours = read_tree(ctx.skill_dir(entry), ctx.repo, entry["repo_path"])
    base = {path: Ref(int(item["mode"], 8), item["sha256"]) for path, item in baseline["files"].items()}
    local = {path: Ref(file.mode, sha256(file.data)) for path, file in ours.items()}
    diff = diff_refs(base, local)
    return {
        "name": entry["name"],
        "baseline": {"ref": baseline["ref"], "commit": baseline.get("commit"), "files": sorted(baseline["files"])},
        "local_vs_baseline": {
            "same": diff["same"],
            "modified": [item["path"] for item in diff["modified"]],
            "only_local": diff["only_in_right"],
            "only_upstream": diff["only_in_left"],
        },
    }
