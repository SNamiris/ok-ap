"""Read the selected field interaction for both automatic and route gathering."""

import re
import unicodedata
from collections.abc import Mapping

from ok import Box

from src.data.feature_list import FeatureList

COLLECTION_ICONS = (
    ("拾取", FeatureList.interact_collect),
    ("挖矿", FeatureList.interact_mining),
    ("砍树", FeatureList.interact_logging),
)


def _row_icon(task, frame, key, rules=None):
    scale = frame.shape[0] / 1080
    x, y = key.center()
    icon_box = Box(x + 57 * scale, y - 22 * scale, 45 * scale, 44 * scale)
    for option, feature in COLLECTION_ICONS:
        if (rules is not None and option not in rules) or not task.feature_exists(feature):
            continue
        icon = task.find_one(feature, box=icon_box, frame=frame, use_gray_scale=feature != FeatureList.interact_collect)
        if icon is not None:
            return option
    return None


def interaction_keys(task, frame, *, threshold=0.8, faint_threshold=None) -> list[Box]:
    """F moves with the selection. Two matches mean the row is ambiguous."""
    if frame is None or not task.feature_exists(FeatureList.interact_collect_key):
        return []
    scale = frame.shape[0] / 1080
    keys = task.find_feature(
        FeatureList.interact_collect_key,
        box=Box(1075 * scale, 545 * scale, 35 * scale, 335 * scale),
        frame=frame,
        threshold=threshold if faint_threshold is None else faint_threshold,
        use_gray_scale=True,
        limit=2 if faint_threshold is None else 0,
    )
    if faint_threshold is None:
        return keys
    # A white ore outline can cross F. Accept a faint glyph only in its fixed
    # column with an independent icon match on that row, before counting rows.
    return [
        key
        for key in keys
        if key.confidence >= threshold
        or (abs(key.center()[0] / scale - 1093) <= 3 and _row_icon(task, frame, key) is not None)
    ]


def selected_collection(
    task,
    frame,
    keys: list[Box],
    rules: Mapping[str, tuple[re.Pattern, ...] | None] | None = None,
) -> tuple[str, str] | None:
    """Return the selected category and name. Only read text when filtering a row."""
    if len(keys) != 1:
        return None
    option = _row_icon(task, frame, keys[0], rules)
    if option is None:
        return None
    patterns = () if rules is None else rules[option]
    if patterns is None:
        return None
    if option == "拾取":
        # Shops and other non-resource interactions share the pickup icon.
        labels = task.lang.resource_gathering
        built_in = labels.matchers_for_all_locales("blocked_label") if rules is None else [labels.blocked_label]
        if not built_in or None in built_in:
            return None
        patterns = (*built_in, *patterns)
    if not patterns:
        return option, ""
    scale = frame.shape[0] / 1080
    x, y = keys[0].center()
    name_box = Box(x + 104 * scale, y - 20 * scale, 285 * scale, 40 * scale)
    names = task.ocr(box=name_box, frame=frame, threshold=0.25, target_height=2160)
    if len(names) != 1 or names[0].confidence < 0.80:
        return None
    name = unicodedata.normalize("NFKC", names[0].name).strip()
    compact = "".join(name.split())
    if not name or any(re.search(pattern, name) or re.search(pattern, compact) for pattern in patterns):
        return None
    return option, name
