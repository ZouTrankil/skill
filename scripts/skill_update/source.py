"""Resolved upstream data for one external skill, shared by check, candidate and pin."""

import hashlib
import re
from contextlib import contextmanager
from pathlib import Path

from .errors import ToolError, Usage
from .lock import exclusive_lock
from .registry import release_tag_pattern, version_key
from .tree import File, Ref, algorithm_of, git_blob_id, refs_from_fingerprint, sha256
from .upstream import GitUpstream, HttpUpstream, UpstreamUnavailable

VERSION_LABEL = re.compile(r"^\s*version:\s*[\"']?([0-9][0-9A-Za-z.\-]*)", re.MULTILINE)


def make_upstream(ctx, entry: dict):
    upstream = entry["upstream"]
    if upstream["type"] == "git":
        return GitUpstream(entry["name"], upstream["url"], upstream.get("subpath") or "",
                           ctx.upstream_dir / "git" / f"{entry['name']}.git", ctx.offline, upstream.get("paths"))
    return HttpUpstream(entry["name"], upstream["files"], ctx.upstream_dir / "http" / entry["name"], ctx.offline)


def content_id(files: dict) -> str:
    """A short fingerprint of a whole tree, used where there is no commit id."""
    digest = hashlib.sha256()
    for path in sorted(files):
        digest.update(f"{path}\0{files[path].mode:o}\0{sha256(files[path].data)}\n".encode())
    return digest.hexdigest()[:12]


class Source:
    """Baseline and latest-release trees of one upstream, with content loaded on demand."""

    def __init__(self, entry: dict, baseline: dict, base_refs: dict, read, algorithm: str, warnings=None):
        self.entry = entry
        self.baseline = baseline
        self.base_refs = base_refs
        self.read = read
        self.algorithm = algorithm
        self.warnings = list(warnings or [])
        self.release_refs = None
        self.latest = None
        self.target = None
        self.head = None
        self.unreleased = None
        self.fetched_at = None
        self.stale = False
        self._content = {}
        self._git = None

    def _refs(self, side: str) -> dict:
        refs = self.base_refs if side == "base" else self.release_refs
        if refs is None:
            raise ToolError(f"{self.entry['name']}: 上游没有可用的发布")
        return refs

    def files(self, side: str, paths=None) -> dict:
        """Content of the baseline ("base") or latest-release ("release") files."""
        refs = self._refs(side)
        return {path: self._file(path, refs[path]) for path in (paths or refs) if path in refs}

    def fingerprints(self, side: str) -> dict:
        """Content hashes of a tree. Git upstreams also record the blob id the upstream tree names."""
        refs = self._refs(side)
        found = {}
        for path, ref in refs.items():
            data = self._file(path, ref).data
            found[path] = {"mode": f"{ref.mode:o}", "sha256": sha256(data), "size": len(data)}
            if self._git:
                found[path]["git_blob"] = ref.oid
        return found

    def _file(self, path: str, ref: Ref) -> File:
        if ref.oid not in self._content:
            self._content[ref.oid] = self.read(path, ref.oid)
        return File(ref.mode, self._content[ref.oid])

    def at(self, ref: str) -> None:
        """Use one upstream commit as the target instead of the latest release."""
        if not self._git:
            raise Usage("HTTP 上游没有历史，不能用 --ref 指定版本")
        info = self._git.commit(ref)
        self.release_refs = self._git.tree(info["commit"])
        self.target = {"ref": ref, **info, "is_latest_release": self.latest is not None and ref == self.latest["ref"]}

    def oid_of(self, data: bytes) -> str:
        """The id this upstream's trees use for a file's content."""
        return git_blob_id(data, self.algorithm) if self._git else sha256(data)

    def version_label(self, data: bytes) -> str:
        match = VERSION_LABEL.search(data.decode("utf-8", "replace"))
        return match.group(1) if match else ""

    def version_of(self, files: dict) -> str:
        """The first `version:` value found in a tree, or an empty string."""
        return next((label for label in map(self.version_label, (file.data for file in files.values())) if label), "")


@contextmanager
def open_source(ctx, entry: dict):
    """Refresh the upstream cache and yield its Source.

    The upstream lock is held for the whole block, because content is loaded
    lazily from the shared cache while the block runs.
    """
    with exclusive_lock(ctx.upstream_lock(entry["name"]), skill=entry["name"], purpose="read-upstream"):
        yield _load_git(ctx, entry) if entry["upstream"]["type"] == "git" else _load_http(ctx, entry)


def _load_git(ctx, entry: dict) -> Source:
    upstream = make_upstream(ctx, entry)
    recorded = entry["baseline"]
    refs = refs_from_fingerprint(recorded["files"])
    algorithm = algorithm_of(next(iter(refs.values())).oid) if refs else "sha1"
    source = Source(entry, {"ref": recorded["ref"], "commit": recorded["commit"], "date": None}, refs,
                    lambda path, oid: upstream.blobs([oid])[oid], algorithm)
    source._git = upstream
    upstream.ensure()
    if not ctx.offline:
        try:
            upstream.refresh()
        except UpstreamUnavailable as error:
            source.warnings.append(f"刷新上游失败，用的是 {upstream.fetched_at() or '更早'} 的缓存: {error}")
            source.stale = True
    source.fetched_at = upstream.fetched_at()
    if recorded["commit"]:
        source.baseline["date"] = upstream.commit(recorded["commit"])["date"]
        found = {path: (ref.mode, ref.oid) for path, ref in upstream.tree(recorded["commit"]).items()}
        if found != {path: (ref.mode, ref.oid) for path, ref in refs.items()}:
            source.warnings.append(f"登记的基线文件指纹与上游 {recorded['commit'][:12]} 的文件不一致")
    source.head = upstream.head()
    pattern = release_tag_pattern(entry)
    releases = [(version_key(tag["ref"], pattern), tag) for tag in upstream.tags()]
    releases = [item for item in releases if item[0] is not None]
    if not releases:
        source.warnings.append("上游没有匹配的发布 tag")
        return source
    latest = max(releases, key=lambda item: item[0])[1]
    source.latest = {"ref": latest["ref"], **upstream.commit(latest["commit"])}
    source.release_refs = upstream.tree(source.latest["commit"])
    source.target = {**source.latest, "is_latest_release": True}
    source.unreleased = {
        "commits": upstream.count(source.latest["commit"], source.head["commit"]),
        "files": upstream.changed(source.latest["commit"], source.head["commit"]),
    }
    return source


def _load_http(ctx, entry: dict) -> Source:
    upstream = make_upstream(ctx, entry)
    recorded = entry["baseline"]
    refs = {}
    for path, fingerprint in recorded["files"].items():
        if sha256(ctx.baseline_text(entry, path)) != fingerprint["sha256"]:
            raise ToolError(f"{entry['name']}: 基线快照 {recorded['snapshot']}/{path} 的内容与登记的指纹不符")
        refs[path] = Ref(int(fingerprint["mode"], 8), fingerprint["sha256"])
    source = Source(entry, {"ref": recorded["ref"], "commit": None, "date": None}, refs,
                    lambda path, digest: _http_text(upstream, ctx, entry, path, digest), "sha256")
    meta = None
    if not ctx.offline:
        try:
            meta = upstream.fetch()
        except UpstreamUnavailable as error:
            source.warnings.append(str(error))
    if meta is None:
        meta = upstream.cached()
        source.stale = True
        if meta is not None:
            source.warnings.append(f"用的是 {meta.get('fetched_at') or '更早'} 的缓存")
    if meta is None:
        raise UpstreamUnavailable(f"{entry['name']}: 取不到上游正文，且没有缓存")
    source.fetched_at = meta.get("fetched_at")
    source.release_refs = {path: Ref(int(recorded["files"][path]["mode"], 8), info["sha256"])
                           for path, info in meta["files"].items() if path in recorded["files"]}
    if not source.release_refs:
        raise UpstreamUnavailable(f"{entry['name']}: 上游缓存里没有这个技能的文件")
    source.latest = {"ref": "current", "commit": content_id(source.files("release")), "date": None}
    source.target = {**source.latest, "is_latest_release": True}
    return source


def _http_text(upstream, ctx, entry: dict, path: str, digest: str) -> bytes:
    """A file's text: from the HTTP cache when it was fetched, else from the tracked baseline snapshot."""
    if not upstream.has(digest):
        try:
            return ctx.baseline_text(entry, path)
        except OSError as error:
            raise UpstreamUnavailable(f"基线快照 {entry['baseline']['snapshot']}/{path} 读不到: {error}")
    return upstream.content(digest)
