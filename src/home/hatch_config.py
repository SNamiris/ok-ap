"""Settings shared by the hatch task, saved queue members and config migration."""

from dataclasses import replace

from src.account.context import coerce_value

MODE = "孵化模式"
STRATEGY = "选蛋策略"
SPECIAL = "允许特殊标志蛋"
COLLECT = "仅领取"
REFILL = "领取并补蛋"
FILTERED = "按条件筛选"
ORDERED = "按列表顺序"
DEFAULTS = {MODE: COLLECT, STRATEGY: FILTERED, SPECIAL: False}

HOME_KEYS = {"孵化": "自动孵化", "自动孵化桩": "自动孵化"}
HATCH_KEYS = {"孵化带特殊标志的蛋": SPECIAL}
HATCH_TASK = "src.tasks.onetime.home_hatch_task.HomeHatchTask"
OLD_INCUBATE_TASK = "src.tasks.onetime.home_incubate_task.HomeIncubateTask"


def legacy_mode(home):
    """Preserve the priority of the old, possibly simultaneous switches."""
    if coerce_value(False, home.get("孵蛋")) is True:
        return {MODE: REFILL, STRATEGY: FILTERED}
    if coerce_value(False, home.get("自动孵蛋")) is True:
        return {MODE: REFILL, STRATEGY: ORDERED}
    return {MODE: COLLECT, STRATEGY: FILTERED}


def hatch_overrides(home, incubate, *, base_home=None):
    """Only migrate settings explicitly owned by this account or config file."""
    result = {}
    if "孵蛋" in home or "自动孵蛋" in home:
        result.update(legacy_mode({**(base_home or {}), **home}))
    for old, new in HATCH_KEYS.items():
        if old in incubate:
            result[new] = coerce_value(False, incubate[old]) is True
    return result


def validate_settings(settings):
    if (
        settings.get(MODE, COLLECT) not in (COLLECT, REFILL)
        or settings.get(STRATEGY, FILTERED) not in (FILTERED, ORDERED)
        or type(settings.get(SPECIAL, False)) is not bool
    ):
        raise ValueError("孵化设置无效，请重新选择。")


def is_hatch(row):
    return (row.kind == "daily_step" and row.target in ("hatch", "incubate")) or (
        row.kind == "task" and row.target in (HATCH_TASK, OLD_INCUBATE_TASK)
    )


def hatch_step(row):
    """Normalize legacy rows in memory, after timing has been keyed by the saved row."""
    if row.kind == "task" and row.target in (HATCH_TASK, OLD_INCUBATE_TASK):
        options = {}
        settings = row.options.copy()
        refill = row.target == OLD_INCUBATE_TASK
    elif row.kind == "daily_step" and row.target in ("hatch", "incubate"):
        options = row.options.copy()
        # Pre-unification hatch rows claimed only. New rows supply settings,
        # including an empty dict when the task's account settings should apply.
        settings = options.pop("settings", {MODE: COLLECT})
        if not isinstance(settings, dict):
            raise ValueError("孵化设置无效，请重新选择。")
        settings = settings.copy()
        refill = row.target == "incubate"
    else:
        return row
    if refill:
        selective = options.pop("selective", False)
        if type(selective) is not bool:
            raise ValueError("孵化设置无效，请重新选择。")
        settings.update({MODE: REFILL, STRATEGY: FILTERED if selective else ORDERED})
    for old, new in HATCH_KEYS.items():
        if old in settings:
            settings.setdefault(new, settings.pop(old))
    validate_settings(settings)
    return replace(row, kind="daily_step", target="hatch", options={**options, "settings": settings})
