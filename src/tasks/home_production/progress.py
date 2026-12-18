"""Persist fixed targets and protect unconfirmed starts across production entry points."""

import hashlib
import json
from dataclasses import asdict, dataclass, field
from uuid import uuid4

from src.core import queue_plans
from src.core.user_data import PRODUCTION_PROGRESS_DIR
from src.home.reading import HomeReadError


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
            raise HomeReadError(self.tr("上次开工结果待核对，请检查游戏后重置此队列进度。"))
        counts = record.get("counts")
        if not isinstance(counts, list) or len(counts) != len(self.entries):
            raise HomeReadError(self.tr("生产进度无效，请检查后重置。"))
        for entry, count in zip(self.entries, counts, strict=True):
            if type(count) is not int or not 0 <= count <= entry.quantity:
                raise HomeReadError(self.tr("生产进度无效，请检查后重置。"))
            entry.scheduled = count

    def save(self, pending=None, *, start=None):
        record = {"counts": [entry.scheduled for entry in self.entries], "pending": pending}
        if start is not None:
            # Keep the original pending pair for existing readers. The progress
            # label used in the filename is not necessarily the login account.
            record["start"] = asdict(start)
        queue_plans.save_plan(self.path, "progress", record, overwrite=True)

    def clear(self):
        self.path.unlink(missing_ok=True)


def _owner_key(account: str) -> str:
    return hashlib.sha256(account.encode("utf-8")).hexdigest()


@dataclass(frozen=True, slots=True)
class PendingStart:
    """A single click on a known idle slot, without claiming any units were produced."""

    account: str
    building: str
    number: int | None
    product: str
    quality: str
    index: int
    quantity: int | None
    token: str = field(default_factory=lambda: uuid4().hex)

    def __post_init__(self):
        if (
            not isinstance(self.account, str)
            or not isinstance(self.building, str)
            or not self.building
            or (self.number is not None and (type(self.number) is not int or self.number < 1))
            or not isinstance(self.product, str)
            or not self.product
            or self.quality not in ("high", "low")
            or type(self.index) is not int
            or not 0 <= self.index < 4
            or (self.quantity is not None and (type(self.quantity) is not int or self.quantity < 1))
            or not isinstance(self.token, str)
            or not self.token.isalnum()
        ):
            raise ValueError("Invalid pending start")

    @property
    def path(self):
        return PRODUCTION_PROGRESS_DIR / "pending" / f"{_owner_key(self.account)}_{self.token}.json"

    def clear(self):
        # The token is unique per click. A delayed acknowledgement cannot clear
        # a second attempt on the same station and slot.
        self.path.unlink(missing_ok=True)


def pending_starts(account: str | None = None):
    """Read one account for scheduling or all accounts for the manual review dialog."""
    prefix = f"{_owner_key(account)}_" if account is not None else ""
    pending = []
    for path in sorted((PRODUCTION_PROGRESS_DIR / "pending").glob(f"{prefix}*.json")):
        data = queue_plans.read_plans(path)
        if not data and not path.exists():
            continue  # Confirmed between the directory listing and the read.
        try:
            record = PendingStart(**data["start"])
            if record.path != path:
                raise ValueError("Invalid pending start identity")
        except (AttributeError, KeyError, TypeError) as exc:
            raise ValueError("Invalid pending start") from exc
        pending.append(record)
    return pending


def pending_targets(account: str):
    """Read unresolved fixed-target clicks at business boundaries, never on each frame.

    Old files contain no owner, building or slot. Preserve them verbatim and
    report their possible product for every account until the original reset.
    """
    for path in PRODUCTION_PROGRESS_DIR.glob("*.json"):
        if len(path.stem) != 64 or any(c not in "0123456789abcdef" for c in path.stem):
            continue
        record = queue_plans.read_plans(path).get("progress")
        if record is None:
            continue
        if not isinstance(record, dict):
            raise ValueError("Invalid production progress")
        pending = record.get("pending")
        if pending is None:
            continue
        if "start" in record:
            try:
                start = PendingStart(**record["start"])
            except TypeError as exc:
                raise ValueError("Invalid pending start") from exc
            if pending != [start.product, start.quantity]:
                raise ValueError("Pending product changed")
            if start.account == account:
                yield start.building, start.product
        else:
            product = pending[0] if isinstance(pending, list) and pending else None
            yield None, product if isinstance(product, str) else None


class StartGuard:
    """Non-target visits retain only unconfirmed clicks, never a completed pass."""

    def __init__(self, account: str):
        self.account = account
        self.pending: PendingStart | None = None

    def reserve(self, station, entry, index, quantity):
        if self.pending:
            raise HomeReadError("A previous production click is still pending")
        record = PendingStart(
            self.account, station.building, station.number, entry.product, entry.quality, index, quantity
        )
        if not queue_plans.save_plan(record.path, "start", asdict(record)):
            raise HomeReadError("Could not reserve a production slot")
        self.pending = record

    def confirm(self, station, entry, index):
        record = self.pending
        if record is None:
            return
        if (record.building, record.number, record.product, record.index) != (
            station.building,
            station.number,
            entry.product,
            index,
        ):
            raise HomeReadError("Production slot changed before confirmation")
        record.clear()
        self.pending = None
