"""Text reports. Check output goes to stdout; the candidate report is saved with the candidate."""

from . import merge3
from .log import short, tilde
FILE_STATUS = {
    "unchanged": "未改动", "upstream": "采用上游改动", "local": "保留本地改动", "merged": "自动合并",
    "identical-change": "两边改动相同", "conflict": "有冲突", "resolved": "冲突已处理", "manual": "人工改动",
    "added-upstream": "上游新增", "added-local": "仅本地有", "added-both": "两边各自新增",
    "removed-upstream": "上游已删除", "removed-local": "本地已删除", "removed-both": "两边都已删除",
}
ADJUSTMENT_STATUS = {"kept": "全部保留", "dropped": "有丢失", "restored": "本地删除的行又回来了", "pending": "等冲突处理"}
DECLARED_STATUS = {"kept": "仍是本地调整", "absorbed": "上游已包含", "pending": "等冲突处理"}
LICENSE_STATUS = {"none": "未登记", "present": "在候选里，内容与基线一致", "missing": "候选里没有",
                  "changed-upstream": "上游改动了内容"}
SKILL_STATUS = {"up_to_date": "已是最新", "update_available": "有更新", "error": "出错", "ok": "正常"}
RELATION = {"same": "与仓库副本一致", "differs": "与仓库副本不同", "broken": "链接失效", "not-directory": "不是目录"}
SIDE = {"ours": "本地", "base": "基线", "theirs": "上游", "manual": "人工合并"}


def _ref_name(ref, commit) -> str:
    """A tag or branch by its name. A commit given as an id is called 提交, because its shortened id follows."""
    ref = ref or "?"
    return "提交" if commit and commit.lower().startswith(ref.lower()) else ref


def check_report(result: dict) -> str:
    lines = [f"skill-update {result['version']} 检查  {result['generated_at']}  {'离线' if result['offline'] else '联网'}",
             f"仓库 {tilde(result['repo'])}   状态目录 {tilde(result['state_home'])}", ""]
    for skill in result["skills"]:
        lines += _skill(skill)
    for error in result["errors"]:
        lines += [f"错误 {error['skill']}: {error['error']}"]
    summary = result["summary"]
    lines += ["", f"合计: 有更新 {len(summary['update_available'])}（{', '.join(summary['update_available']) or '无'}）；"
              f"最新 {len(summary['up_to_date'])}（{', '.join(summary['up_to_date']) or '无'}）；"
              f"本机副本与仓库不同 {len(summary['entry_differs'])}；出错 {len(summary['errors'])}"]
    return "\n".join(lines) + "\n"


def _skill(skill: dict) -> list:
    lines = [f"{skill['name']}  [{SKILL_STATUS.get(skill['status'], skill['status'])}]  {skill['repo_path']}"]
    if skill["status"] == "error":
        lines += [f"  错误: {skill.get('error')}"]
    if skill["origin"] == "external" and "upstream" in skill:
        lines += _upstream(skill)
    local = skill.get("local")
    if local:
        lines += _local(local)
        license_state = skill["license"]
        if license_state["status"] != "none":
            lines += [f"  许可证 {license_state['path']}: " + {
                "unchanged": "与基线一致", "changed_locally": "与基线不同"}.get(license_state["status"], license_state["status"])]
    lines += _entries(skill.get("entries", []))
    for warning in skill.get("warnings", []):
        lines += [f"  警告: {warning}"]
    if skill["status"] == "update_available":
        lines += [f"  下一步: skill-update candidate {skill['name']}"]
    lines += [""]
    return lines


def _upstream(skill: dict) -> list:
    upstream = skill["upstream"]
    latest = upstream.get("latest_release")
    lines = [f"  上游 {upstream['url']}" + _where(upstream)]
    baseline = upstream["baseline"]
    lines += [f"  基线 {_ref_name(baseline['ref'], baseline['commit'])}"
              + (f"  {short(baseline['commit'])}  {baseline['date']}" if baseline.get("commit") else "")]
    if upstream["type"] == "http":
        lines += [f"  最新正文 指纹 {short(latest['commit'])}" + (f"  取回于 {upstream.get('fetched_at')}" if not upstream.get("stale") else "  取自缓存")]
    elif latest:
        lines += [f"  最新发布 {latest['ref']}  {short(latest['commit'])}  {latest.get('date')}"]
    if "version" in skill:
        lines += [f"  SKILL.md 版本号: 基线 {skill['version']['baseline'] or '?'} → 最新 {skill['version']['latest'] or '?'}"]
    if "baseline_to_release" in skill:
        lines += _changes("发布相对基线", skill["baseline_to_release"])
    head = upstream.get("head")
    unreleased = upstream.get("unreleased")
    if head and unreleased and unreleased["commits"]:
        changed = "、".join(item["path"] for item in unreleased["files"]) or "不涉及技能目录"
        lines += [f"  分支 {head['ref']} {short(head['commit'])} 比最新发布多 {unreleased['commits']} 个未发布提交，改动: {changed}"]
    return lines


def _where(upstream: dict) -> str:
    """Where the skill sits in its upstream: a directory, named files, or both."""
    if upstream.get("subpath"):
        return f"（子路径 {upstream['subpath']}）" + (f"（只看 {', '.join(upstream['paths'])}）" if upstream.get("paths") else "")
    return f"（仓库根目录，只看 {', '.join(upstream['paths'])}）" if upstream.get("paths") else ""


def _changes(title: str, changes: dict) -> list:
    if changes["same"]:
        return [f"  {title}: 无差异"]
    lines = [f"  {title}: {len(changes['files'])} 个文件"]
    for item in changes["files"]:
        lines += [f"    {item['status'][0].upper()} {item['path']}" + (f"  (+{item['lines'][0]}/-{item['lines'][1]})" if item.get("lines") else "")
                  + (f"  模式 {'→'.join(item['mode'])}" if item.get("mode") else "")]
    return lines


def _local(local: dict) -> list:
    lines = []
    changes = local["vs_baseline"]
    if changes["same"]:
        lines += ["  本地相对基线: 无差异"]
    else:
        lines += _changes("本地相对基线", {"same": False, "files": changes["files"]})
    declared = local["declared"]
    lines += [f"  登记的本地调整: " + ("、".join(declared) if declared else "无")]
    if local["undeclared"]:
        lines += [f"  未登记的本地改动: " + "、".join(local["undeclared"])]
    if local["stale_declarations"]:
        lines += [f"  登记里已不再成立的文件: " + "、".join(local["stale_declarations"])]
    return lines


def _entries(entries: list) -> list:
    if not entries:
        return ["  本机副本: 没有找到"]
    lines = ["  本机副本:"]
    for entry in entries:
        kind = f"链接 → {entry['link_target']}" if entry["kind"] == "link" else "目录"
        lines += [f"    {tilde(entry['path'])}  ({kind})  {RELATION.get(entry['relation'], entry['relation'])}"]
        if entry["differences"]:
            for path in entry["differences"]["modified"]:
                lines += [f"      改动 {path}"]
            for path in entry["differences"]["missing_in_entry"]:
                lines += [f"      缺少 {path}"]
            for path in entry["differences"]["extra_in_entry"]:
                lines += [f"      多出 {path}"]
    return lines


def candidate_report(manifest: dict) -> str:
    target, base = manifest["target"], manifest["base"]
    status = (f"有 {len([c for c in manifest['conflicts'] if not c['resolved']])} 处冲突未处理" if manifest["status"] == "conflicted"
              else "冲突已全部处理" if manifest["resolutions"] else "无冲突")
    lines = [f"# 候选 {manifest['skill']} → 上游 {target['ref']}", "",
             f"- 候选 ID: `{manifest['candidate_id']}`",
             f"- 生成时间: {manifest['created']}（skill-update {manifest['tool_version']}）",
             f"- 状态: {status}",
             f"- 上游: {manifest['upstream']['url']}" + (f"（子路径 {manifest['upstream']['subpath']}）" if manifest['upstream'].get('subpath') else ""),
             f"- 基线: {_ref_name(base['ref'], base['commit'])}"
             + (f"  {short(base['commit'])}  {base.get('date')}" if base.get("commit") else ""),
             f"- 目标: {target['ref']}  {short(target['commit'])}" + (f"  {target.get('date')}" if target.get("date") else "")
             + ("" if target.get("is_latest_release") else "（不是最新发布，是 --ref 指定的）"),
             f"- 来源: 仓库副本 {tilde(manifest['source']['repo'])}/{manifest['source']['repo_path']}"
             + ("" if not manifest["entries"] else f"，另有 {len(manifest['entries'])} 个本机入口"),
             "", "## 文件", ""]
    for path, record in sorted(manifest["files"].items()):
        note = FILE_STATUS.get(record["status"], record["status"])
        if record.get("lines"):
            note += f"  (+{record['lines'][0]}/-{record['lines'][1]})"
        if record.get("mode_note"):
            note += f"；{record['mode_note']}"
        lines += [f"- `{path}`  {note}"]
    adjustments = manifest["adjustments"]
    lines += ["", "## 本地调整", ""]
    for item in adjustments["declared"]:
        lines += [f"- [{DECLARED_STATUS[item['status']]}] {item['summary']}（{'、'.join(item['files'])}）"]
    for path, info in sorted(adjustments["files"].items()):
        lines += [f"- `{path}`: {_adjustment(info)}"]
    if not adjustments["declared"] and not adjustments["files"]:
        lines += ["本地副本与基线没有差异。"]
    lines += ["", "## 冲突", ""]
    open_conflicts = [item for item in manifest["conflicts"] if not item["resolved"]]
    if not open_conflicts:
        lines += ["没有未处理的冲突。"]
    for conflict in open_conflicts:
        lines += [f"- {conflict['id']} `{conflict['file']}` 第 {conflict.get('position', {}).get('line', '?')} 行：{_describe_conflict(conflict)}"]
    if manifest["resolutions"]:
        lines += ["", "已处理:", ""]
        for item in manifest["resolutions"]:
            how = {None: "确认不保留", "manual": "人工合并后替换"}.get(item["side"]) or SIDE[item["side"]]
            lines += [f"- {item['id'] or '—'} `{item['file']}`：{how}。{item['reason']}"]
    lines += ["", "## 许可证", "", f"- {manifest['license']['path'] or '未登记'}: {LICENSE_STATUS[manifest['license']['status']]}", "",
              "## 审阅", "",
              "- `changes.diff`  本地副本 → 候选（安装后会变成什么样）",
              "- `adjustments.diff`  上游发布 → 候选（本地调整是否都还在）",
              "- `conflicts/`  每处冲突的两个版本，长行已按语句拆开"]
    if manifest["resolutions"]:
        lines += ["- `resolution.diff`  处理前的候选 → 处理后的候选"]
    lines += ["", "## 下一步", ""]
    for step in _steps(manifest["skill"], manifest["candidate_id"], manifest.get("todo", [])):
        lines += ["    " + step]
    return "\n".join(lines) + "\n"


def _describe_conflict(conflict: dict) -> str:
    kind = conflict["kind"]
    if kind == "content":
        text = "两边改了同一处"
    elif kind == "file":
        text = "整个文件无法按行合并"
    elif kind == "binary":
        text = "二进制文件两边都改了"
    elif kind == "deleted-local":
        text = "本地删除了这个文件，上游改了它"
    elif kind == "deleted-upstream":
        text = "上游删除了这个文件，本地改了它"
    elif kind == "mode":
        text = f"两边改了文件模式（本地 {conflict['modes']['ours']}，上游 {conflict['modes']['theirs']}）"
    else:
        text = kind
    suggestion = conflict.get("suggestion")
    if suggestion:
        text += f"。工具建议采用{SIDE[suggestion['side']]}：{because(suggestion)}"
    if conflict.get("linked"):
        text += f"。它和冲突 {conflict['linked']} 是同一段文本的两个位置，两处必须选同一侧"
    return text + "。"


def because(suggestion: dict) -> str:
    """Why one side is suggested."""
    if suggestion["because"] == "moved":
        where = "上游" if suggestion["side"] == "theirs" else "本地副本"
        return f"同一段文本两边放在不同位置，和冲突 {suggestion['with']} 一起采用{SIDE[suggestion['side']]}就是{where}的位置"
    first, last = suggestion["lines"]
    if suggestion["found_in"] == "theirs":
        return f"本地这一侧的改动已逐字出现在上游第 {first}–{last} 行"
    return f"上游这一侧的改动已逐字出现在本地副本第 {first}–{last} 行"


def conflict_review(conflict: dict, content: bytes, labels: dict) -> str:
    """One conflict with its virtual lines shown as real line breaks."""
    position = conflict.get("position", {})
    where = f"候选文件第 {position.get('line', '?')} 行"
    if position.get("inline"):
        where += "（冲突从一条长行的中间开始，下面按语句拆行显示）"
    lines = [f"冲突 {conflict['id']}  文件 {conflict['file']}  位置 {where}", "", _describe_conflict(conflict), "",
             f"处理: skill-update resolve <候选> --side {conflict['id']}=<ours|theirs>，"
             f"或人工合并后 --replace {conflict['file']}=<合并好的文件>", "", "```diff"]
    for side, marker in (("ours", "<<<<<<<"), ("base", "|||||||"), ("theirs", ">>>>>>>")):
        if side == "theirs":
            lines += ["======="]
        lines += [f"{marker} {SIDE[side]}{_span(conflict, side)}"]
        section = conflict["sections"][side]
        text = merge3.expand(content[section["offset"]:section["offset"] + section["length"]]).decode("utf-8", "replace")
        lines += (text.rstrip("\n").split("\n") if text else ["(空)"])
    lines += ["```", ""]
    return "\n".join(lines)


def _span(conflict: dict, side: str) -> str:
    span = (conflict.get("lines") or {}).get(side)
    return f"（{SIDE[side]}文件第 {span[0] + 1}–{span[1]} 行）" if span else ""


def candidate_summary(view: dict) -> str:
    target = view["upstream"]
    lines = [f"候选 {view['skill']} → 上游 {target['ref']}" + ("" if target.get("is_latest_release") else "（--ref 指定，不是最新发布）"),
             f"目录 {tilde(view['root'])}",
             f"状态: {_candidate_status(view)}"]
    for item in view["adjustments"]["declared"]:
        lines += [f"本地调整 [{DECLARED_STATUS[item['status']]}] {item['summary']}（{'、'.join(item['files'])}）"]
    for path, info in sorted(view["adjustments"]["files"].items()):
        lines += [f"  {path}: {_adjustment(info)}"]
    lines += ["许可证 " + (view["license"]["path"] or "未登记") + f": {LICENSE_STATUS[view['license']['status']]}"]
    for warning in view["warnings"]:
        lines += ["警告: " + warning]
    open_conflicts = [item for item in view["conflicts"] if not item["resolved"]]
    if open_conflicts:
        lines += [f"冲突 {len(open_conflicts)} 处（两个版本见 {tilde(view['root'])}/conflicts/）:"]
        for conflict in open_conflicts:
            where = f" 第 {conflict['position']['line']} 行" if conflict.get("position") else ""
            lines += [f"  - {conflict['id']} {conflict['file']}{where}: {_describe_conflict(conflict)}"]
    accepted = [item for item in view["resolutions"] if item["kind"] == "lost-adjustment"]
    done = [item for item in view["resolutions"] if item["kind"] != "lost-adjustment"]
    if done:
        lines += ["已处理的冲突和人工改动:"]
        for item in done:
            side = "人工合并后替换" if item["kind"] == "manual-edit" else SIDE.get(item['side'], item['side'])
            lines += [f"  - {item['id'] or '—'} {item['file']}: {side}。{item['reason']}"]
    if accepted:
        lines += ["已确认不保留的本地改动:"]
        for item in accepted:
            lines += [f"  - {item['file']}（{ADJUSTMENT_STATUS[item['accepted']]}）。{item['reason']}"]
    lines += [f"审阅: {tilde(view['root'])}/report.md、changes.diff、adjustments.diff"]
    if view["verify"]["required"]:
        lines += ["校验: " + _verify_state(view["verify"])]
    lines += ["下一步:"] + ["  " + step for step in _steps(view["skill"], view["candidate_id"], view["todo"])]
    return "\n".join(lines) + "\n"


def _adjustment(info: dict) -> str:
    """One file's local edit and what became of it in the candidate."""
    text = f"{ADJUSTMENT_STATUS[info['status']]}，本地新增或改写 {info['total']} 行"
    if info["status"] != "pending":
        text += f"（上游发布里已有 {info['in_upstream']} 行）"
        if info["missing"]:
            text += f"，候选里少了 {info['missing']} 行，其中 {info['missing'] - info['missing_in_upstream']} 行上游里也没有"
        if info["deleted"]:
            text += f"；本地删除 {info['deleted']} 行"
            text += (f"，上游发布里还有 {info['deleted_in_upstream']} 行" if info["deleted_in_upstream"]
                     else "，上游发布里也都删了")
            if info["back"]:
                text += f"，候选里又回来 {info['back']} 行"
        if info["duplicated"]:
            text += f"；有 {info['duplicated']} 行本地加的行上游也加了，候选里出现了两次，请核对"
    return text + ("；已确认不保留" if info.get("accepted") else "")


def _verify_state(verified: dict) -> str:
    if verified.get("at") is None:
        return "还没有做"
    if not verified["ok"]:
        return f"没有通过（{verified['at']}）"
    return f"通过（{verified['at']}）" if verified["current"] else f"通过过（{verified['at']}），但之后又改动过，要重做"


def _steps(skill: str, name: str, todo: list) -> list:
    """What to run next, in order; the install command once nothing is left."""
    commands = []
    for item in todo:
        if item["step"] == "resolve":
            commands.append(f"skill-update resolve {name} --take-suggested，或 --side <ID>=ours|theirs；未处理的冲突: "
                            + "、".join(item["conflicts"]))
        elif item["step"] == "accept-loss":
            commands.append("skill-update resolve " + name + "".join(f" --accept-loss {path}" for path in item["files"])
                            + ' --reason "..."')
        elif item["step"] == "verify":
            commands.append(f"skill-update verify {skill} --dir <候选目录>/files")
        elif item["step"] == "license-missing":
            commands.append("候选里没有登记的许可证文件：核对 registry 的 license 和上游之后重新生成候选")
    if not todo:
        commands.append(f"skill-update install {name} --target <要更新的目录> --authorized-by <授权人> --confirm {name}")
    return commands


BLOCKING = {"accept-loss": "有本地改动没有保住，等确认", "license-missing": "候选里没有登记的许可证文件",
            "verify": "等校验"}


def _candidate_status(view: dict) -> str:
    left = [item["step"] for item in view["todo"]]
    if "resolve" in left:
        return f"有 {len([c for c in view['conflicts'] if not c['resolved']])} 处冲突未处理，不能安装"
    if left:
        return "冲突已全部处理，还不能安装：" + "、".join(dict.fromkeys(BLOCKING[step] for step in left))
    return "无冲突，可以安装" if not view["resolutions"] else "冲突已全部处理，可以安装"


def install_summary(data: dict) -> str:
    if data["state"] == "rolled-back":
        lines = [f"已回滚 {tilde(data['target'])}（安装 {data['install_id']}，候选 {data['candidate_id']}）",
                 f"目录恢复为安装前的内容；安装后的内容保存在 {tilde(data['backup'])}/rolled_back"
                 if data["rolled_back_copy"] else "目录在这次运行之前已经是安装前的内容，这次只补上了记录"]
    else:
        lines = [f"已安装 {data['skill']}（候选 {data['candidate_id']}，上游 {data['upstream']['ref']}）",
                 f"目标 {tilde(data['target'])}" + (f"（由 {tilde(data['target_given'])} 解析而来）" if data["target_given"] != data["target"] else ""),
                 f"写入 {data['files_written']} 个文件" + (f"，原样保留 {data['files_preserved']} 个不属于技能的文件" if data["files_preserved"] else ""),
                 f"安装前的内容备份在 {tilde(data['backup'])}/before"]
    lines += [{"updated": f"登记里的基线已改为 {data['upstream']['ref']}", "restored": "登记里的基线已恢复",
               "skipped": "登记里的基线被改动过，没有覆盖，请人工核对", "not-repo-copy": "目标不是登记所在的仓库副本，基线没有改动",
               }.get(data["registry"], "")]
    lines = [line for line in lines if line]
    if data["state"] == "installed":
        lines += [f"回滚: skill-update rollback --target \"{data['target']}\" --authorized-by <授权人>"]
    return "\n".join(lines) + "\n"


def verify_summary(data: dict) -> str:
    lines = [f"校验 {data['skill']}（{data['directory']}）",
             f"命令 {data['command']}   # AM_HOME/config.json: {data['config']}"]
    if data["ok"]:
        lines += ["检查结果: 空（页面里没有署名，也没有 generator meta）"]
    else:
        lines += [f"检查结果: {len(data['findings'])} 项"]
        for item in data["findings"]:
            lines += [f"  - {item['label']} ×{item['count']}（第 {item['line']} 行）: {item['sample']}"]
    return "\n".join(lines) + "\n"


def pin_summary(results: list) -> str:
    lines = []
    for item in results:
        baseline, local = item["baseline"], item["local_vs_baseline"]
        lines += [f"{item['name']} 基线记为 {_ref_name(baseline['ref'], baseline['commit'])}"
                  + (f"（{short(baseline['commit'])}）" if baseline.get("commit") else "")
                  + f"，{len(baseline['files'])} 个文件"]
        if local["same"]:
            lines += ["  本地副本与基线一致，没有本地调整"]
        else:
            lines += ["  本地副本相对基线的差异（就是需要登记的本地调整）:"]
            lines += [f"    改动 {path}" for path in local["modified"]]
            lines += [f"    仅本地有 {path}" for path in local["only_local"]]
            lines += [f"    仅上游有 {path}" for path in local["only_upstream"]]
    return "\n".join(lines) + "\n"
