"""由本项目功能自行持久化的数据路径，均相对于安装目录。"""

from pathlib import Path

USER_DATA = Path("user_data")
CHAR_DIR = USER_DATA / "char"
COMBAT_DIR = USER_DATA / "combat"
ROUTE_DIR = USER_DATA / "route"
PATROL_DIR = USER_DATA / "patrol"
WORKSHOP_DIR = USER_DATA / "workshop"
ROUTE_META_NAME = "meta.py"
LEGACY_CHAR_DIR = USER_DATA / "chara"
ACCOUNT_OVERRIDES_FILE = USER_DATA / "configs" / "account_scoped_overrides.json"
KEY_MAPPING_FILE = USER_DATA / "configs" / "key_mapping.json"
ROUTE_PLANS_FILE = USER_DATA / "configs" / "route_plans.json"
PATROL_PLANS_FILE = USER_DATA / "configs" / "patrol_plans.json"
PRODUCTION_PLANS_FILE = USER_DATA / "configs" / "production_plans.json"
PRODUCTION_PROGRESS_DIR = USER_DATA / "configs" / "production_progress"
QUEUE_PLANS_FILE = USER_DATA / "configs" / "super_queue_plans.json"
QUEUE_PLANS_V2_FILE = QUEUE_PLANS_FILE.with_name("super_queue_plans.v2.json")
QUEUE_TIMING_FILE = USER_DATA / "super_queue" / "timing.json"
SHINY_HOLDS_FILE = QUEUE_TIMING_FILE.with_name("shiny_holds.json")
HOME_TERMINAL_FILE = USER_DATA / "home" / "terminal.json"
REPORTS_DIR = USER_DATA / "reports"


def queue_selection_file(plans: Path) -> Path:
    return plans.with_suffix(".selected.json")
