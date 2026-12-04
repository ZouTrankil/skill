import fcntl
import hashlib
import json
import os
from contextlib import contextmanager
from pathlib import Path

from .errors import Busy
from .log import now_iso

_held = {}


def read_lock_info(lock_file: Path) -> dict:
    try:
        return json.loads(lock_file.read_text(encoding="utf-8") or "{}")
    except (OSError, ValueError):
        return {}


@contextmanager
def exclusive_lock(lock_file: Path, what: str = "同一目标", **info):
    """Hold an exclusive advisory lock on lock_file until the block exits.

    A block that runs inside another block holding the same lock keeps it, so a
    step takes the lock it needs without knowing whether its caller did. The
    kernel releases the lock when the process exits, so a crashed writer never
    leaves the target locked.
    """
    key = str(lock_file)
    if key in _held:
        _held[key] += 1
        try:
            yield
        finally:
            _held[key] -= 1
            if not _held[key]:
                del _held[key]
        return
    lock_file.parent.mkdir(parents=True, exist_ok=True)
    handle = os.open(str(lock_file), os.O_RDWR | os.O_CREAT, 0o644)
    try:
        try:
            fcntl.flock(handle, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except OSError:
            holder = read_lock_info(lock_file)
            raise Busy(f"另一个进程正在处理{what} (pid {holder.get('pid', '?')}，{holder.get('time', '?')})")
        os.ftruncate(handle, 0)
        payload = json.dumps({"pid": os.getpid(), "time": now_iso(), **info}).encode("utf-8")
        os.write(handle, payload)
        os.fsync(handle)
        _held[key] = 1
        try:
            yield
        finally:
            del _held[key]
    finally:
        os.close(handle)


def lock_file_for(locks_dir: Path, kind: str, key: str) -> Path:
    digest = hashlib.sha256(os.fsencode(key)).hexdigest()[:16]
    return locks_dir / f"{kind}-{digest}.lock"
