"""Edit a local copy of a preset. Only the containing queue owns its trigger."""

from dataclasses import replace

from ok.ui.qt.kit.buttons import Button
from ok.ui.qt.kit.labels import Label
from PySide6.QtWidgets import QHBoxLayout, QLineEdit, QListWidget, QVBoxLayout, QWidget

from src.super_queue.model import production_group
from src.super_queue.store import saved_groups


class GroupEditor(QWidget):
    def __init__(self, dialog):
        super().__init__()
        self.dialog = dialog
        self.page = dialog.page
        self.steps = []
        self.difficulty_ids = set()
        self.options = {}
        self.sources = {}
        layout = QVBoxLayout(self)
        layout.setContentsMargins(0, 0, 0, 0)
        self.name = QLineEdit()
        self.name.setPlaceholderText(self.page.tr("任务组名称"))
        self.name.textChanged.connect(dialog._clear_error)
        layout.addWidget(self.name)
        self.rows = QListWidget()
        self.rows.setFixedHeight(122)
        self.rows.itemDoubleClicked.connect(lambda *_: self.edit())
        layout.addWidget(self.rows)
        self.cycle_hint = Label(
            self.page.tr("按需重复单轮制作，等待时可运行其他成员。请在组外下单，MAX 可能持续消耗原料。"),
            "secondary",
            word_wrap=True,
        )
        layout.addWidget(self.cycle_hint)
        self.controls = []
        buttons = QHBoxLayout()
        for text, callback in (
            (self.page.tr("新增"), lambda: self.edit(adding=True)),
            (self.page.tr("编辑"), self.edit),
            (self.page.tr("上移"), lambda: self.move_step(-1)),
            (self.page.tr("下移"), lambda: self.move_step(1)),
            (self.page.tr("删除"), lambda: self.move_step(0)),
        ):
            button = Button(text)
            button.clicked.connect(callback)
            self.controls.append(button)
            buttons.addWidget(button)
        layout.addLayout(buttons)

    def choices(self, member):
        self.sources.clear()
        labels = {"new": self.page.tr("新建任务组"), "production_cycle": self.page.tr("循环制作")}
        self.sources["production_cycle"] = production_group(labels["production_cycle"])
        if member and member.kind == "group":
            labels["current"] = self.page.tr("当前任务组")
            self.sources["current"] = member
        sources = [
            (self.page.title.text(), index, row)
            for index, row in enumerate(self.page.plan.members, 1)
            if row.kind == "group" and row is not member
        ]
        sources.extend(saved_groups(self.page.plans))
        for i, (name, index, row) in enumerate(sources):
            self.sources[str(i)] = row
            labels[str(i)] = f"{name} · #{index} · {row.label or row.target}"
        return labels

    def load(self, source):
        template = self.sources.get(source)
        if template and source != "current":
            template = template.copy_row()
        self.name.setText(template.target if template else "")
        self.steps = list(template.children) if template else []
        self.difficulty_ids = {step.id for step in self.steps if step.kind == "difficulty"}
        self.options = template.options if template else {}
        fixed = bool(template and template.is_production_cycle)
        self.rows.setFixedHeight(46 if fixed else 122)
        self.rows.setEnabled(not fixed)
        self.cycle_hint.setVisible(fixed)
        for button in self.controls:
            button.setVisible(not fixed)
        self.dialog.min_cycle.setValue(template.min_cycle_ms if template else 0)
        self.refresh(0)

    def compiled_steps(self):
        """Rebind declarations after moving or removing steps without dropping unrelated dependencies."""
        active = {}
        levels = self.difficulty_ids | {step.id for step in self.steps if step.kind == "difficulty"}
        steps = []
        for step in self.steps:
            if step.kind == "route":
                deps = tuple(uid for uid in step.depends_on if uid not in levels)
                step = replace(step, depends_on=(*deps, *active.values()))
            if step.kind == "difficulty" and step.enabled:
                active[step.target] = step.id
            steps.append(step)
        return tuple(steps)

    def refresh(self, index):
        self.rows.clear()
        for i, step in enumerate(self.steps, 1):
            suffix = "" if step.enabled else " · " + self.page.tr("已禁用")
            kind, name = self.page.kinds[step.kind], self.page._name(step)
            label = kind if name == kind else f"{kind} · {name}"
            self.rows.addItem(f"{i}. {label}{suffix}")
        if self.steps:
            self.rows.setCurrentRow(min(index, len(self.steps) - 1) if self.rows.isEnabled() else -1)
        self.dialog._clear_error()

    def edit(self, *, adding=False):
        if self.options.get("production_cycle"):
            return
        index = self.rows.currentRow()
        if index < 0 and not adding:
            return
        child = self.dialog.child_dialog(None if adding else self.steps[index])
        try:
            if child.exec() and child.member:
                if adding:
                    index = len(self.steps)
                    self.steps.append(child.member)
                else:
                    self.steps[index] = child.member
                self.refresh(index)
        finally:
            child.deleteLater()

    def move_step(self, offset):
        if self.options.get("production_cycle"):
            return
        index = self.rows.currentRow()
        if index < 0 or not 0 <= index + offset < len(self.steps):
            return
        step = self.steps.pop(index)
        if offset:
            self.steps.insert(index + offset, step)
        self.refresh(index + offset)
