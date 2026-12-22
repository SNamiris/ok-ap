"""维护 UI 翻译源 i18n_src/*.json 和运行时 i18n/<locale>/LC_MESSAGES/ok.mo。

    uv run --locked python tools/i18n.py scan --task src/tasks/onetime/daily_task.py --missing
    uv run --locked python tools/i18n.py format
    uv run --locked python tools/i18n.py check --strict-format
    uv run --locked python tools/i18n.py compile --strict-format
    uv run --locked python tools/i18n.py repair --apply --local-only

OCR 匹配文本由 assets/lang/ 管理，游戏表中的名称和样本由 tools/sync_game_text.py 同步。
"""

from __future__ import annotations

import argparse
import ast
import re
import sys
from concurrent.futures import ThreadPoolExecutor, as_completed
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from src.core.i18n import (  # noqa: E402
    GAME_TEXT_MODULE,
    I18N_OUT_DIR,
    I18N_SRC_DIR,
    compile_all,
    format_sources,
    load_catalogs,
    load_sources,
    placeholders,
    update_source_entries,
)

TASK_STRING_ATTRS = {"name", "description"}
CONFIG_TYPE_META = {
    "type",
    "options",
    "buttons",
    "drop_down",
    "multi_selection",
    "global",
    "text_edit",
    "button",
}


class TaskStringVisitor(ast.NodeVisitor):
    def __init__(self) -> None:
        self.strings: list[str] = []

    def visit_Assign(self, node: ast.Assign) -> None:
        for target in node.targets:
            self._collect_assignment(target, node.value)
        self.generic_visit(node)

    def visit_AnnAssign(self, node: ast.AnnAssign) -> None:
        if node.value is not None:
            self._collect_assignment(node.target, node.value)
        self.generic_visit(node)

    def visit_Call(self, node: ast.Call) -> None:
        attr = node.func
        if self._is_self_attr_in(attr, {"tr"}) and node.args:
            self._add_string(node.args[0])
        elif isinstance(attr, ast.Attribute) and attr.attr == "update":
            if self._is_self_attr_in(attr.value, {"default_config", "config_description"}):
                for arg in node.args:
                    self._collect_dict_strings(arg)
            elif self._is_self_attr_in(attr.value, {"config_type"}):
                for arg in node.args:
                    self._collect_config_type_strings(arg)
        self.generic_visit(node)

    def _collect_assignment(self, target: ast.expr, value: ast.expr) -> None:
        if self._is_self_attr_in(target, TASK_STRING_ATTRS):
            self._add_string(value)
        elif self._is_self_attr_in(target, {"default_config", "config_description"}):
            self._collect_dict_strings(value)
        elif self._is_self_attr_in(target, {"config_type"}):
            self._collect_config_type_strings(value)

    def _is_self_attr_in(self, node: ast.expr, attrs: set[str]) -> bool:
        return (
            isinstance(node, ast.Attribute)
            and node.attr in attrs
            and isinstance(node.value, ast.Name)
            and node.value.id == "self"
        )

    def _add_string(self, node: ast.expr | None) -> None:
        if isinstance(node, ast.Constant) and isinstance(node.value, str) and node.value.strip():
            self.strings.append(node.value)

    def _collect_dict_strings(self, node: ast.expr) -> None:
        if not isinstance(node, ast.Dict):
            return
        for key, value in zip(node.keys, node.values, strict=False):
            self._add_string(key)
            self._collect_value_strings(value)

    def _collect_value_strings(self, node: ast.expr) -> None:
        self._add_string(node)
        if isinstance(node, (ast.List, ast.Tuple, ast.Set)):
            for item in node.elts:
                self._collect_value_strings(item)
        elif isinstance(node, ast.Dict):
            self._collect_dict_strings(node)

    def _collect_config_type_strings(self, node: ast.expr) -> None:
        if not isinstance(node, ast.Dict):
            return
        for key, value in zip(node.keys, node.values, strict=False):
            self._add_string(key)
            self._collect_config_type_value(value)

    def _collect_config_type_value(self, node: ast.expr) -> None:
        if isinstance(node, ast.Dict):
            for key, value in zip(node.keys, node.values, strict=False):
                if isinstance(key, ast.Constant) and key.value in {"options", "buttons"}:
                    self._collect_value_strings(value)
        elif isinstance(node, (ast.List, ast.Tuple, ast.Set)):
            for item in node.elts:
                self._collect_config_type_value(item)
        elif isinstance(node, ast.Constant) and isinstance(node.value, str) and node.value not in CONFIG_TYPE_META:
            self._add_string(node)


def scan_task(path: str, *, missing_only: bool = False, src_dir: Path = I18N_SRC_DIR) -> None:
    with open(path, encoding="utf-8") as f:
        tree = ast.parse(f.read(), filename=path)
    visitor = TaskStringVisitor()
    visitor.visit(tree)
    existing: set[str] = set()
    if missing_only:
        entries, _, errors = load_sources(src_dir)
        if errors:
            raise ValueError("\n".join(errors))
        existing = set(entries)
    for value in dict.fromkeys(visitor.strings):
        if missing_only and value in existing:
            continue
        print(value)


def compile_i18n(src_dir: Path = I18N_SRC_DIR, out_dir: Path = I18N_OUT_DIR) -> None:
    written = compile_all(src_dir=src_dir, out_dir=out_dir)
    for path in written:
        print(f"compiled -> {path}")


def check_i18n(src_dir: Path = I18N_SRC_DIR, *, strict_format: bool = False) -> None:
    entries, owners, errors = load_sources(src_dir, check_format=strict_format)
    if errors:
        for err in errors:
            print(f"error: {err}")
        raise SystemExit(1)
    files_count = len(set(owners.values()))
    print(f"ok {src_dir} ({files_count} files, {len(entries)} entries)")


def format_i18n(src_dir: Path = I18N_SRC_DIR, *, check_only: bool = False) -> None:
    if check_only:
        check_i18n(src_dir, strict_format=True)
        return
    changed = format_sources(src_dir)
    if changed:
        for path in changed:
            print(f"formatted {path}")
    else:
        print(f"already formatted: {src_dir}")


TARGETS = {"ja_JP": "ja", "ko_KR": "ko"}
HAN_RE = re.compile(r"[\u3400-\u9fff]")


def translation_candidates(
    locale: str,
    catalog: dict[str, str],
    english: dict[str, str],
) -> list[tuple[str, str]]:
    candidates: list[tuple[str, str]] = []
    for msgid, msgstr in catalog.items():
        if not msgid or not HAN_RE.search(msgid):
            continue
        english_text = english.get(msgid, "")
        copied_english = bool(english_text and msgstr == english_text and msgstr != msgid)
        untranslated_source = locale != "ja_JP" and msgstr == msgid
        if copied_english or untranslated_source:
            candidates.append((msgid, msgstr))
    return candidates


def translate_entries(locale: str, entries: list[tuple[str, str]]) -> dict[str, str]:
    if not entries:
        return {}

    try:
        from deep_translator import GoogleTranslator  # ty: ignore[import-not-found]
    except ImportError as exc:
        raise SystemExit(
            "在线修复需要 deep-translator。请用 uv run --locked --with deep-translator 或添加 --local-only。"
        ) from exc

    translator = GoogleTranslator(source="zh-CN", target=TARGETS[locale])
    source_strings = [msgid for msgid, _ in entries]
    translated_strings = translator.translate_batch(source_strings)
    updates: dict[str, str] = {}
    for (msgid, current), translated in zip(entries, translated_strings, strict=True):
        if not translated or not translated.strip() or placeholders(translated) != placeholders(msgid):
            raise ValueError(f"Placeholder mismatch for {locale}: {msgid!r} -> {translated!r}")
        if current != translated:
            updates[msgid] = translated
    return updates


def repair_chinese(
    catalogs: dict[str, dict[str, str]],
    english: dict[str, str],
) -> dict[str, dict[str, str]]:
    from opencc import OpenCC

    to_simplified = OpenCC("t2s")
    to_traditional = OpenCC("s2twp")
    updates: dict[str, dict[str, str]] = {}

    for msgid, msgstr in catalogs["zh_CN"].items():
        if not msgid or not HAN_RE.search(msgid):
            continue
        english_text = english.get(msgid, "")
        replacement = to_simplified.convert(msgstr)
        if english_text and msgstr == english_text and msgstr != msgid:
            replacement = msgid
        if msgstr != replacement:
            updates.setdefault(msgid, {})["zh_CN"] = replacement

    for msgid, msgstr in catalogs["zh_TW"].items():
        if not msgid or not HAN_RE.search(msgid):
            continue
        english_text = english.get(msgid, "")
        if english_text and msgstr == english_text and msgstr != msgid:
            replacement = to_traditional.convert(msgid)
        else:
            replacement = to_traditional.convert(msgstr)
        if msgstr != replacement:
            updates.setdefault(msgid, {})["zh_TW"] = replacement

    return updates


def repair_i18n(src_dir: Path, out_dir: Path, *, apply: bool, local_only: bool) -> None:
    # 游戏表用字须与各服客户端一致，既不做简繁转换，也不送入在线翻译。
    catalogs = load_catalogs(src_dir, exclude_modules=(GAME_TEXT_MODULE,))
    english = catalogs["en_US"]
    updates = repair_chinese(catalogs, english)
    print(f"本地简繁中文修复候选共 {len(updates)} 条")
    candidates = {}
    if not local_only:
        candidates = {locale: translation_candidates(locale, catalogs[locale], english) for locale in TARGETS}
        for locale, entries in candidates.items():
            print(f"{locale} 在线翻译候选共 {len(entries)} 条")
    if not apply:
        return

    if any(candidates.values()):
        with ThreadPoolExecutor(max_workers=len(TARGETS)) as executor:
            futures = {
                executor.submit(translate_entries, locale, entries): locale for locale, entries in candidates.items()
            }
            for future in as_completed(futures):
                locale = futures[future]
                for msgid, translated in future.result().items():
                    updates.setdefault(msgid, {})[locale] = translated

    if updates:
        counts, _ = update_source_entries(updates, create_missing=False, src_dir=src_dir)
        compile_all(src_dir, out_dir)
        print("repaired translations:", counts)
    else:
        print("repaired translations: no changes")


def main(argv: list[str] | None = None) -> None:
    parser = argparse.ArgumentParser(description="维护 UI 翻译源 i18n_src/*.json 和编译产物 ok.mo")
    commands = parser.add_subparsers(dest="command", required=True)

    scan = commands.add_parser("scan", help="扫描任务配置和 self.tr() 中的文案")
    scan.add_argument("--task", required=True, help="待扫描的 Python 文件路径")
    scan.add_argument("--missing", action="store_true", help="仅列出 i18n_src 中尚未收录的字符串")

    fmt = commands.add_parser("format", help="规范化排序、缩进和换行")
    fmt.add_argument("--check", action="store_true", help="仅检查，不修改源文件")

    check = commands.add_parser("check", help="检查源文件语法、重复 msgid、语言键、空译文和格式占位符")
    check.add_argument("--i18n", type=Path, default=None, help=argparse.SUPPRESS)
    compile_cmd = commands.add_parser("compile", help="校验源文件并编译所有语言的 ok.mo")
    for cmd in (check, compile_cmd):
        cmd.add_argument("--strict-format", action="store_true", help="同时检查排序、缩进和 LF 换行")

    repair = commands.add_parser("repair", help="检查疑似语言错用的译文，跳过游戏表名称，默认仅统计候选")
    repair.add_argument("--apply", action="store_true", help="写回并编译，默认使用 Google 翻译修复日文和韩文")
    repair.add_argument("--local-only", action="store_true", help="仅在本地处理简繁中文，不调用在线翻译")

    for cmd in (scan, fmt, check, compile_cmd, repair):
        cmd.add_argument("--src", type=Path, default=I18N_SRC_DIR, help="翻译源目录（默认 i18n_src）")
    for cmd in (compile_cmd, repair):
        cmd.add_argument("--i18n", type=Path, default=I18N_OUT_DIR, help="编译输出目录（默认 i18n）")

    args = parser.parse_args(argv)
    if args.command == "scan":
        scan_task(args.task, missing_only=args.missing, src_dir=args.src)
    elif args.command == "format":
        format_i18n(src_dir=args.src, check_only=args.check)
    elif args.command == "check":
        check_i18n(src_dir=args.src, strict_format=args.strict_format)
    elif args.command == "compile":
        if args.strict_format:
            check_i18n(src_dir=args.src, strict_format=True)
        compile_i18n(src_dir=args.src, out_dir=args.i18n)
    elif args.command == "repair":
        repair_i18n(args.src, args.i18n, apply=args.apply, local_only=args.local_only)


if __name__ == "__main__":
    try:
        main()
    except (OSError, ValueError) as exc:
        raise SystemExit(str(exc)) from None
