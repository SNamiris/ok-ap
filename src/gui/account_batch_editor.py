"""Edit ordered account references alongside the existing single-plan editor."""

from collections import Counter
from copy import deepcopy
from dataclasses import dataclass, field, replace

from ok.ui.qt.kit.dialogs import Dialog
from ok.ui.qt.kit.inputs import ComboBox
from PySide6.QtCore import QSignalBlocker, Qt
from PySide6.QtWidgets import (
    QAbstractItemView,
    QCheckBox,
    QFormLayout,
    QHBoxLayout,
    QLineEdit,
    QListWidget,
    QListWidgetItem,
    QPlainTextEdit,
    QSizePolicy,
    QVBoxLayout,
    QWidget,
)

from src.account.store import registered_accounts
from src.core.user_data import ACCOUNT_BATCHES_FILE
from src.data.home_replenishment import INTERVAL_KEY
from src.super_queue.model import Plan, new_id
from src.super_queue.store import plan_names, saved_plans
from src.tasks import account_batch_store as store
from src.tasks.account_session import QueueEnvironment
from src.tasks.daily.queue_adapter import daily_step_task
from src.tasks.queue_members import registered


@dataclass
class PlanDraft:
    """All blocks sharing a plan see one draft. The single-account tab keeps its own copy."""

    name: str = ""
    plan: Plan = field(default_factory=Plan)
    original: Plan | None = None

    @property
    def changed(self):
        return self.original != self.plan


class AccountBatchEditor(QWidget):
    def __init__(self, page, path, accounts_path):
        super().__init__()
        self.page = page
        self.path = path or page.plans.with_name(ACCOUNT_BATCHES_FILE.name)
        self.accounts_path = accounts_path
        self.accounts = {}
        self.drafts: dict[str, PlanDraft] = {}
        self.batch = store.AccountBatch(self.tr("新建编排"), ())
        self.original: store.AccountBatch | None = None
        self.expanded = set()
        self._initialized = False
        self.toolbar = QWidget()
        bar = QHBoxLayout(self.toolbar)
        bar.setContentsMargins(0, 0, 0, 0)
        self.name = QLineEdit(self.batch.name)
        self.name.setAccessibleName(self.tr("编排名"))
        self.name.setPlaceholderText(self.tr("编排名"))
        bar.addWidget(self.name, 1)
        page._button(bar, self.tr("新建编排"), self.new)
        page._button(bar, self.tr("读取编排"), self.open)
        page._button(bar, self.tr("保存编排"), self.save)
        self.delete_button = page._button(bar, self.tr("删除编排"), self.delete)
        page._button(bar, self.tr("预览"), self.preview)

        layout = QVBoxLayout(self)
        layout.setContentsMargins(0, 0, 0, 0)
        self.setMaximumWidth(300)
        row = QHBoxLayout()
        layout.addLayout(row)
        self.add_button = page._button(row, self.tr("添加账号块"), self.add)
        self.copy_button = page._button(row, self.tr("复制账号块"), self.duplicate)
        self.rows = QListWidget()
        self.rows.setAccessibleName(self.tr("账号块"))
        self.rows.setDragDropMode(QAbstractItemView.DragDropMode.InternalMove)
        self.rows.setMinimumHeight(112)
        self.rows.setSizePolicy(QSizePolicy.Policy.Expanding, QSizePolicy.Policy.Ignored)
        self.rows.setSpacing(2)
        self.rows.setWordWrap(True)
        layout.addWidget(self.rows, 1)
        row = QHBoxLayout()
        layout.addLayout(row)
        self.up = page._button(row, self.tr("上移"), lambda: self.move_block(-1))
        self.down = page._button(row, self.tr("下移"), lambda: self.move_block(1))
        self.fold = page._button(row, self.tr("展开"), self.toggle)
        self.remove = page._button(row, self.tr("删除"), self.remove_block)
        self.account = ComboBox()
        self.plan = ComboBox()
        self.account.setAccessibleName(self.tr("账号"))
        self.plan.setAccessibleName(self.tr("方案名称"))
        self.overrides = QCheckBox(self.tr("应用账号配置"))
        form = QFormLayout()
        layout.addLayout(form)
        form.addRow(self.tr("账号"), self.account)
        form.addRow(self.tr("方案"), self.plan)
        layout.addWidget(self.overrides)
        self.rows.itemDoubleClicked.connect(lambda *_: self.toggle())
        self.rows.currentRowChanged.connect(self._picked)
        self.rows.itemChanged.connect(self._checked)
        self.rows.model().rowsMoved.connect(self._reordered)
        self.account.currentIndexChanged.connect(lambda *_: self._change(account_id=self.account.currentData()))
        self.plan.currentIndexChanged.connect(lambda *_: self._change(plan_id=self.plan.currentData()))
        self.overrides.toggled.connect(lambda value: self._change(use_overrides=value))

    def tr(self, sourceText, /, disambiguation=None, n=-1):
        return self.page.tr(sourceText)

    @property
    def current(self):
        index = self.rows.currentRow()
        return self.batch.blocks[index] if 0 <= index < len(self.batch.blocks) else None

    def _read_sources(self, *, keep_edits=True):
        self.accounts = registered_accounts(self.accounts_path)
        available = {}
        seen = set()
        for name, plan in saved_plans(self.page.plans):
            if plan.id in seen:
                available.pop(plan.id, None)
                continue
            seen.add(plan.id)
            available[plan.id] = PlanDraft(name, plan, deepcopy(plan))
        # Preserve edits across mode changes, including the exact revision opened.
        if keep_edits:
            available.update({uid: draft for uid, draft in self.drafts.items() if draft.changed})
        self.drafts = available

    def activate(self):
        try:
            if not self._initialized and (uid := store.selected_batch(self.path)):
                self.load(store.load_batch(uid, self.path), store.selected_block(self.path))
            else:
                self._read_sources()
                self._populate(self.current.id if self.current else "")
            self._initialized = True
        except (KeyError, OSError, TypeError, ValueError) as exc:
            self._populate()
            self.page.message.setText(self.tr("无法读取账号编排，请检查账号和方案。") + str(exc))

    def load(self, batch, block_id="", *, saved=True):
        self._read_sources(keep_edits=False)
        self._initialized = True
        self.batch = batch
        self.original = batch if saved else None
        self.name.setText(batch.name)
        self.expanded.clear()
        self._populate(block_id)
        if batch.blocks:
            result = self._preview()
            self.page.message.setText(self._issues(result.issues))

    def _populate(self, block_id=""):
        with QSignalBlocker(self.rows):
            self.rows.clear()
            selected = 0
            for index, block in enumerate(self.batch.blocks):
                item = QListWidgetItem()
                item.setData(Qt.ItemDataRole.UserRole, block.id)
                item.setCheckState(Qt.CheckState.Checked if block.enabled else Qt.CheckState.Unchecked)
                self.rows.addItem(item)
                if block.id == block_id:
                    selected = index
            self.rows.setCurrentRow(selected)
        self._select(self.rows.currentRow())

    def _label(self, block, index):
        username = self.accounts.get(block.account_id, "⚠ " + block.account_id)
        draft = self.drafts.get(block.plan_id)
        title = draft.name if draft else "⚠ " + block.plan_id[:8]
        return f"{index}. {username} · {title}"

    def refresh_labels(self):
        blocks = self.batch.blocks
        counts = Counter(block.plan_id for block in blocks)
        with QSignalBlocker(self.rows):
            for index, block in enumerate(blocks):
                item = self.rows.item(index)
                if item is None:
                    continue
                draft = self.drafts.get(block.plan_id)
                label = self._label(block, index + 1)
                count = counts[block.plan_id]
                if count > 1:
                    label += f" · {self.tr('共享方案')} ×{count}"
                if draft and draft.changed:
                    label += " *"
                if draft and block.id in self.expanded:
                    label += "".join("\n    · " + self.page._name(m) for m in draft.plan.members if m.enabled)
                item.setText(label)
                item.setToolTip(f"{label}\n{block.account_id}\n{block.plan_id}")
        self.fold.setText(self.tr("折叠") if self.current and self.current.id in self.expanded else self.tr("展开"))
        self.page.shared.setEnabled(bool(self.current and self.page.plan.id in self.drafts and self.page.draft.changed))

    @staticmethod
    def _choices(box, values, key):
        with QSignalBlocker(box):
            box.clear()
            if key and key not in values:
                box.addItem("⚠ " + key, key)
            for uid, name in values.items():
                box.addItem(name, uid)
            box.setCurrentIndex(box.findData(key) if key else -1)
            box.setToolTip(box.currentText())

    def _select(self, index):
        block = self.current
        self._choices(self.account, self.accounts, block.account_id if block else "")
        self._choices(self.plan, {uid: d.name for uid, d in self.drafts.items()}, block.plan_id if block else "")
        with QSignalBlocker(self.overrides):
            self.overrides.setChecked(bool(block and block.use_overrides))
        for widget in (self.account, self.plan, self.overrides, self.copy_button, self.remove, self.fold):
            widget.setEnabled(block is not None)
        self.up.setEnabled(index > 0)
        self.down.setEnabled(0 <= index < len(self.batch.blocks) - 1)
        self.delete_button.setEnabled(self.original is not None)
        if self.page.in_batch:
            self.page.show_draft(self.drafts.get(block.plan_id) if block else None)
            self.page.start_selected.setEnabled(bool(block and block.enabled and not self.page._alive()))

    def _picked(self, index):
        self._select(index)
        if self.original and self.current and any(b.id == self.current.id for b in self.original.blocks):
            try:
                self._remember()
            except (KeyError, OSError, ValueError) as exc:
                self.page.message.setText(self.tr("无法读取账号编排，请检查账号和方案。") + str(exc))

    def _checked(self, item):
        index = self.rows.row(item)
        blocks = list(self.batch.blocks)
        blocks[index] = replace(blocks[index], enabled=item.checkState() == Qt.CheckState.Checked)
        self.batch = replace(self.batch, blocks=tuple(blocks))
        self._select(self.rows.currentRow())

    def _change(self, **changes):
        if self.current:
            blocks = list(self.batch.blocks)
            index = self.rows.currentRow()
            blocks[index] = replace(blocks[index], **changes)
            self.batch = replace(self.batch, blocks=tuple(blocks))
            self._select(index)

    def _reordered(self, *_):
        # Preserve the model's persistent selection during drop; rebuilding rows here invalidates it.
        by_id = {block.id: block for block in self.batch.blocks}
        blocks = tuple(by_id[self.rows.item(i).data(Qt.ItemDataRole.UserRole)] for i in range(self.rows.count()))
        self.batch = replace(self.batch, blocks=blocks)
        self._select(self.rows.currentRow())

    def add(self):
        self._read_sources()
        if not self.accounts or not self.drafts:
            raise ValueError(self.tr("请先登记账号并保存单账号方案。"))
        plan_id = self.page.single.plan.id
        if plan_id not in self.drafts:
            plan_id = next(iter(self.drafts))
        block = store.AccountBlock(next(iter(self.accounts)), plan_id)
        self.batch = replace(self.batch, blocks=(*self.batch.blocks, block))
        self._populate(block.id)

    def duplicate(self):
        if block := self.current:
            blocks = list(self.batch.blocks)
            copied = block.copy_row()
            blocks.insert(self.rows.currentRow() + 1, copied)
            self.batch = replace(self.batch, blocks=tuple(blocks))
            self._populate(copied.id)

    def move_block(self, offset):
        blocks = list(self.batch.blocks)
        index = self.rows.currentRow()
        if index >= 0 and 0 <= index + offset < len(blocks):
            block = blocks.pop(index)
            blocks.insert(index + offset, block)
            self.batch = replace(self.batch, blocks=tuple(blocks))
            self._populate(block.id)

    def toggle(self):
        if block := self.current:
            self.expanded.symmetric_difference_update({block.id})
            self.refresh_labels()

    def remove_block(self):
        if block := self.current:
            blocks = list(self.batch.blocks)
            index = self.rows.currentRow()
            blocks.pop(index)
            self.expanded.discard(block.id)
            self.batch = replace(self.batch, blocks=tuple(blocks))
            self._populate(blocks[min(index, len(blocks) - 1)].id if blocks else "")

    def _ask(self, title, message="", *, lines=(), widget=None, action=None, danger=False):
        dialog = Dialog(
            self.page,
            title,
            message,
            ok_text=action or self.tr("确认"),
            cancel_text=self.tr("取消"),
            danger=danger,
            width=680 if lines else 480,
        )
        dialog.message_label.setTextFormat(Qt.TextFormat.PlainText)
        if lines:
            report = QPlainTextEdit()
            report.setReadOnly(True)
            report.setPlainText("\n".join(lines))
            dialog.body.addWidget(report)
        if widget is not None:
            dialog.body.addWidget(widget)
        try:
            return dialog.exec()
        finally:
            dialog.deleteLater()

    def _changed_plans(self):
        refs = {b.plan_id for b in self.batch.blocks}
        return {uid: d for uid, d in self.drafts.items() if uid in refs and d.changed}

    def _can_discard(self):
        clean = self.batch == self.original if self.original else not self.batch.blocks
        return (clean and self.name.text().strip() == self.batch.name and not self._changed_plans()) or self._ask(
            self.tr("账号编排"), self.tr("放弃未保存的编排和方案修改？"), danger=True
        )

    def new(self):
        if self._can_discard():
            self.load(store.AccountBatch(self.tr("新建编排"), ()), saved=False)
            self.name.selectAll()
            self.name.setFocus()

    def open(self):
        saved = {b.id: b.name for b in store.saved_batches(self.path)}
        if not saved:
            raise ValueError(self.tr("暂无编排。"))
        box = ComboBox()
        self._choices(box, saved, self.batch.id if self.batch.id in saved else next(iter(saved)))
        if not self._ask(self.tr("读取编排"), widget=box):
            return
        uid = box.currentData()
        if self._can_discard():
            self.load(store.load_batch(uid, self.path))
            self._remember()

    def _remember(self):
        store.select_batch(self.batch.id, self.path, block_id=self.current.id if self.current else "")

    def _conflict(self):
        raise ValueError(self.tr("编排已变更或名称重复，请重新读取或改名。"))

    def delete(self):
        if not self.original or not self._ask(
            self.tr("删除编排"),
            self.tr("删除编排「{name}」？账号、方案和历史记录将保留。").format(name=self.original.name),
            danger=True,
        ):
            return
        if not store.delete_batch(
            self.original.id, expected_revision=store.batch_revision(self.original), path=self.path
        ):
            self._conflict()
        store.select_batch("", self.path)
        self.load(store.AccountBatch(self.tr("新建编排"), ()), saved=False)

    def _candidate(self):
        name = self.name.text().strip()
        if not name:
            raise ValueError(self.tr("请输入编排名。"))
        return replace(self.batch, name=name)

    def _preview(self):
        dirty = {uid: (draft.name, draft.plan) for uid, draft in self._changed_plans().items()}
        return store.preview_batch(
            self._candidate(),
            plans_path=self.page.plans,
            accounts_path=self.accounts_path,
            drafts=dirty,
        )

    def _issues(self, issues):
        return "\n".join((f"#{i.index} " if i.index else "") + self.tr(i.reason) for i in issues)

    def save(self):
        candidate = self._candidate()
        saved = {b.id: b for b in store.saved_batches(self.path)}
        if saved.get(candidate.id) != self.original or any(
            b.name == candidate.name and b.id != candidate.id for b in saved.values()
        ):
            self._conflict()
        if issues := self._preview().issues:
            raise ValueError(self._issues(issues))
        changes = self._changed_plans()
        for uid, draft in changes.items():
            if draft.original and not self.confirm_references(uid):
                return
        for draft in changes.values():
            if not self._save_plan(draft):
                return
        try:
            ok = store.save_batch(
                candidate,
                expected_revision=store.batch_revision(self.original) if self.original else None,
                path=self.path,
                plans_path=self.page.plans,
                accounts_path=self.accounts_path,
            )
        except store.BatchValidationError as exc:
            raise ValueError(self._issues(exc.issues)) from exc
        if not ok:
            self._conflict()
        self.batch = self.original = candidate
        self.name.setText(candidate.name)
        self._remember()
        self.delete_button.setEnabled(True)
        self.page.message.setText(self.tr("已保存编排「{name}」。").format(name=candidate.name))

    def _references(self, uid):
        # Include persisted references even when a draft has removed or repointed a block.
        records = {}
        for batch, block in store.plan_references(uid, self.path):
            records[batch.id, block.id] = (batch, block)
        draft = replace(self.batch, name=self.name.text().strip() or self.batch.name)
        for block in draft.blocks:
            if block.plan_id == uid:
                records[draft.id, block.id] = (draft, block)
        return list(records.values())

    def confirm_references(self, uid, *, replacing=False):
        refs = self._references(uid)
        if not refs:
            return True
        names = registered_accounts(self.accounts_path)
        lines = [
            f"{b.name} · #{b.blocks.index(block) + 1} · {names.get(block.account_id, block.account_id)}"
            for b, block in refs
        ]
        if replacing:
            raise ValueError(self.tr("此方案已被引用，请另存为新方案。") + "\n" + "\n".join(lines))
        return self._ask(
            self.tr("修改共享方案"),
            self.tr("以下账号块将使用修改后的方案。"),
            lines=lines,
            action=self.tr("修改共享方案"),
        )

    def _save_plan(self, draft):
        saved = self.page._write_plan(draft.name, draft.plan, draft.original is not None, previous=draft.original)
        if saved is None:
            return False
        draft.plan = saved
        draft.original = deepcopy(saved)
        # Follow a saved shared plan without replacing an independent edit in the other tab.
        if self.page.single.plan.id == saved.id and not self.page.single.changed:
            self.page.set_plan(deepcopy(saved), draft.name)
        self.page._render()
        return True

    def save_shared(self):
        draft = self.page.draft
        if (
            draft.changed
            and (draft.original is None or self.confirm_references(draft.plan.id))
            and self._save_plan(draft)
        ):
            self.page.message.setText(self.tr("已保存方案「{name}」。").format(name=draft.name))

    def _independent(self, source):
        name = QLineEdit()
        name.setPlaceholderText(self.tr("方案名称"))
        if not self._ask(self.tr("另存为独立方案"), widget=name):
            return None
        title = name.text().strip()
        if not title or title in plan_names(self.page.plans) or any(d.name == title for d in self.drafts.values()):
            raise ValueError(self.tr("请填写未使用的方案名称。"))
        clone = replace(source, id=new_id(), members=tuple(m.copy_row() for m in source.members))
        return PlanDraft(title, clone)

    def save_as(self):
        if not self.current:
            return
        draft = self.page.draft
        independent = self._independent(draft.plan)
        if independent and self._save_plan(independent):
            # A fork takes the pending changes with it. Other blocks retain their original plan.
            if draft.original:
                draft.plan = deepcopy(draft.original)
            self.drafts[independent.plan.id] = independent
            self._change(plan_id=independent.plan.id)
            self.page.message.setText(self.tr("已保存方案「{name}」。").format(name=independent.name))

    def copy_to_block(self):
        source = next((m for m in self.page.plan.members if m.id == self.page._key()), None)
        if not source or not self.current:
            return
        targets = {
            b.id: self._label(b, i)
            for i, b in enumerate(self.batch.blocks, 1)
            if b.id != self.current.id and b.plan_id in self.drafts
        }
        if not targets:
            raise ValueError(self.tr("没有可用目标，请检查配置。"))
        box = ComboBox()
        self._choices(box, targets, next(iter(targets)))
        if self._ask(self.tr("复制到其他块"), widget=box):
            self.copy_member(source, box.currentData())

    def copy_member(self, source, target_id):
        blocks = list(self.batch.blocks)
        target = next(b for b in blocks if b.id == target_id)
        draft = self.drafts[target.plan_id]
        if len(self._references(target.plan_id)) > 1:
            # Appending to a shared target could also change the source block.
            draft = self._independent(draft.plan)
            if draft is None:
                return
            self.drafts[draft.plan.id] = draft
            blocks[blocks.index(target)] = replace(target, plan_id=draft.plan.id)
            self.batch = replace(self.batch, blocks=tuple(blocks))
        copied = source.copy_row()
        draft.plan = replace(draft.plan, members=(*draft.plan.members, copied))
        self._populate(target_id)
        self.page.tabs.set_current("timed" if copied.schedule else "loop")
        self.page._render(copied.id)

    def _parameters(self, environment, task, options, *, values=None):
        if values is None:
            _, values = environment.settings(task, options)
        sources = environment.settings_sources(task, options)
        labels = {
            "member": self.tr("成员参数"),
            "account": self.tr("账号配置"),
            "task": self.tr("任务设置"),
            "default": self.tr("默认值"),
        }
        for key in task.default_config:
            if key not in values or key.startswith("_"):
                continue
            value = values[key]
            if type(value) is bool:
                value = self.tr("启用") if value else self.tr("已禁用")
            yield f"        {self.tr(key)} = {value}  [{labels[sources[key]]}]"

    def _steps(self, prepared, *, trial=False):
        environment = QueueEnvironment(prepared.scope)
        plan = environment.compile(prepared.plan, self.page.executor, trial=trial, tr=self.tr)
        originals = {m.id: m for m in prepared.plan.members}
        for row in plan.members:
            if not row.enabled:
                continue
            source = originals[row.id]
            label = self.page._name(row)
            if row.schedule:
                label += f" · {self.page.modes[row.schedule.mode]} {row.schedule.clock}"
            yield "  • " + label
            if row.is_production_cycle:
                yield "        " + (self.tr("单轮制作") if trial else self.tr("循环制作"))
            if not trial and row.kind in ("route", "group") and (rule := row.options.get("replenish")):
                yield f"        {self.tr('单轮制作')} · {self.tr(INTERVAL_KEY)} = {rule['interval'] / 60:g}"
            raw_steps = {m.id: m for m in (source.children or (source,)) if m.enabled}
            if source.kind == "task" and row.kind == "group":
                task = registered(self.page.executor)[source.target]
                yield from self._parameters(environment, task, source.options)
            for step in row.children or (row,):
                if not step.enabled:
                    continue
                if row.children:
                    yield "    → " + self.page._name(step)
                if step.kind == "task":
                    task = registered(self.page.executor)[step.target]
                    yield from self._parameters(environment, task, step.options)
                elif step.kind == "daily_step":
                    if step.target == "replenish":
                        continue  # Terminal operation, no separate task settings.
                    task = daily_step_task(self.page.executor, step)
                    raw = raw_steps.get(step.id)
                    options = raw.options.get("settings", {}) if raw else {}
                    if (
                        row.kind == "group"
                        and source.kind == "task"
                        and source.target == f"{type(task).__module__}.{type(task).__name__}"
                    ):
                        continue
                    yield from self._parameters(environment, task, options, values=step.options["settings"])
                else:
                    for key, value in step.options.items():
                        if step.kind == "route" and key == "replenish":
                            continue
                        yield f"        {self.tr(key)} = {value}  [{self.tr('成员参数')}]"
        if plan.production and not trial:
            yield "  • " + self.tr("随队制作")
            yield "        " + self.page.production_hint

    def _lines(self, prepared_blocks, *, trial=False, strict=False):
        lines = []
        for item in prepared_blocks:
            block = item.block
            index = self.batch.blocks.index(block) + 1
            status = (
                self.tr("已禁用")
                if not block.enabled
                else (self.tr("循环运行") if item.plan.repeat and not trial else self.tr("一次"))
            )
            lines.append(f"#{index} · {item.username} · {item.plan_name} · {status}")
            if not block.enabled:
                continue
            if not block.use_overrides:
                lines.append(self.tr("未应用账号配置。"))
            try:
                lines.extend(self._steps(item, trial=trial))
            except (KeyError, TypeError, ValueError, OSError, RuntimeError) as exc:
                if strict:
                    raise ValueError(f"#{index} · {item.plan_name} · {exc}") from exc
                lines.append(f"  ⚠ #{index} · {exc}")
            lines.append("")
        return lines

    def preview(self):
        result = self._preview()
        lines = self._lines(result.blocks)
        if result.issues:
            lines.insert(0, self._issues(result.issues))
        self._ask(self.tr("预览"), self.tr("预览不会登录或操作游戏。"), lines=lines)

    def _check_revision(self):
        if self.original is None:
            return
        try:
            current = store.load_batch(self.original.id, self.path)
        except KeyError:
            current = None
        if current != self.original:
            self._conflict()

    def confirm_start(self, *, trial, block_id):
        candidate = self._candidate()
        self._check_revision()
        changed = self._changed_plans()
        if any(b.enabled and (not block_id or b.id == block_id) and b.plan_id in changed for b in candidate.blocks):
            raise ValueError(self.tr("请先保存修改过的方案。"))
        try:
            prepared = store.prepare_batch(
                candidate,
                plans_path=self.page.plans,
                accounts_path=self.accounts_path,
                block_id=block_id,
            )
        except store.BatchValidationError as exc:
            raise ValueError(self._issues(exc.issues)) from exc
        for item in prepared.blocks:
            draft = self.drafts.get(item.block.plan_id)
            if draft is None or item.plan != draft.original or item.plan_name != draft.name:
                raise ValueError(self.tr("方案已变更，请重新读取或另存为新方案。"))
        title = self.tr("试跑一轮") if trial else self.tr("启动选中块") if block_id else self.tr("启动全部")
        warning = (
            self.tr("试跑也会真实登录，可能发生购买和交付。")
            if trial
            else self.tr("请核对登录顺序。当前方案结束后才会进入下一块。")
        )
        order = " → ".join(b.username for b in prepared.blocks)
        lines = self._lines(prepared.blocks, trial=trial, strict=True)
        if self._ask(title, warning, lines=[order, "", *lines], action=title):
            self._check_revision()
            return prepared
        return None

    def _state(self, phase):
        return {
            "pending": self.tr("排队中"),
            "login": self.tr("正在登录"),
            "running": self.tr("运行中"),
            "finishing": self.tr("正在收尾"),
            "completed": self.tr("已完成"),
            "stopped": self.tr("已停止"),
            "partial": self.tr("部分失败"),
            "not_started": self.tr("未执行"),
            "failed": self.tr("失败"),
        }.get(phase, phase)

    def progress_text(self, progress, result):
        return " · ".join(
            (
                progress.batch_name,
                f"#{progress.block_index}/{progress.block_count}",
                progress.private_names[progress.block_index - 1],
                progress.plan_name,
                self._state(result.status if result else progress.phase),
            )
        )

    def show_results(self):
        progress = self.page.host.batch_progress
        result = self.page.host.batch_result
        if not progress or not result:
            return
        lines = []
        for index, block in enumerate(result.blocks, 1):
            account = progress.private_names[index - 1]
            name = progress.plan_names[index - 1]
            label = f"#{index} · {account} · {name} · {self._state(block.status)}"
            if block.status in ("failed", "stopped") and block.phase:
                label += " · " + self._state(block.phase)
            lines.append(label)
            if block.outcome:
                for uid, done in block.outcome.results:
                    if done.detail:
                        lines.append(
                            f"    {uid[:8]} · {self.page.states.get(done.result, done.result)} · {done.detail}"
                        )
        self._ask(self.tr("编排结果"), progress.batch_name, lines=lines)
