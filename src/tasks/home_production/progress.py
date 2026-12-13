"""Persist only fixed targets. Journal a pending click before sending game input."""

import hashlib
import json

from src.core import queue_plans
from src.core.user_data import PRODUCTION_PROGRESS_DIR
from src.tasks.home_orders.interface import OrderReadError


class ProductionProgress:
    def __init__(self, entries, account, tr):
        self.entries = entries
        self.tr = tr
        identity = [account, [entry.selection for entry in entries]]
        key = hashlib.sha256(json.dumps(identity, ensure_ascii=False).encode()).hexdigest()
        self.path = PRODUCTION_PROGRESS_DIR / f"{key}.json"

    def restore(self):
        record = queue_plans.read_plans(self.path).get("progress")
        if record is None:
            return
        if not isinstance(record, dict) or record.get("pending") is not None:
            raise OrderReadError(self.tr("上次开工结果待核对，请检查游戏后重置此队列进度。"))
        counts = record.get("counts")
        if not isinstance(counts, list) or len(counts) != len(self.entries):
            raise OrderReadError(self.tr("生产进度无效，请检查后重置。"))
        for entry, count in zip(self.entries, counts, strict=True):
            if type(count) is not int or not 0 <= count <= entry.quantity:
                raise OrderReadError(self.tr("生产进度无效，请检查后重置。"))
            entry.scheduled = count

    def save(self, pending=None):
        record = {"counts": [entry.scheduled for entry in self.entries], "pending": pending}
        queue_plans.save_plan(self.path, "progress", record, overwrite=True)

    def clear(self):
        self.path.unlink(missing_ok=True)
