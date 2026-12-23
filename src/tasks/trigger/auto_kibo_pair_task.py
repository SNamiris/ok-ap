"""奇波好伙伴。整盘预排，每次输入前用新帧复核目标及连通性。"""

from dataclasses import dataclass
from pathlib import Path
from time import time_ns
from typing import TYPE_CHECKING

import cv2

from src.image.kibo_pair_detector import KiboBoard, KiboPairDetector
from src.image.kibo_pair_solver import connect_turns, plan_all, type_counts

if TYPE_CHECKING:
    from src.core.base_game_task import BaseGameTask

    class _MinigameBase(BaseGameTask):
        _session_generation: int

        def _can_input(self, hwnd: int | None) -> bool: ...
        def _capture_context(self) -> tuple: ...
else:
    _MinigameBase = object


@dataclass
class _Round:
    generation: int
    deadline: float
    resets: int = 0
    reset_from: dict | None = None
    reset_deadline: float = 0
    halted: bool = False


class KiboPairGameplayMixin(_MinigameBase):
    def _init_kibo_pair(self):
        self.default_config.update(
            {
                "_奇波时长上限(秒)": 300.0,
                "_允许绕外圈": True,
                "_最大重置次数": 5,
                "_重开等待(秒)": 10.0,
                "_重置截图": True,
                "_诊断截图": True,
                "_未知容忍比例": 0.35,
                "_识别阈值": 0.55,
                "_识别领先幅度": 0.04,
                "_同型模板合并阈值": 0.30,
                "_识别扫描半径": 2,
                "_棋盘列数": 10,
                "_棋盘行数": 8,
            }
        )
        self._kibo_detector: KiboPairDetector | None = None
        self._kibo_round: _Round | None = None

    def _kibo(self) -> KiboPairDetector:
        if self._kibo_detector is None:
            self._kibo_detector = KiboPairDetector(
                threshold=self.config_float("_识别阈值", 0.55),
                margin=self.config_float("_识别领先幅度", 0.04),
                merge=self.config_float("_同型模板合并阈值", 0.30),
                cols=self.config_int("_棋盘列数", 10),
                rows=self.config_int("_棋盘行数", 8),
                sweep=self.config_int("_识别扫描半径", 2),
            )
        return self._kibo_detector

    def _kibo_visible(self, frame):
        state = self._kibo_round
        if state and state.generation == self._session_generation and state.halted:
            return False
        # 在大世界轮询时先检查小区域，避免每帧找底板、载入模板或启动 OCR。
        if KiboPairDetector.reset_button(frame) is None:
            return False
        board = self._kibo().read(frame, classify=False)
        return bool(board and board.panel and board.count and self._kibo_text_confirm(frame))

    def _kibo_text_confirm(self, frame):
        module = self.lang.kibo_pair
        title = module.matchers_for_all_locales("title")
        if title and self.ocr(frame=frame, x=0.005, y=0.005, to_x=0.18, to_y=0.09, match=title):
            return True
        remaining = module.matchers_for_all_locales("remaining_label")
        return bool(remaining and self.ocr(frame=frame, x=0.75, y=0.78, to_x=0.97, to_y=0.95, match=remaining))

    def _kibo_remaining_matches(self, frame, count):
        # 格子漏掉完整的一对时，各类仍可能恰好全是偶数。用右下角独立计数拦下这种误重置。
        numbers = self.ocr(frame=frame, x=0.815, y=0.83, to_x=0.852, to_y=0.87, det=False, threshold=0.9)
        return len(numbers) == 1 and numbers[0].name.strip() == f"{count:02d}"

    def _play_kibo_pair(self, hwnd):
        # 失焦、切换捕获、暂停期间的画面都不能沿用。重新进入同一局时保留时限与重开记录。
        state = self._kibo_round
        if state is None or state.generation != self._session_generation:
            state = _Round(self._session_generation, self.active_time() + self.config_float("_奇波时长上限(秒)", 300))
            self._kibo_round = state
        if state.halted:
            return
        self.info_set("current task", self.tr("正在消奇波"))
        try:
            self._kibo_play(hwnd, state)
        finally:
            self.info_set("current task", self.tr("奇波好伙伴已停止"))

    def _kibo_play(self, hwnd, state: _Round):
        context = self._capture_context()
        detector = self._kibo()
        padding = int(bool(self.config.get("_允许绕外圈", True)))
        limit = self.config_int("_最大重置次数", 5)
        previous = None
        stable_since = next_input = 0.0
        last_seen = self.active_time()
        plan = []
        expected = {}
        attempts = 0
        archived = False
        for frame in self.loop(time_out=state.deadline - last_seen, raise_if_time_out=False):
            if not self._can_input(hwnd) or self._capture_context() != context:
                return
            now = self.active_time()
            if state.reset_from is not None and now >= state.reset_deadline:
                self._kibo_stop(state, "重开后未能确认新局")
                return
            button = None if frame is None or self.is_loading_screen(frame) else detector.reset_button(frame)
            board = detector.read(frame) if button else None
            if button is None or board is None or board.panel is None:
                previous = None
                archived = False
                if now - last_seen > 1.5 and state.reset_from is None:
                    # 结算和退出都会收起计时条。短暂遮挡不产生点击。
                    if frame is not None and not button:
                        self._kibo_round = None
                    return
                continue
            last_seen = now
            signature = (board.cells, board.selected, board.boxes, board.size)
            if previous != signature:
                previous = signature
                stable_since = now
                archived = False
                continue
            if now - stable_since < 0.08:
                continue

            cells = board.cells
            counts = type_counts(cells)
            unknown = board.count - sum(counts.values())
            complete = bool(counts) and not unknown and all(n % 2 == 0 for n in counts.values())
            if state.reset_from is not None:
                # 一两张标签改变也可能只是悬停或动画。未确认新局前绝不再发重置。
                if (
                    not complete
                    or board.count <= len(state.reset_from)
                    or now - stable_since < 0.35
                    or not self._kibo_remaining_matches(frame, board.count)
                ):
                    continue
                state.reset_from = None
                plan.clear()
            if not cells:
                if now - stable_since >= 0.35:
                    self._kibo_round = None
                    return
                continue
            if now < next_input:
                continue

            if board.count % 2 or unknown > board.count * self.config_float("_未知容忍比例", 0.35):
                if now - stable_since >= 3:
                    self._kibo_stop(state, "盘面识别不完整")
                    return
                continue

            # 计划只保留格号。两张都消失才推进，挪牌或重排后用本帧重新求解。
            if plan and cells != expected:
                first, second, _ = plan[0]
                if cells == {pos: label for pos, label in expected.items() if pos not in (first, second)}:
                    plan.pop(0)
                else:
                    plan.clear()
                attempts = 0
            bounds = board.bounds(padding)
            if not plan:
                plan, _ = plan_all(cells, bounds)
                attempts = 0
            if cells != expected:
                expected = cells
                status = (
                    self.tr("消奇波 最后两张")
                    if board.count == 2
                    else self.tr("消奇波 剩 {cards} 张（计划 {pairs} 对）").format(cards=board.count, pairs=len(plan))
                )
                self.info_set("current task", status)

            if plan:
                first, second, _ = plan[0]
                if connect_turns(cells, first, second, bounds) is None:
                    plan.clear()
                    continue
                if attempts >= 8:
                    self._kibo_stop(state, "配对多次未生效")
                    return
                # 选中态由本帧的青色条纹确认。输入被吞时只重试未选中的目标。
                target = second if board.selected == first else first
                x, y, w, h = board.boxes[target]
                point = (
                    round(self.width * (x + w / 2) / board.size[0]),
                    round(self.height * (y + h / 2) / board.size[1]),
                )
                self._kibo_draw(board, first, second)
            else:
                # 先等游戏自行重排。未知图案、奇数张或仍有合法走法的棋盘都不能丢弃。
                if now - stable_since < 2.4:
                    continue
                if (
                    not complete
                    or board.selected is not None
                    or state.resets >= limit
                    or not self._kibo_text_confirm(frame)
                    or not self._kibo_remaining_matches(frame, board.count)
                ):
                    self._kibo_stop(state, "无法确认可安全重开")
                    return
                if not archived and self.config.get("_诊断截图", True) and self.config.get("_重置截图", True):
                    if not self._kibo_archive(frame, board):
                        self._kibo_stop(state, "重置前保存棋盘失败")
                        return
                    archived = True
                    continue  # 存档耗时，必须重新确认同一副棋盘、重置按钮和无解状态。
                point = button

            if self.active_time() >= state.deadline:
                break
            if not self._can_input(hwnd) or self._capture_context() != context:
                return
            if not plan:
                # 在提交前标记待核对。若设备抛错或提交后立刻失焦，下次进来也不会重复提交。
                state.reset_from = cells
                state.reset_deadline = self.active_time() + self.config_float("_重开等待(秒)", 10)
            accepted = self.click(*point)
            if plan:
                attempts += 1
                next_input = self.active_time() + (0.35 if board.selected in (first, second) else 0.2)
            elif accepted is False:
                state.reset_from = None
                self._kibo_stop(state, "设备拒绝重置输入")
                return
            else:
                state.resets += 1
                self.info_set("current task", self.tr("无解，新开一局"))
        self._kibo_stop(state, "到达时长上限")

    def _kibo_stop(self, state, reason):
        state.halted = True
        self.log_warning(f"奇波好伙伴：{reason}，停止本次自动消除")

    def _kibo_archive(self, frame, board):
        # 只留当前棋盘，交给截图目录的保留策略清理。绝不重新取帧或移动光标。
        x, y, w, h = board.panel
        sx, sy = frame.shape[1] / board.size[0], frame.shape[0] / board.size[1]
        crop = frame[round(y * sy) : round((y + h) * sy), round(x * sx) : round((x + w) * sx)]
        path = Path("screenshots") / f"kibo_reset_{time_ns()}.png"
        try:
            path.parent.mkdir(exist_ok=True)
            ok, data = cv2.imencode(".png", crop)
            if not ok or path.write_bytes(data.tobytes()) != data.nbytes:
                return False
        except (OSError, cv2.error) as exc:
            self.log_warning(f"奇波好伙伴：棋盘存档失败 {exc}")
            return False
        self.log_info(f"奇波好伙伴：重置前棋盘 {path}")
        return True

    def _kibo_draw(self, board: KiboBoard, first, second):
        if not self.config.get("画调试框", True):
            return
        width, height = board.size
        boxes = []
        for cell in (first, second):
            x, y, w, h = board.boxes[cell]
            boxes.append(self.box_of_screen(x / width, y / height, (x + w) / width, (y + h) / height))
        self.draw_boxes("kibo_pair", boxes, color="green")
