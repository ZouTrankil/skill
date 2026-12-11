"""Command line for skill-update."""

import argparse
import json
import os
import subprocess
import sys
import traceback
from pathlib import Path

from . import __version__, candidate, check, install, pin, report, resolve, verify
from .context import LOG_FILE, Context, default_state_home
from .errors import Refused, ToolError, Usage
from .log import Logger

OK, FAILED, USAGE, REFUSED = 0, 1, 2, 3
REGISTRY = "scripts/skill_update/registry.json"
CAPABILITIES = "capabilities.json"
COMMANDS = {
    "check": "检查上游和本机副本，不改动任何技能目录",
    "candidate": "生成保留本地调整的候选和差异报告（放在状态目录，不安装）",
    "resolve": "按给定的选择处理候选里的冲突，或确认没保住的本地改动可以不要",
    "verify": "用技能自带的 CLI 渲染样例，检查页面里没有署名和 generator meta",
    "install": "把处理好的候选装进指定目录（先备份）",
    "rollback": "把指定目录恢复到某次安装之前",
    "pin": "登记或更新基线（本地副本来源的那份上游内容）",
    "tool": "输出机器可读的能力描述（JSON）",
}
EPILOG = """\
退出码: 0 成功；1 运行了但有错误；2 用法错误；3 被安全检查拒绝，什么都没改。
机器可读的能力描述: skill-update tool schema（或 --output json tool schema）；不需要仓库和网络。
详细说明见 scripts/skill_update/README.md。\
"""


SCHEMA_FILE = Path(__file__).resolve().parent / CAPABILITIES


def main(argv=None) -> int:
    argv = list(sys.argv[1:] if argv is None else argv)
    args = _parser().parse_args(argv)
    if args.command == "tool":
        return _schema()
    home = Path(args.home).expanduser() if args.home else default_state_home()
    log = Logger(home / LOG_FILE, args.quiet)
    try:
        repo, registry_path = _locate(args)
        roots = [Path(root).expanduser() for root in args.entry_root]
        ctx = Context(repo, registry_path, home, args.offline, roots, log, require_baseline=args.command != "pin")
        data, success = args.run(ctx, args)
        errors = data.get("errors", []) if isinstance(data, dict) else []
        if _json_requested(args):
            _emit(json.dumps({"command": args.command, "success": success, "data": data, "errors": errors, "warnings": []},
                             ensure_ascii=False, indent=2))
        else:
            _emit(args.show(data))
        return OK if success else FAILED
    except Refused as error:
        return _fail(args, error, REFUSED)
    except Usage as error:
        return _fail(args, error, USAGE)
    except ToolError as error:
        return _fail(args, error, FAILED)
    except OSError as error:
        return _fail(args, ToolError(f"{error.filename}: {error.strerror or error}"), FAILED)
    except Exception:  # a defect in this tool: show where it happened
        traceback.print_exc()
        return _fail(args, ToolError("内部错误，请把上面的调用栈反馈给维护者"), FAILED)


def _schema() -> int:
    """Print the static capability description. It needs no repository, registry or network."""
    try:
        schema = json.loads(SCHEMA_FILE.read_text(encoding="utf-8"))
    except (OSError, ValueError) as error:
        return _plain_failure(f"读不到能力描述 {SCHEMA_FILE}: {error}")
    if not isinstance(schema.get("data"), dict) or schema["data"].get("version") != __version__:
        return _plain_failure(f"{SCHEMA_FILE} 的版本与入口（{__version__}）不一致，请重新生成")
    _emit(json.dumps(schema, ensure_ascii=False, indent=2))
    return OK


def _plain_failure(message: str) -> int:
    print(f"skill-update: {message}", file=sys.stderr)
    return FAILED


def _parser() -> argparse.ArgumentParser:
    early = argparse.ArgumentParser(prog="skill-update", description="让仓库里的外部技能安全地跟上上游。", epilog=EPILOG)
    _options(early, None)
    early.add_argument("--version", action="version", version=f"skill-update {__version__}")
    commands = early.add_subparsers(dest="command", metavar="COMMAND", required=True)
    late = argparse.ArgumentParser(add_help=False)
    _options(late, argparse.SUPPRESS)

    def command(name, run, show, *arguments):
        parser = commands.add_parser(name, parents=[late], help=COMMANDS[name], description=COMMANDS[name])
        for flags, options in arguments:
            parser.add_argument(*flags, **options)
        parser.set_defaults(run=run, show=show)
        return parser

    command("check", _check, lambda data: report.check_report(data),
            (("names",), {"nargs": "*", "metavar": "SKILL", "help": "只检查这些技能；默认全部"}))
    command("candidate", _candidate, _shown_candidate,
            (("name",), {"metavar": "SKILL"}),
            (("--ref",), {"metavar": "REF", "help": "用这个 tag、分支或提交，而不是最新发布"}))
    command("resolve", _resolve, _shown_candidate,
            (("candidate",), {"metavar": "CANDIDATE", "help": "候选 ID 或候选目录"}),
            (("--side",), {"action": "append", "metavar": "ID=ours|theirs", "default": [], "help": "冲突采用哪一侧；没提到的冲突留着"}),
            (("--take-suggested",), {"action": "store_true", "help": "凡是工具给了建议的冲突都按建议处理"}),
            (("--replace",), {"action": "append", "metavar": "PATH=FILE", "default": [], "help": "用人工合并或修改好的文件替换候选里的这个文件"}),
            (("--accept-loss",), {"action": "append", "metavar": "PATH", "default": [], "help": "确认这个文件里没保住的本地改动可以不要"}),
            (("--reason",), {"metavar": "TEXT", "default": "", "help": "处理依据，写进记录"}))
    command("verify", _verify, report.verify_summary,
            (("name",), {"metavar": "SKILL"}),
            (("--dir",), {"metavar": "DIR", "help": "用这个目录里的技能（例如候选目录下的 files）；默认仓库副本"}))
    command("install", _install, report.install_summary,
            (("candidate",), {"metavar": "CANDIDATE", "help": "候选 ID 或候选目录"}),
            (("--target",), {"required": True, "metavar": "DIR", "help": "要更新的已有目录"}),
            (("--authorized-by",), {"required": True, "metavar": "NAME", "help": "授权安装的人；这一项就是授权记录"}),
            (("--confirm",), {"required": True, "metavar": "CANDIDATE_ID",
                              "help": "再写一遍候选 ID，表示已经审阅过这个候选并同意安装"}),
            (("--accept-license-change",), {"action": "store_true", "help": "上游改动了许可证内容，已看过并接受"}))
    command("rollback", _rollback, report.install_summary,
            (("--target",), {"required": True, "metavar": "DIR", "help":"要恢复的目录"}),
            (("--install-id",), {"metavar": "ID", "help": "默认这个目录最近一次安装"}),
            (("--authorized-by",), {"required": True, "metavar": "NAME", "help": "授权回滚的人"}))
    command("pin", _pin, report.pin_summary,
            (("names",), {"nargs": "+", "metavar": "SKILL"}),
            (("--ref",), {"metavar": "REF", "help": "git 上游：基线对应的 tag 或提交；默认沿用已登记的 ref"}),
            (("--snapshot",), {"action": "append", "metavar": "PATH=FILE", "default": [],
                               "help": "HTTP 上游：上游文件 PATH 当时的正文保存在 FILE"}))
    command("tool", None, None, (("request",), {"metavar": "SCHEMA", "choices": ["schema"]}))
    return early


def _options(parser, unset) -> None:
    """The global options. After a subcommand they repeat with no defaults, so they add to the earlier ones."""
    parser.add_argument("--repo", metavar="DIR", default=unset, help="技能所在的仓库（默认：本脚本所在的仓库，或环境变量 SKILL_UPDATE_REPO）")
    parser.add_argument("--registry", metavar="FILE", default=unset, help="登记文件（默认 <仓库>/" + REGISTRY + "）")
    parser.add_argument("--home", metavar="DIR", default=unset, help="缓存、候选、备份和日志的目录（默认 ~/.local/state/skill-update，或 SKILL_UPDATE_HOME）")
    parser.add_argument("--entry-root", metavar="DIR", action="append", default=[] if unset is None else unset,
                        help="额外的本机入口目录；默认查 ~/.agents/skills、~/.codex/skills、~/.claude/skills")
    parser.add_argument("--offline", action="store_true", default=unset, help="不联网，只用缓存")
    parser.add_argument("--json", action="store_true", default=unset, help="stdout 输出 JSON")
    parser.add_argument("--output", metavar="FORMAT", choices=["json"], default=unset, help="输出格式；json 与 --json 相同")
    parser.add_argument("--quiet", action="store_true", default=unset, help="不输出进度信息")


def _locate(args):
    here = Path(__file__).resolve().parent
    if args.repo:
        repo = Path(args.repo).expanduser()
    elif os.environ.get("SKILL_UPDATE_REPO"):
        repo = Path(os.environ["SKILL_UPDATE_REPO"]).expanduser()
    else:
        top = subprocess.run(["git", "-C", str(here), "rev-parse", "--show-toplevel"], capture_output=True, text=True)
        repo = Path(top.stdout.strip()) if top.returncode == 0 else here.parent
    repo = repo.resolve()
    if not repo.is_dir():
        raise ToolError(f"仓库目录不存在: {args.repo or repo}")
    registry_path = Path(args.registry).expanduser().resolve() if args.registry else repo / REGISTRY
    return repo, registry_path


def _check(ctx, args):
    result = check.run(ctx, args.names)
    return result, not result["errors"]


def _candidate(ctx, args):
    root, manifest = candidate.create(ctx, ctx.load_skill(args.name), args.ref)
    return candidate.view(root, manifest), True


def _resolve(ctx, args):
    root, manifest = resolve.resolve(ctx, args.candidate, _pairs(args.side, "--side"), args.take_suggested,
                                     _pairs(args.replace, "--replace"), args.accept_loss, args.reason)
    return candidate.view(root, manifest), True


def _verify(ctx, args):
    result = verify.run(ctx, args.name, args.dir)
    return result, result["ok"]


def _install(ctx, args):
    result = install.install(ctx, args.candidate, Path(args.target).expanduser(), args.authorized_by, args.confirm,
                   args.accept_license_change)
    return result, True


def _rollback(ctx, args):
    result = install.rollback(ctx, Path(args.target).expanduser(), args.install_id, args.authorized_by)
    return result, True


def _pin(ctx, args):
    return pin.run(ctx, args.names, args.ref, _pairs(args.snapshot, "--snapshot")), True


def _pairs(items, flag) -> dict:
    pairs = {}
    for item in items:
        key, separator, value = item.partition("=")
        if not key or not separator or not value:
            raise Usage(f"{flag} 的写法是 路径=值: {item}")
        pairs[key] = value
    return pairs


def _shown_candidate(data):
    return report.candidate_summary(data)


def _emit(text: str) -> None:
    print(text if text.endswith("\n") else text + "\n", end="")


def _json_requested(args) -> bool:
    return bool(args.json or args.output)


def _fail(args, error, code: int) -> int:
    message = str(error) or type(error).__name__
    if _json_requested(args):
        _emit(json.dumps({"command": args.command, "success": False, "data": None, "errors": [message], "warnings": []},
                         ensure_ascii=False, indent=2))
    print(f"skill-update: {message}", file=sys.stderr)
    return code
