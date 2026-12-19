"""Saved account blocks and read-only resolution of their queue and account references."""

import json
from collections.abc import Iterator, Mapping
from copy import deepcopy
from dataclasses import asdict, dataclass, field, replace
from pathlib import Path

from src.account.context import AccountScope
from src.account.store import is_account_id, read_account_snapshot
from src.core import queue_plans
from src.core.user_data import ACCOUNT_BATCHES_FILE, QUEUE_PLANS_FILE, queue_selection_file
from src.super_queue import store as queue_store
from src.super_queue.model import Plan, digest, new_id, valid_id


@dataclass(frozen=True, slots=True)
class AccountBlock:
    account_id: str
    plan_id: str
    id: str = field(default_factory=new_id)
    enabled: bool = True

    def __post_init__(self):
        if (
            not valid_id(self.id)
            or not valid_id(self.plan_id)
            or not is_account_id(self.account_id)
            or type(self.enabled) is not bool
        ):
            raise ValueError("Invalid account block")

    @classmethod
    def parse(cls, raw):
        # Preserve saved block identities, but never let a retired flag bypass account settings.
        if not isinstance(raw, dict) or raw.keys() - {"use_overrides"} != {"id", "account_id", "plan_id", "enabled"}:
            raise ValueError("Invalid account block fields")
        return cls(raw["account_id"], raw["plan_id"], id=raw["id"], enabled=raw["enabled"])

    def copy_row(self, *, account_id: str | None = None):
        return replace(self, id=new_id(), account_id=self.account_id if account_id is None else account_id)


@dataclass(frozen=True, slots=True)
class AccountBatch:
    name: str
    blocks: tuple[AccountBlock, ...]
    id: str = field(default_factory=new_id)
    version: int = 1

    def __post_init__(self):
        if (
            type(self.version) is not int
            or self.version != 1
            or not valid_id(self.id)
            or not isinstance(self.name, str)
            or not self.name
            or self.name.strip() != self.name
            or not isinstance(self.blocks, tuple)
            or not all(isinstance(block, AccountBlock) for block in self.blocks)
        ):
            raise ValueError("Invalid account batch")
        seen = set()
        for index, block in enumerate(self.blocks, 1):
            if block.id in seen:
                raise ValueError(f"Duplicate account block ID at #{index}")
            seen.add(block.id)

    @classmethod
    def parse(cls, raw):
        if (
            not isinstance(raw, dict)
            or raw.keys() != {"version", "id", "name", "blocks"}
            or not isinstance(raw["blocks"], (list, tuple))
        ):
            raise ValueError("Invalid account batch fields")
        blocks = []
        for index, row in enumerate(raw["blocks"], 1):
            try:
                blocks.append(AccountBlock.parse(row))
            except ValueError as exc:
                raise ValueError(f"Invalid account block at #{index}") from exc
        return cls(raw["name"], tuple(blocks), raw["id"], raw["version"])


@dataclass(frozen=True, slots=True)
class PreparedBlock:
    block: AccountBlock
    plan: Plan = field(repr=False)
    username: str = field(repr=False)
    plan_name: str = field(repr=False)
    scope: AccountScope = field(repr=False)


@dataclass(frozen=True, slots=True)
class PreparedBatch:
    batch: AccountBatch = field(repr=False)
    blocks: tuple[PreparedBlock, ...]
    revision: str


@dataclass(frozen=True, slots=True)
class BatchIssue:
    block_id: str
    index: int
    reason: str


class BatchValidationError(ValueError):
    def __init__(self, issues: tuple[BatchIssue, ...]):
        self.issues = issues
        super().__init__("\n".join(f"#{item.index} {item.reason}" if item.index else item.reason for item in issues))


@dataclass(frozen=True, slots=True)
class BatchPreview:
    blocks: tuple[PreparedBlock, ...]
    issues: tuple[BatchIssue, ...]
    revision: str


def batch_revision(batch: AccountBatch) -> str:
    """Optimistic edit version. A launch additionally checks the resolved sources."""
    return digest(asdict(batch))


def _plans(
    plans_path: Path,
    wanted: set[str],
    drafts: Mapping[str, tuple[str, Plan]] | None,
) -> tuple[dict[str, tuple[str, Plan, str]], dict[str, str]]:
    # Index before parsing. One malformed duplicate must not make its sibling a unique reference.
    plans: dict[str, tuple[str, Plan, str]] = {}
    errors: dict[str, str] = {}
    duplicates = set()
    for name, raw in queue_plans.read_plans(plans_path).items():
        if not isinstance(raw, dict) or not isinstance(uid := raw.get("id"), str) or uid not in wanted:
            continue
        if uid in plans or uid in errors:
            duplicates.add(uid)
            plans.pop(uid, None)
            errors[uid] = "方案 ID 重复。"
            continue
        try:
            plan = Plan.parse(raw)
            revision = queue_store.plan_revision(plan)  # Reject NaN and Infinity before accepting a snapshot.
        except (KeyError, TypeError, ValueError, OverflowError, RecursionError):
            errors[uid] = "方案格式或成员依赖无效。"
            continue
        plans[uid] = name, plan, revision
    for uid, (name, plan) in (drafts or {}).items():
        if uid != plan.id:
            raise ValueError("Mismatched draft plan ID")
        if uid in wanted and uid not in duplicates:
            errors.pop(uid, None)
            plans[uid] = name, plan, queue_store.plan_revision(plan)
    return plans, errors


def preview_batch(
    batch: AccountBatch,
    *,
    plans_path: Path | None = None,
    accounts_path: Path | None = None,
    drafts: Mapping[str, tuple[str, Plan]] | None = None,
) -> BatchPreview:
    """Resolve one read-only snapshot, retaining editable rows and all errors, including disabled rows."""
    if not batch.blocks:
        return BatchPreview((), (BatchIssue("", 0, "请添加账号块。"),), batch_revision(batch))
    accounts = read_account_snapshot(accounts_path)
    plans, errors = _plans(plans_path or QUEUE_PLANS_FILE, {row.plan_id for row in batch.blocks}, drafts)
    prepared = []
    issues = []
    sources = []
    for index, block in enumerate(batch.blocks, 1):
        try:
            scope = AccountScope.from_snapshot(block.account_id, accounts)
        except ValueError:
            scope = None
            issues.append(BatchIssue(block.id, index, "账号未登记或标识不唯一。"))
        ref = plans.get(block.plan_id)
        if ref is None:
            issues.append(BatchIssue(block.id, index, errors.get(block.plan_id, "找不到引用的方案。")))
        if block.enabled:
            settings = accounts["accounts"].get(block.account_id)
            sources.append((ref[2] if ref else None, scope.username if scope else None, settings))
        if ref is not None and scope is not None:
            name, plan, _ = ref
            prepared.append(PreparedBlock(block, deepcopy(plan), scope.username, name, scope))
    return BatchPreview(tuple(prepared), tuple(issues), digest([batch_revision(batch), sources]))


def prepare_batch(
    batch: AccountBatch,
    *,
    plans_path: Path | None = None,
    accounts_path: Path | None = None,
    block_id: str | None = None,
) -> PreparedBatch:
    """Validate all requested blocks before input, preserving full launch revision for single-block requests."""
    selected = {block.id for block in batch.blocks if block.enabled and (block_id is None or block.id == block_id)}
    if not selected:
        reason = "所选账号块不存在或已禁用。" if block_id is not None else "请至少启用一个账号块。"
        raise BatchValidationError((BatchIssue("", 0, reason),))
    preview = preview_batch(batch, plans_path=plans_path, accounts_path=accounts_path)
    if issues := tuple(issue for issue in preview.issues if issue.block_id in selected):
        raise BatchValidationError(issues)
    return PreparedBatch(batch, tuple(row for row in preview.blocks if row.block.id in selected), preview.revision)


def _unique_fields(pairs):
    result = dict(pairs)
    if len(result) != len(pairs):
        raise ValueError("Duplicate account batch field")
    return result


def _read(path: Path) -> dict[str, AccountBatch]:
    try:
        raw = json.loads(path.read_bytes(), object_pairs_hook=_unique_fields)
    except FileNotFoundError:
        return {}
    if not isinstance(raw, dict):
        raise ValueError("Invalid account batches")
    batches = {uid: AccountBatch.parse(row) for uid, row in raw.items()}
    names = {row.name for row in batches.values()}
    if any(uid != row.id for uid, row in batches.items()) or len(names) != len(batches):
        raise ValueError("Conflicting account batches")
    return batches


def _write(path: Path, batches: dict[str, AccountBatch]):
    from src.workshop.store import atomic_write

    raw = {uid: asdict(batch) for uid, batch in batches.items()}
    atomic_write(path, json.dumps(raw, ensure_ascii=False, separators=(",", ":"), allow_nan=False).encode())


def saved_batches(path: Path | None = None) -> Iterator[AccountBatch]:
    yield from _read(path or ACCOUNT_BATCHES_FILE).values()


def load_batch(batch_id: str, path: Path | None = None) -> AccountBatch:
    return _read(path or ACCOUNT_BATCHES_FILE)[batch_id]


def plan_references(plan_id: str, path: Path | None = None) -> Iterator[tuple[AccountBatch, AccountBlock]]:
    for batch in saved_batches(path):
        for block in batch.blocks:
            if block.plan_id == plan_id:
                yield batch, block


def save_batch(
    batch: AccountBatch,
    *,
    expected_revision: str | None = None,
    path: Path | None = None,
    plans_path: Path | None = None,
    accounts_path: Path | None = None,
) -> bool:
    target = path or ACCOUNT_BATCHES_FILE
    with queue_plans.write_lock(target):
        batches = _read(target)
        current = batches.get(batch.id)
        if (batch_revision(current) if current else None) != expected_revision:
            return False
        if any(row.id != batch.id and row.name == batch.name for row in batches.values()):
            return False
        preview = preview_batch(batch, plans_path=plans_path, accounts_path=accounts_path)
        if preview.issues:
            raise BatchValidationError(preview.issues)
        batches[batch.id] = batch
        _write(target, batches)
        return True


def delete_batch(batch_id: str, *, expected_revision: str, path: Path | None = None) -> bool:
    target = path or ACCOUNT_BATCHES_FILE
    with queue_plans.write_lock(target):
        batches = _read(target)
        current = batches.get(batch_id)
        if not current or batch_revision(current) != expected_revision:
            return False
        del batches[batch_id]
        _write(target, batches)
        return True


def _check_selection(batch_id: str, block_id: str):
    if (batch_id != "" and not valid_id(batch_id)) or (block_id != "" and (not batch_id or not valid_id(block_id))):
        raise ValueError("Invalid account batch selection")


def select_batch(batch_id: str, path: Path | None = None, *, block_id: str = ""):
    from src.workshop.store import atomic_write

    _check_selection(batch_id, block_id)
    target = path or ACCOUNT_BATCHES_FILE
    with queue_plans.write_lock(target):
        if batch_id:
            batch = load_batch(batch_id, target)
            if block_id and not any(block.id == block_id for block in batch.blocks):
                raise ValueError("Unknown account block")
        atomic_write(queue_selection_file(target), json.dumps({"batch": batch_id, "block": block_id}).encode())


def _selected(path: Path | None) -> tuple[str, str]:
    target = path or ACCOUNT_BATCHES_FILE
    try:
        raw = json.loads(queue_selection_file(target).read_bytes(), object_pairs_hook=_unique_fields)
    except FileNotFoundError:
        return "", ""
    if not isinstance(raw, dict) or raw.keys() != {"batch", "block"}:
        raise ValueError("Invalid account batch selection")
    uid, block_id = raw["batch"], raw["block"]
    _check_selection(uid, block_id)
    batch = _read(target).get(uid)
    if batch is None:
        return "", ""
    return uid, block_id if any(block.id == block_id for block in batch.blocks) else ""


def selected_batch(path: Path | None = None) -> str:
    return _selected(path)[0]


def selected_block(path: Path | None = None) -> str:
    return _selected(path)[1]
