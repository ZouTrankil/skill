import json
import os
import sys
from datetime import datetime, timezone
from pathlib import Path


def now_iso() -> str:
    return datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")


def short(value: str, size: int = 12) -> str:
    return value[:size]


def tilde(path) -> str:
    home = os.path.join(str(Path.home()), "")
    text = str(path)
    return "~" + text[len(home) - 1:] if home and text.startswith(home) else text


class Logger:
    def __init__(self, log_file: Path, quiet: bool = False):
        self.log_file = log_file
        self.quiet = quiet

    def info(self, message: str) -> None:
        if not self.quiet:
            print(message, file=sys.stderr)

    def warn(self, message: str) -> None:
        print(f"警告: {message}", file=sys.stderr)

    def event(self, kind: str, **fields) -> None:
        record = {"time": now_iso(), "event": kind, **fields}
        try:
            self.log_file.parent.mkdir(parents=True, exist_ok=True)
            with self.log_file.open("a", encoding="utf-8") as handle:
                handle.write(json.dumps(record, ensure_ascii=False, sort_keys=True) + "\n")
        except OSError as error:
            self.warn(f"日志写入失败 {self.log_file}: {error}")
