import gzip
import json
import os
import shutil
import urllib.error
import urllib.request
from pathlib import Path

from . import __version__
from .errors import ToolError
from .gitio import NO_LAZY_FETCH, run
from .log import now_iso
from .tree import JUNK, Ref, Unsupported, sha256

NETWORK_TIMEOUT = 300
HTTP_TIMEOUT = 30


class UpstreamUnavailable(ToolError):
    pass


def _tail(stderr: bytes) -> str:
    lines = stderr.decode("utf-8", "replace").strip().splitlines()
    return lines[-1] if lines else ""


def _text(data: bytes) -> str:
    return data.decode("utf-8", "surrogateescape")


class GitUpstream:
    """A bare, blob-less clone of the upstream. Nothing is ever checked out.

    subpath is the directory that holds the skill. paths, when given, narrows
    it to named files, for skills that live among a repository's other files.
    """

    def __init__(self, name: str, url: str, subpath: str, git_dir: Path, offline: bool, paths=None):
        self.name = name
        self.url = url
        self.subpath = subpath.strip("/")
        self.paths = list(paths) if paths else None
        self.git_dir = git_dir
        self.offline = offline
        self.stamp = git_dir.with_name(f"{git_dir.name}.fetched.json")

    @property
    def scope(self) -> list:
        """Pathspec that limits git to the skill's directory. Empty for a repository root."""
        return [self.subpath] if self.subpath and self.subpath != "." else []

    @property
    def prefix(self) -> int:
        """How many leading characters ls-tree and diff output add before a skill-relative path."""
        return len(self.subpath) + 1 if self.scope else 0

    def _wanted(self, path: str) -> bool:
        return self.paths is None or path[self.prefix:] in self.paths

    def _mark_fetched(self) -> None:
        self.stamp.write_text(json.dumps({"fetched_at": now_iso()}) + "\n", encoding="utf-8")

    def fetched_at(self):
        try:
            return json.loads(self.stamp.read_text(encoding="utf-8"))["fetched_at"]
        except (OSError, ValueError, KeyError):
            return None

    def _git(self, *args, stdin=None, check=True, timeout=None):
        """Run one git command on the cache. Missing objects are never fetched behind git's back."""
        env = dict(os.environ, GIT_TERMINAL_PROMPT="0", GIT_OPTIONAL_LOCKS="0")
        env[NO_LAZY_FETCH] = "1"
        result = run(["git", f"--git-dir={self.git_dir}", *args], env=env, stdin=stdin, timeout=timeout)
        if check and result.returncode:
            raise UpstreamUnavailable(f"git {args[0]} 失败 ({self.name}): {_tail(result.stderr)}")
        return result

    def _track_everything(self) -> None:
        """Fetch every branch into refs/heads and every tag, so a tag or branch can be named directly."""
        have = _text(self._git("config", "--get-all", "remote.origin.fetch", check=False).stdout).split()
        for refspec in ("+refs/heads/*:refs/heads/*", "+refs/tags/*:refs/tags/*"):
            if refspec not in have:
                self._git("config", "--add", "remote.origin.fetch", refspec)

    def ensure(self) -> None:
        if (self.git_dir / "HEAD").is_file():
            current = _text(self._git("config", "remote.origin.url").stdout).strip()
            if current != self.url:
                raise UpstreamUnavailable(
                    f"{self.name}: 上游缓存记录的地址是 {current}，与登记的 {self.url} 不一致；请删除缓存后重试")
            self._track_everything()
            return
        if self.offline:
            raise UpstreamUnavailable(f"{self.name}: 离线模式且没有上游缓存 {self.git_dir}")
        self.git_dir.parent.mkdir(parents=True, exist_ok=True)
        final = self.git_dir
        for stale in final.parent.glob(f".{final.name}.cloning-*"):
            shutil.rmtree(str(stale), ignore_errors=True)
        staging = final.with_name(f".{final.name}.cloning-{os.getpid()}")
        shutil.rmtree(staging, ignore_errors=True)
        self.git_dir = staging
        self._git("clone", "--bare", "--filter=blob:none", "--", self.url, str(staging), timeout=NETWORK_TIMEOUT)
        self._track_everything()
        self._git("fetch", "--prune", "origin", timeout=NETWORK_TIMEOUT)
        os.rename(staging, final)
        self.git_dir = final
        self._mark_fetched()

    def refresh(self) -> None:
        self._git("fetch", "--prune", "origin", timeout=NETWORK_TIMEOUT)
        self._mark_fetched()

    def head(self) -> dict:
        branch = _text(self._git("symbolic-ref", "--short", "HEAD").stdout).strip()
        return {"ref": branch, **self.commit(branch)}

    def commit(self, ref: str) -> dict:
        result = self._git("rev-parse", "--verify", "--quiet", f"{ref}^{{commit}}", check=False)
        if result.returncode:
            raise UpstreamUnavailable(f"{self.name}: 上游没有 ref {ref!r}")
        commit = _text(result.stdout).strip()
        # `git show -s` still runs rename detection over the commit, which reads
        # blobs a blobless clone does not have. `git log -1` does not.
        date = _text(self._git("log", "-1", "--format=%cI", commit).stdout).strip()
        return {"commit": commit, "date": date}

    def tags(self) -> list:
        out = self._git("for-each-ref", "--format=%(refname:short)%00%(objecttype)%00%(objectname)%00%(*objectname)",
                        "refs/tags").stdout
        tags = []
        for row in filter(None, _text(out).splitlines()):
            name, kind, oid, peeled = row.split("\0")
            tags.append({"ref": name, "object": oid, "commit": peeled if kind == "tag" else oid})
        return tags

    def tree(self, commit: str) -> dict:
        out = self._git("ls-tree", "-r", "-z", commit, "--", *self.scope).stdout
        refs = {}
        for entry in filter(None, out.split(b"\0")):
            meta, path = entry.split(b"\t", 1)
            mode, kind, oid = _text(meta).split(" ")
            relative = _text(path)[self.prefix:]
            if not self._wanted(relative) or relative.rsplit("/", 1)[-1] == JUNK:
                continue
            if kind != "blob":
                raise Unsupported(f"{self.name}: 上游 {relative} 不是普通文件 ({kind})")
            refs[relative] = Ref(int(mode, 8), oid)
        if not refs:
            raise UpstreamUnavailable(f"{self.name}: 上游 {commit[:12]} 里没有技能文件（{self.subpath or '仓库根目录'}）")
        return refs

    def blobs(self, oids) -> dict:
        """Read blobs, fetching the missing ones in one batch when online."""
        wanted = list(dict.fromkeys(oids))
        listed = self._git("cat-file", "--batch-check", stdin="\n".join(wanted).encode()).stdout
        missing = [_text(line).split()[0] for line in listed.splitlines() if line.endswith(b" missing")]
        if missing:
            self._fetch_blobs(missing)
        out = self._git("cat-file", "--batch", stdin="\n".join(wanted).encode()).stdout
        blobs = {}
        position = 0
        for oid in wanted:
            end = out.index(b"\n", position)
            header = _text(out[position:end]).split(" ")
            if header[-1] == "missing":
                raise UpstreamUnavailable(f"{self.name}: 上游对象 {oid} 不在缓存中")
            size = int(header[2])
            blobs[oid] = out[end + 1:end + 1 + size]
            position = end + size + 2
        return blobs

    def _fetch_blobs(self, missing: list) -> None:
        if self.offline:
            raise UpstreamUnavailable(f"{self.name}: 上游有 {len(missing)} 个文件的内容不在缓存里，离线模式取不到")
        # With missing promisor blobs, negotiation may traverse unavailable objects.
        # Request the exact blobs without negotiation or the clone's blob:none filter.
        fetched = self._git("-c", "fetch.negotiationAlgorithm=noop", "fetch", "--no-tags", "--no-write-fetch-head", "--recurse-submodules=no",
                            "--no-filter", "origin", "--stdin", stdin=("\n".join(missing) + "\n").encode(),
                            check=False, timeout=NETWORK_TIMEOUT)
        if fetched.returncode:
            raise UpstreamUnavailable(f"{self.name}: 上游有 {len(missing)} 个文件的内容不在缓存里，联网取回失败: "
                                      f"{_tail(fetched.stderr)}")

    def changed(self, old: str, new: str) -> list:
        out = self._git("diff", "--name-status", "-z", "--no-renames", "--no-textconv", old, new, "--",
                        *self.scope).stdout
        fields = iter(filter(None, (part.decode("utf-8", "surrogateescape") for part in out.split(b"\0"))))
        return [{"status": status, "path": path[self.prefix:]} for status, path in zip(fields, fields)
                if self._wanted(path)]

    def count(self, old: str, new: str) -> int:
        return int(_text(self._git("rev-list", "--count", f"{old}..{new}").stdout).strip())


class HttpUpstream:
    """Upstream files served over HTTP with no history. Every fetched body is kept by content hash."""

    def __init__(self, name: str, files: dict, cache_dir: Path, offline: bool):
        self.name = name
        self.files = files
        self.cache_dir = cache_dir
        self.offline = offline

    @property
    def index(self) -> Path:
        return self.cache_dir / "latest.json"

    def _object(self, digest: str) -> Path:
        return self.cache_dir / "objects" / digest[:2] / digest

    def fetch(self) -> dict:
        files = {}
        for path, url in self.files.items():
            data, meta = http_get(url)
            digest = sha256(data)
            target = self._object(digest)
            target.parent.mkdir(parents=True, exist_ok=True)
            target.write_bytes(data)
            files[path] = {"url": url, "sha256": digest, "size": len(data), **meta}
        fetched = {"fetched_at": now_iso(), "files": files}
        temporary = self.index.with_suffix(".tmp")
        temporary.write_text(json.dumps(fetched, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
        os.replace(temporary, self.index)
        return fetched

    def cached(self):
        if not self.index.is_file():
            return None
        try:
            return json.loads(self.index.read_text(encoding="utf-8"))
        except ValueError:
            return None

    def has(self, digest: str) -> bool:
        return self._object(digest).is_file()

    def content(self, digest: str) -> bytes:
        return self._object(digest).read_bytes()


def http_get(url: str) -> tuple:
    request = urllib.request.Request(
        url, headers={"User-Agent": f"skill-update/{__version__}", "Accept-Encoding": "gzip"})
    try:
        with urllib.request.urlopen(request, timeout=HTTP_TIMEOUT) as response:
            data = response.read()
            if response.headers.get("Content-Encoding", "").lower() == "gzip":
                data = gzip.decompress(data)
            meta = {"status": response.status, "final_url": response.geturl(),
                    "etag": response.headers.get("ETag"), "last_modified": response.headers.get("Last-Modified")}
            return data, meta
    except (urllib.error.URLError, OSError, ValueError) as error:
        raise UpstreamUnavailable(f"{url}: 取不到上游正文 ({error})")
