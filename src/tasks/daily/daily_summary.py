"""把一次日常任务组的结果写入文本报告。"""

from __future__ import annotations

import os
import time
import webbrowser
from datetime import datetime
from pathlib import Path

from src.data.home_replenishment import AUTO_KEY

DEFAULT_KEEP_DAYS = 7


def get_software_name() -> str:
    """从应用启动配置读取软件名（gui_title），应用未启动时使用默认名称。"""
    try:
        from ok import og

        return (og.config or {}).get("gui_title", "ok-ap")
    except Exception:
        return "ok-ap"


def iter_summary_candidates(base_name: str):
    """生成报告文件名候选序列，用于避免同一秒内重复创建导致覆盖。"""
    base_path = Path(base_name)
    stem = base_path.stem or base_path.name
    suffix = base_path.suffix if base_path.suffix else ".txt"

    yield f"{stem}{suffix}"

    index = 1
    while True:
        yield f"{stem}_{index}{suffix}"
        index += 1


def summarize_group(sections, grouped, *, account_id="", account_user="", interrupted=False) -> dict:
    """Count each section once, keeping its first failure and any interrupted step."""
    statuses = {"success": [], "failed": [], "aborted": [], "skipped": [], "pending": []}
    failures = {}
    current = ""
    for section in sections:
        results = grouped.get(section, ())
        states = {item.result for item in results}
        if "aborted" in states:
            current = section
        if "failed" in states:
            state = "failed"
            failure = next(item for item in results if item.result == "failed")
            failures[section] = failure.detail or "任务返回 False"
        elif "aborted" in states:
            state = "aborted"
        elif states & {"pending", "materials"}:
            state = "pending"
        elif not results or "skipped" in states:
            state = "skipped"
        else:
            state = "success"
        statuses[state].append(section)

    return {
        "account_id": account_id,
        "account_user": account_user,
        "status": "已中止" if interrupted else ("部分失败" if failures else "完成"),
        "current_task": current,
        "failure_details": failures,
        **statuses,
    }


def section_label(section, tr):
    """Keep the stored switch and report key stable across display name changes."""
    return tr("单轮制作") if section == AUTO_KEY else tr(section)


def build_summary_lines(task, summary: dict) -> list[str]:
    """Render the completed sections of this one group, including interruptions."""
    tr = task.tr
    status = summary["status"]
    lines = [
        f"{tr(task.name)}{tr('执行情况汇总')} - {datetime.now().strftime('%Y-%m-%d %H:%M:%S')}",
        "=" * 50,
        tr("执行状态: {status}").format(status=tr(status)),
        "",
    ]
    if account := summary["account_user"] or summary["account_id"]:
        lines.extend([f"{tr('账号')}: {account}", ""])
    if current := summary["current_task"]:
        lines.extend([tr("中断时的任务:"), f"  {section_label(current, tr)}", ""])
    if failures := summary["failure_details"]:
        lines.append(tr("失败消息:"))
        for section, message in failures.items():
            lines.append(f"  - {section_label(section, tr)} : {tr(message)}")
        lines.append("")
    elif status == "完成" and not summary["pending"]:
        lines.extend(["✅ " + tr("所有任务执行成功！"), ""])

    sections = (
        ("成功任务:", summary["success"]),
        ("失败任务:", summary["failed"]),
        ("已中止任务:", summary["aborted"]),
        ("跳过任务:", summary["skipped"]),
        ("未处理任务:", summary["pending"]),
    )
    lines.append(
        tr(
            "清单任务总数: {total} | 成功: {success} | 失败: {failed} | 已中止: {aborted} | 跳过: {skipped} | 未处理: {pending}"
        ).format(
            total=sum(len(items) for _, items in sections),
            success=len(summary["success"]),
            failed=len(summary["failed"]),
            aborted=len(summary["aborted"]),
            skipped=len(summary["skipped"]),
            pending=len(summary["pending"]),
        )
    )
    lines.append("")
    for label, items in sections:
        names = ", ".join(section_label(item, tr) for item in items)
        lines.extend([tr(label), f"  {names or tr('无')}", ""])
    return lines


def create_task_summary_report(
    task,
    base_dir: Path,
    summary: dict,
    keep_days: int = DEFAULT_KEEP_DAYS,
) -> Path:
    """把执行汇总写成 txt 并返回文件路径。

    Args:
        task: 提供任务名和翻译的任务实例。
        base_dir: 报告根目录，默认从任务传入 ``user_data/reports``。
        summary: ``summarize_group`` 生成的一组日常结果。
        keep_days: 保留历史文件的天数。

    Returns:
        创建的文件路径。

    Raises:
        RuntimeError: 候选文件名全部冲突，无法创建文件。
    """
    task_name = task.name
    app_name = get_software_name()

    target_dir = Path(base_dir) / app_name / task_name
    target_dir.mkdir(parents=True, exist_ok=True)

    # 清理超过保留天数的旧文件
    cutoff_time = time.time() - (keep_days * 24 * 3600)
    for old_file in target_dir.glob("*.txt"):
        try:
            if old_file.stat().st_mtime < cutoff_time:
                old_file.unlink()
        except Exception:
            pass

    timestamp = datetime.now().strftime("%Y%m%d_%H%M%S")
    base_name = f"{task_name}_{timestamp}.txt"
    content = "\n".join(build_summary_lines(task, summary))

    for candidate_name in iter_summary_candidates(base_name):
        candidate_path = target_dir / candidate_name
        try:
            with candidate_path.open("x", encoding="utf-8", newline="\n") as fp:
                fp.write(content)
            return candidate_path
        except FileExistsError:
            continue

    raise RuntimeError(f"无法创建{task_name}执行情况汇总文件")


def open_local_path_with_default_app(path: Path):
    """用系统默认程序打开本地文件，失败时回退到浏览器。"""
    normalized = Path(path).resolve()
    if os.name == "nt":
        try:
            os.startfile(str(normalized))
            return
        except OSError:
            pass
    webbrowser.open(normalized.as_uri())
