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
REPORTS_DIR = USER_DATA / "reports"
