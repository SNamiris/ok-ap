import re
from collections.abc import Mapping
from enum import Enum
from pathlib import Path

import json5

from ._lang_typed import _LangAccessorTyped

# ============================================================
# Locale activation config
# 将 locale 键值设为 True 即可启用该语言，
# 后续激活只需将对应语言改为 True。
# ============================================================
ACTIVE_LOCALES_CONFIG: dict[str, bool] = {
    "zh_CN": True,
    "zh_TW": True,
    "en_US": True,
    "ja_JP": True,
    "ko_KR": True,
    "es_ES": True,
}


def _discover_supported_locales() -> tuple[str, ...]:
    return tuple(locale for locale, active in ACTIVE_LOCALES_CONFIG.items() if active)


SUPPORTED_LOCALES = _discover_supported_locales()
LocaleCode = Enum("LocaleCode", {name: name for name in SUPPORTED_LOCALES}, type=str)


def get_supported_locales() -> tuple[str, ...]:
    return SUPPORTED_LOCALES


def _normalize_locale(locale: str | Enum | None) -> str:
    if not locale:
        return "zh_CN"
    if isinstance(locale, Enum):
        locale = locale.value
    locale = str(locale).replace("-", "_")
    if locale in SUPPORTED_LOCALES:
        return locale

    lowered = locale.lower()
    for supported in SUPPORTED_LOCALES:
        if supported.lower() == lowered:
            return supported

    parts = locale.split("_")
    if len(parts) == 2:
        candidate = parts[0].lower() + "_" + parts[1].upper()
        for supported in SUPPORTED_LOCALES:
            if supported.lower() == candidate.lower():
                return supported
    return "zh_CN"


type LangValue = str | re.Pattern[str] | list[object] | LangNode | None


def _parse_lang_value(v: object) -> object:
    """统一解析语言节点（核心逻辑抽取）"""
    if not isinstance(v, dict):
        return v

    string_val = v.get("string")
    if string_val is not None:
        return string_val
    pattern_val = v.get("pattern")
    if pattern_val is not None:
        if not isinstance(pattern_val, str):
            return None
        try:
            return re.compile(pattern_val)
        except Exception:
            return None
    terms_val = v.get("terms")
    if terms_val is not None:
        return terms_val

    return LangNode(v)


class LangNode:
    def __init__(self, data: Mapping[str, object] | None):
        self._data: dict[str, object] = dict(data) if data else {}

    def __getattr__(self, item: str) -> object:
        v = self._data.get(item)
        return _parse_lang_value(v)

    def as_matcher(self) -> LangValue:
        """转为 matcher"""
        return build_matcher(self)

    def __str__(self) -> str:
        m = self.as_matcher()
        if m is None:
            return f"<LangNode {self._data}>"
        if isinstance(m, str):
            return m
        if isinstance(m, re.Pattern):
            return m.pattern
        return str(m)

    def __repr__(self) -> str:
        return self.__str__()

    @property
    def string(self) -> str | None:
        val = self._data.get("string")
        return val if isinstance(val, str) else None

    @property
    def pattern(self) -> str | None:
        val = self._data.get("pattern")
        return val if isinstance(val, str) else None

    @property
    def terms(self) -> list[object] | None:
        val = self._data.get("terms")
        return val if isinstance(val, list) else None


class LangModule:
    def __init__(
        self,
        data: Mapping[str, object],
        translations: Mapping[str, Mapping[str, object]] | None = None,
    ):
        self._data: dict[str, object] = dict(data) if data else {}
        self._translations: dict[str, Mapping[str, object]] = dict(translations) if translations else {}

    def __getattr__(self, item: str) -> object:
        v = self._data.get(item)
        return _parse_lang_value(v)

    def get(self, item: str, fallback: object = None) -> object:
        """安全读取"""
        v = self._data.get(item)
        if isinstance(v, dict):
            # 严格保持原始行为：dict 时走 build_matcher(LangNode(v))
            return build_matcher(LangNode(v))
        if v is None:
            return fallback
        return v

    def matchers_for_all_locales(self, item: str) -> list[str | re.Pattern[str]]:
        """游戏和脚本语言可以不同，跨区服识别时取同一条目的所有已收录文本。"""
        translations = self._translations.get(item, {})
        matches: list[str | re.Pattern[str]] = []
        for locale in SUPPORTED_LOCALES:
            value = build_matcher(translations.get(locale))
            if isinstance(value, (str, re.Pattern)) and value and value not in matches:
                matches.append(value)
        return matches


class LangAccessor(_LangAccessorTyped):
    def __init__(self, locale: str | None = None):
        self.locale = _normalize_locale(locale)
        self._cache: dict[str, LangModule] = {}
        self._repo_root = Path(__file__).resolve().parents[3]

    def __getattr__(self, module_name: str) -> LangModule:
        if module_name in self._cache:
            return self._cache[module_name]

        mod = self._load_module(module_name)
        self._cache[module_name] = mod
        return mod

    def _load_module(self, module_name: str) -> LangModule:
        lang_root = self._repo_root / "assets" / "lang"
        unified_path = lang_root / f"{module_name}.json"

        if not unified_path.exists():
            return LangModule({})

        try:
            with unified_path.open(encoding="utf-8") as source:
                raw_data = json5.load(source)
        except Exception:
            return LangModule({})

        # 确定当前 locale 及其 fallback
        primary_locale = self.locale
        fallback_locale = "zh_TW" if self.locale == "zh_TW" else "zh_CN"

        result = {}
        for key, locale_dict in raw_data.items():
            if not isinstance(locale_dict, dict):
                continue
            # 优先使用当前 locale，其次 fallback locale，最后第一个可用 locale
            value = locale_dict.get(primary_locale)
            if value is None:
                value = locale_dict.get(fallback_locale)
            if value is None:
                for _loc, v in locale_dict.items():
                    value = v
                    break
            if value is not None:
                result[key] = value

        return LangModule(result, raw_data)


def build_matcher(node: object) -> LangValue:
    """构建 matcher，保持与原始一致"""
    if node is None:
        return None

    if isinstance(node, LangNode):
        # 优先使用 properties
        if node.pattern:
            try:
                return re.compile(node.pattern)
            except Exception:
                return None
        if node.string:
            return node.string
        if node.terms:
            return node.terms
        return node  # 返回 LangNode 本身作为 fallback

    if isinstance(node, dict):
        pattern = node.get("pattern")
        if isinstance(pattern, str) and pattern:
            try:
                return re.compile(pattern)
            except Exception:
                return None
        string = node.get("string")
        if isinstance(string, str) and string:
            return string
        terms = node.get("terms")
        if isinstance(terms, list) and terms:
            return terms

    if isinstance(node, str):
        return node

    return None


def _locale_from_obj(obj: object) -> str | None:
    """从执行器/对象中提取 locale 字符串，提取失败时返回 None。"""
    executor = getattr(obj, "executor", None)
    locale_obj = getattr(executor, "locale", None) if executor is not None else getattr(obj, "locale", None)
    if locale_obj is None:
        return None
    if isinstance(locale_obj, Enum):
        return str(locale_obj.value)
    name_attr = getattr(locale_obj, "name", None)
    if name_attr is not None:
        value = name_attr() if callable(name_attr) else name_attr
        if value:
            return str(value)
    return str(locale_obj)


def get_lang_accessor(obj_or_locale: object = None) -> LangAccessor:
    locale = None
    if isinstance(obj_or_locale, str):
        locale = obj_or_locale
    elif obj_or_locale is not None:
        try:
            locale = _locale_from_obj(obj_or_locale)
        except Exception:
            locale = None

    return LangAccessor(locale)


def _resolve_module_value(data: Mapping[str, object], item: str, fallback: object) -> object:
    """从语言模块数据中解析单个键值，dict 节点走 build_matcher 转换。"""
    value = data.get(item)
    if value is None:
        return fallback
    if isinstance(value, dict):
        localized = build_matcher(LangNode(value))
        return fallback if localized is None else localized
    return value


def get_lang_module_value(
    lang_accessor: object,
    module_name: str,
    item: str,
    fallback: object = None,
) -> object:
    """Read a localized value from self.lang.<module_name> with fallback.

    The returned value keeps the existing semantics of LangModule/LangNode:
    - dict nodes are converted through build_matcher(LangNode(...))
    - missing values fall back to the provided fallback
    - non-dict values are returned as-is
    """
    if lang_accessor is None:
        return fallback

    try:
        module = getattr(lang_accessor, module_name)
        data = getattr(module, "_data", {})
        if not isinstance(data, dict):
            return fallback
        return _resolve_module_value(data, item, fallback)
    except Exception:
        return fallback


__all__ = [
    "ACTIVE_LOCALES_CONFIG",
    "SUPPORTED_LOCALES",
    "LangAccessor",
    "LangModule",
    "LangNode",
    "LocaleCode",
    "build_matcher",
    "get_lang_accessor",
    "get_lang_module_value",
    "get_supported_locales",
]
