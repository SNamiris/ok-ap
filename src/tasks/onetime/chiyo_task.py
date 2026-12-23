from __future__ import annotations

import re

import cv2

from src.combat import Combat
from src.combat.meta import META
from src.core.base_game_task import BaseGameTask
from src.data.feature_list import FeatureList
from src.data.page import page_main
from src.icons import Icons
from src.image import chiyo as ui
from src.image.combat_hud import battle_visible
from src.tasks.queue_members import run_as_preset

BONUSES = (
    (286, 253),
    (324, 315),
    (476, 315),
    (400, 343),
    (400, 417),
    (653, 221),
    (568, 115),
    (568, 320),
    (143, 222),
    (235, 115),
    (235, 319),
    (97, 404),
)


class ChiyoTask(BaseGameTask):
    """从主界面或盛典入口出发。完成一轮后，以图鉴和两张任务表重新决定行动。"""

    ensure_main_on_start = False

    def __init__(self, *args, **kwargs):
        super().__init__(*args, **kwargs)
        self.name = "自动源千代活动"
        self.description = self.tr("自动参加狩猎盛典，完成修行、游历和出征，领取结局与任务奖励。")
        self.icon = Icons.Task

    def _reset_shop(self):
        self.pages = set()
        self.bought = set()
        self.food_panel = None
        self.shopped = False
        self.purchase = None
        self.purchase_item = None

    def run(self):
        if run_as_preset(self):
            return
        ctx = vars(self).get("queue_context")
        self._reset_shop()
        self.bonuses = set()
        self.maxed_bonuses = set()
        self.upgrade = None
        self.opening = False
        self._progress_reset()
        self.trial_attempted = False
        self.trial_score = 0
        self.ss_trial = False
        self.locked = False
        self.focus = 0
        self.direction = 0
        self.map_end = None
        self.fighting = False
        self.in_event = False
        combat = Combat(self, META, auto_lock_by_default=True)
        last = None
        next_input = 0.0
        payment_sent = changed_offer = False
        changed = self.active_time()
        for frame in self.loop(time_out=7200):
            if frame is None or self.is_loading_screen(frame):
                if self.stage == "hub":
                    self.stage = None
                continue
            now = self.active_time()
            if now < next_input and not payment_sent:
                continue
            decision = self._step(frame)
            if payment_sent:
                if not any((self.purchase, self.upgrade, self.hunt_offer)):
                    payment_sent = changed_offer = False
                elif not decision:
                    # 来源、价格或余额曾有变化。之后即使又看见旧值也只核对扣款。
                    changed_offer = True
                elif changed_offer:
                    decision = None
            # 提交后的冷却期也要核对扣款，但不能提前补点。
            if now < next_input:
                continue
            if decision and last != decision[0]:
                changed = now
                last = decision[0]
                if ctx:
                    ctx.progress()
            if now - changed > (
                90
                if self.fighting or self.opening or last in ("story", "skip", "record", "begin", "trial_launch")
                else 25
            ):
                self.log_info(f"Chiyo: stalled after {last}")
                raise TimeoutError(self.tr("源千代活动画面未能确认，已停止操作。"))
            if not decision:
                continue
            label, (x, y) = decision
            if label not in ("activity", "event"):
                self.in_event = True
            if label == "locked":
                self.log_info(self.tr("心眼尚未开放，当前可领取的活动奖励已领完。开放后请再次运行。"))
                return
            if label == "done":
                self.log_info(self.tr("源千代活动奖励已全部领取。"))
                return
            if label in ("record", "trial_result"):
                if label == "record":
                    self.bonuses = self.maxed_bonuses.copy()
                else:
                    self.trial_attempted = True
                    if self.want_trial and self.checked.get(0):
                        self.ss_trial = True
                self._progress_reset()
            if label in ("claim", "ending_reward"):
                self.stage = None
                self.click_relative(x / 800, y / 450)
                next_input = self.active_time() + 1.36
                continue
            if label == "combat":
                deadline = now + 300
                combat.combat_end_condition = lambda deadline=deadline: self.active_time() >= deadline
                if combat.combat_once(raise_if_not_found=False):
                    changed = self.active_time()
                    if ctx:
                        ctx.progress()
                continue
            if label in ("team_scroll", "food_scroll"):
                self.scroll(
                    round(x * self.width / 800), round(y * self.height / 450), -4 if label == "team_scroll" else -8
                )
                next_input = self.active_time() + 0.8
                continue
            if label == "activity":
                self.send_key("f1")
                next_input = self.active_time() + 1.0
                continue
            if label in ("approach", "waypoint"):
                side = "a" if x < 315 else "d" if x > 485 else ""
                self._advance(side if label == "waypoint" else "")
                next_input = self.active_time() + 0.06
                continue
            if label in ("launch", "skip_battle"):
                self.fighting = True
            if label in ("training", "travel", "deploy"):
                self.fighting = False
            payment = label in ("buy", "upgrade", "pass_buy")
            if payment and ctx and not payment_sent:
                ctx.pending_review = self.tr("源千代活动画面未能确认，已停止操作。")
            accepted = self.click_relative(x / 800, y / 450)
            if payment:
                if accepted is not False:
                    payment_sent = True
                elif ctx and not payment_sent:
                    ctx.pending_review = ""
            next_input = self.active_time() + (
                2.05
                if payment or label == "event"
                else 0.85
                if label in ("open_shop", "paint_tab", "equipment_tab")
                else 0.25
                if label == "encounter_text"
                else 0.44
            )

    def _confirm_payment(self):
        if ctx := vars(self).get("queue_context"):
            ctx.pending_review = ""

    def _step(self, frame):
        view = cv2.resize(frame, (800, 450), interpolation=cv2.INTER_AREA)
        if self.purchase:
            if ui.travel_shop(view):
                return self._shop(frame, view)
            self.purchase_item = None
            return None
        if self.upgrade:
            return self._friends(frame, view) if ui.friends(view) else None
        if self.hunt_offer and ui.travel_map(view):
            _, before, price = self.hunt_offer
            if not ui.hunt_marker(view) or self._numbers(frame, (343, 11, 468, 32)) != [before - price]:
                return None
            self.hunt_offer = None
            self._confirm_payment()
            return None
        if ui.guild(view):
            if self._stable(("guild", ui.hunt_details(view)), 0.85):
                return self._guild(frame, view)
            return None
        if self.hunt_offer:
            return None
        if ui.hunting_party(view):
            self.fighting = True
            if battle_visible(frame):
                return "combat", (0, 0)
            if ui.starting_beacon(view):
                return "approach", (0, 0)
            return None
        if self.fighting or self.opening or self.in_event:
            if box := self.find_one(FeatureList.skip_dialog, frame=frame):
                return "story", self._center(box)
            if ui.confirm_dialog(view):
                if self._read(frame, (223, 201, 582, 239), "skip_scene"):
                    return "skip", (521, 276)
                if self._read(frame, (223, 201, 582, 239), "leave_map"):
                    return "continue_map", (393, 276)
        if self.pending_reward:
            return self._lobby(frame, view)
        if move := ui.encounter(view):
            return move
        # 活动列表切换时也会出现黑幕和高亮圆环。确认进入盛典后才处理新手引导。
        # 方向选择页/方向详情面板的白底与角色立绘会误命中新手引导的配色条件，先排除这两种画面。
        if (
            (self.in_event or self.opening)
            and not ui.starting_choices(view)
            and not ui.selected_start(view)
            and (point := ui.tutorial(frame))
        ):
            return "tutorial", point

        if choice := ui.choose_ending(view, self.direction):
            return choice
        if ui.final_record(view):
            if not self._stable("record", 1.2):
                return None
            self.fighting = False
            points = self._numbers(frame, (661, 133, 744, 152))
            if len(points) == 1:
                self.info_set(self.tr("本轮结局评分"), points[0])
            # 满档时直达试炼会留下第 12 天的进度。先回主页结清本轮，再核对任务页。
            return "record", (675, 378)
        if ui.friends(view):
            if not self._stable("friends", 1.15):
                return None
            return self._friends(frame, view)
        if ui.travel_shop(view):
            return self._shop(frame, view)
        if move := ui.travel_action(view):
            if move[0] == "travel_done":
                if self.map_end is None:
                    self.map_end = self.active_time()
                if self.active_time() - self.map_end < 0.65:
                    return None
                if not self.shopped and ui.count(view[394:417, 157:185], ui.RED) > 120:
                    return "open_shop", (172, 409)
            else:
                self.map_end = None
                if self.book and self.book[0]:
                    if marker := ui.hunt_marker(view):
                        return "hunt", marker
                    if not self.hunts_done and not self.hunt_checked and ui.count(view[394:418, 108:139], ui.RED) > 174:
                        return "guild", (122, 405)
            return move
        self.map_end = None
        if ui.mission_tab(view) is not None:
            return self._lobby(frame, view)
        if move := ui.deployment(view) or ui.day_action(view, self.focus):
            if move[0] in ("select", "train"):
                move = self._training(view, frame)
                if not move:
                    return None
            elif move[0] == "stats":
                if self.star_pending:
                    self.star_sessions += 1
                self.star_pending = False
                self.examined.clear()
            elif move[0] == "summary":
                self.bond_boost = False
                self.examined.clear()
            if move[0] in ("training", "train"):
                funds = self._numbers(frame, (350, 6, 461, 30))
                if len(funds) != 1:
                    return None
                # 料理和机缘的加价可以叠加，低于修行预留额先卖艺。
                if funds[0] < 1700:
                    return ("perform", (718, 260)) if move[0] == "training" else ("close_training", (779, 19))
            if move[0] == "deploy":
                if not self._stable("deploy", 1.3):
                    return None
                if ui.skip_available(view):
                    return "skip_battle", (725, 325)
            else:
                self.stage = None
            self.hunt_checked = False
            self._reset_shop()
            return move
        return self._lobby(frame, view)

    def _training(self, view, frame):
        # 冲分时尽早提升星临者的协助等级，增加出征带回的尤尼和属性。
        # 只在修行结算后计数，跳过未选中的过渡画面。
        current = ui.selected_training(view)
        if current is None:
            return None
        target = self.focus
        with_star = ui.starborn_support(view)
        # 心眼只需在选择结局前达到 S（800）。其他结局达成后，用返技路线冲分时才跨项追求总收益。
        if self.focus != 0 and self.book and all(self.book[:4]):
            if self.star_sessions < 10 and not self.bond_boost:
                if with_star:
                    target = current
                else:
                    self.examined[current] = 0
                    target = next((i for i in (self.focus, 0, 2, 1, 3) if i not in self.examined), self.focus)
            elif current == self.focus or self.focus in self.examined or self.bond_boost:
                target = self._best_training(frame, view, current, with_star)
        if target != current:
            return "select", (ui.TRAINING_X[target], 383)
        self.star_pending = with_star
        return "train", (ui.TRAINING_X[current], 364)

    def _best_training(self, frame, view, current, with_star):
        # 只在主项协助较弱时比较其他项目。情谊护符有效的当天优先同时培养更多益友。
        team = ui.assistants(view)
        boosted = ui.bond_training(view, current)
        if current not in self.examined:
            rates = self._numbers(frame, (687, 84, 774, 123))
            rate = next((r for r in rates if 40 <= r <= 3500), 100 + team * 18 + 75 * boosted)
            # 满级器材每次基础属性总和 32，未升级项目为 16。
            base = 32 if current == self.focus else 16
            growth = (base + team * 2) * rate / 100
            extra = 34 if self.bond_boost else 5
            self.examined[current] = growth + team * extra + (12 if with_star else 0)
            if current == self.focus and (rate >= 265 or (boosted and team >= 2)) and not self.bond_boost:
                return current
        for i in (self.focus, 0, 2, 1, 3):
            if i not in self.examined:
                return i
        return max(self.examined, key=self.examined.__getitem__)

    def _progress_reset(self):
        self.trial_ready = False
        self.hunt_checked = False
        self.hunt_offer = None
        self.hunts_done = False
        self.bond_boost = False
        self.star_sessions = 0
        self.star_pending = False
        self.examined = {}
        self.book = None
        self.book_count = None
        self.checked = {}
        self.ending_rewards_verified = False
        self.want_trial = False
        self.team_done = False
        self.party_snapshot = None
        self.party_still = 0
        self.started_at = None
        self.stage = None
        self.pending_reward = False

    def _stable(self, key, duration=0.72):
        if key != self.stage or self.started_at is None:
            self.stage = key
            self.started_at = self.active_time()
            return False
        return self.active_time() - self.started_at >= duration

    def _lobby(self, frame, view):
        if self.pending_reward:
            if ui.soul_card(view):
                return "soul", (781, 19)
            if ui.obtained(view):
                self.stage = None
                return "obtained", (400, 338)
        if ui.ending_rewards(view):
            if not self._stable("ending_rewards", 1.25):
                return None
            if found := self._read(frame, (287, 289, 648, 357), "claim"):
                self.pending_reward = True
                self.ending_rewards_verified = False
                return "ending_reward", self._center(found[0])
            if self.book and all(self.book[:4]) and all(self.checked.values()):
                # 首个奖励在插画底部，另外三项分别对应 2、3、5 个结局。心眼未开放时只核对前两栏。
                if not self._read(frame, (366, 340, 444, 366), "claimed"):
                    return None
                for x, required in ((478, 2), (544, 3), (611, 5)):
                    if sum(self.book) >= required and not self._read(
                        frame, (x - 31, 296, x + 31, 334), "milestone_complete"
                    ):
                        return None
                self.ending_rewards_verified = True
            if ui.count(view[142:165, 674:692]) > 8:
                self.pending_reward = False
                return "close_rewards", (683, 153)
            return None
        if (tab := ui.mission_tab(view)) is not None:
            if not self._stable(("missions", tab), 1):
                return None
            if ui.mission_ready(view, tab):
                self.pending_reward = True
                return "claim", (700, 101)
            self.pending_reward = False
            # 未完成和可领的条目会排在已领项之前。核对首项的对勾与下一项或已领文案。
            self.checked[tab] = ui.mission_claimed(view) and (
                ui.mission_claimed(view, 1) or bool(self._read(frame, (666, 82, 734, 121), "claimed"))
            )
            # 距离 SS 尚有差距时，也可用结局分加实战分提前拿到试炼奖励。
            if tab == 1 and not self.checked[1] and ui.mission_claimed(view, 2):
                target = self._read(frame, (331, 98, 419, 120))
                progress = self._numbers(frame, (331, 155, 422, 178))
                self.trial_ready = any(re.search(r"0\s*[/／]\s*1\b", b.name) for b in target) and (
                    ui.mission_claimed(view, 1) or bool(progress and progress[0] >= 14000)
                )
            if 0 not in self.checked or 1 not in self.checked:
                return "missions_tab", ((455 if tab == 0 else 345), 25)
            return "close_missions", (779, 19)
        if (book := ui.ending_book(view)) is not None:
            if self.book_count is not None and sum(book) != self.book_count:
                return None
            if not self._stable(("book", book), 1.2 if self.book_count is not None else 3.0):
                return None
            self.book = book
            self.info_set(self.tr("已解锁结局"), f"{sum(book)}/5")
            return "close_book", (779, 19)
        if ui.trial_records(view):
            if ui.full_archive(view):
                # 覆盖存档的确认界面和普通选档页共用同一组卡片。不能在此应用旧记录。
                return None
            if not self._stable("records", 1.1):
                return None
            if self.want_trial and not self.trial_attempted:
                scores = self._numbers(frame, (242, 303, 311, 327))
                if len(scores) != 1:
                    return None
                self.trial_score = scores[0]
                if self.trial_score < 13000 and not self.checked.get(0):
                    self.trial_attempted = True
                    return "close_records", (779, 19)
                # 只使用右下角的「应用结局」，不覆盖玩家已有的四个存档。
                return "apply_record", (685, 406)
            return "close_records", (779, 19)
        if ui.trial_menu(view):
            if not self._stable("trial", 1.0):
                return None
            if self.want_trial and not self.trial_attempted:
                return "trial_launch", (741, 356)
            return "leave_trial", (779, 19)
        if journey := ui.hub(view):
            if not self._stable("hub", 1.25):
                return None
            self.fighting = False
            self.opening = False
            if ui.count(view[403:418, 37:51], ui.RED) > 9:
                return "ending_rewards", (34, 420)
            if len(self.checked) < 2 or ui.count(view[403:418, 82:96], ui.RED) > 10:
                return "missions", (79, 420)
            if self.book is None:
                counts = self._numbers(frame, (733, 403, 783, 427))
                if len(counts) == 1 and counts[0] in range(6):
                    self.book_count = counts[0]
                return "book", (760, 414)
            if all(self.book[:4]) and (self.locked or self.book[4]):
                if all(self.checked.values()):
                    # 即使主页没有红点，也需核验结局奖励页的实际领取状态。
                    if not self.ending_rewards_verified:
                        return "ending_rewards", (34, 420)
                    return ("done" if self.book[4] else "locked"), (0, 0)
                if self.checked[0] or (self.trial_ready and not self.trial_attempted):
                    if self.ss_trial:
                        raise RuntimeError(self.tr("试炼结算后仍有未完成的奖励，请核对试炼记录。"))
                    self.trial_attempted = False
                    self.want_trial = True
                    return "trial", (674, 301)
            check_gate = all(self.book[:4]) and not self.book[4] and not self.locked
            if (
                self.book[0]
                and len(self.bonuses) < len(BONUSES)
                and not (check_gate and (self.checked[0] or self.trial_ready))
            ):
                return "friends", (634, 275)
            self.direction = next((i for i, done in enumerate(self.book) if not done), 2)
            if self.direction == 4 and self.locked:
                self.direction = 2
            self.focus = self.direction % 4
            return "journey", journey
        if ui.team_panel(view):
            if not self._stable("team", 0.8):
                return None
            header = self._read(frame, (128, 76, 493, 119))
            ratio = re.search(r"([2-6])\s*[/／]\s*([5-6])", "".join(b.name for b in header))
            if not ratio or ratio[1] != ratio[2]:
                if point := ui.team_add(view):
                    return "friend_add", point
                section = view[94:388, 521:763]
                self.party_still = self.party_still + 1 if ui.same_screen(self.party_snapshot, section) else 0
                if self.party_still < 3:
                    self.party_snapshot = section.copy()
                    return "team_scroll", (622, 278)
            self.team_done = True
            return "team_done", (758, 41)
        if selected := ui.selected_start(view):
            i, x, y = selected
            if not self._stable(("start", i), 1.0):
                return None
            if self.book is not None and self.direction != i:
                # 上次选择可能延迟生效，按图鉴重新进入，不能开始错误的修行方向。
                return "close_directions", (779, 19)
            self.direction = i
            self.focus = i % 4
            if i and not self.team_done:
                # 按钮随方向栏位平移，国服上方还有难度开关。只点当前详情栏内唯一的编队文字。
                buttons = self._read(frame, (220, 40, 780, 170), "formation_button")
                matches = [p for p in map(self._center, buttons) if abs(p[0] - x) < 95]
                return ("team", matches[0]) if len(matches) == 1 else None
            return "begin", (x, y)
        if ui.starting_choices(view):
            if not self._stable("directions", 1):
                return None
            if self.direction == 4 and ui.last_route_locked(view):
                # 最后一栏还有倒计时。确认后可在返技路线继续完成累计与分数目标。
                timer = self._read(frame, (683, 241, 772, 284))
                if not any(re.search(r"\d+[：:]\d{2}[：:]\d{2}", b.name) for b in timer):
                    return None
                self.locked = True
                self.info_set(self.tr("心眼开放倒计时"), timer[0].name)
                if self.checked.get(0) or (self.trial_ready and not self.trial_attempted):
                    return "close_directions", (779, 19)
                self.direction = self.focus = 2
            return "direction", (331 + 99 * self.direction, 206)
        # 主页被遮挡或离开后，下一次出现时重新计时。
        if self.stage == "hub":
            self.stage = None
        return None if self.pending_reward else self._navigate(frame, view)

    def _center(self, box):
        x, y = box.center()
        return round(x * 800 / self.width), round(y * 450 / self.height)

    def _advance(self, side):
        try:
            if side:
                self.send_key_down(side)
            try:
                self.send_key_down("w")
                self.sleep(0.38)
            finally:
                self.send_key_up("w")
        finally:
            if side:
                self.send_key_up(side)

    def _read(self, frame, rect, key=None):
        x, y, x2, y2 = rect
        area = self.box_of_screen(x / 800, y / 450, x2 / 800, y2 / 450)
        match = self.lang.chiyo.matchers_for_all_locales(key) if key else None
        return self.ocr(box=area, frame=frame, match=match)

    def _navigate(self, frame, view):
        if (
            ui.confirm_dialog(view)
            and self._read(frame, (220, 199, 584, 241), "event")
            and self._read(frame, (220, 199, 584, 241), "quest_prompt")
        ):
            self.opening = True
            return "go_to_quest", (521, 276)
        if ui.count(view[9:29, 766:789]) > 22 and self._read(frame, (35, 6, 155, 35), "activity_menu"):
            # 排除图标。标题可能被 OCR 拆成两段，只接受同一行的结果。
            rows = [self._center(box)[1] for box in self._read(frame, (35, 54, 193, 411), "event")]
            if not rows or max(rows) - min(rows) > 12:
                return None
            y = round(sum(rows) / len(rows))
            if ui.fraction(view[y - 11 : y + 11, 68:149], ui.RED) < 0.45:
                return "event", (83, y)
            return ("enter", (653, 350)) if ui.activity_banner(view) else None
        if (marker := ui.opening_marker(view)) and self._read(frame, (22, 102, 212, 144), "opening"):
            self.opening = True
            return "waypoint", marker
        if not (self.fighting or self.opening or self.in_event) and self._ui_page_appear_in_frame(page_main, frame):
            return "activity", (0, 0)
        return None

    def _friends(self, frame, view):
        balance = self._numbers(frame, (699, 6, 758, 31))
        panel = ui.bonus_panel(view)
        if self.upgrade:
            if not panel or panel[0] != self.upgrade[0] or len(balance) != 1:
                return None
            if balance[0] == self.upgrade[1] - self.upgrade[2]:
                self.upgrade = None
                self._confirm_payment()
                return None
            if balance[0] != self.upgrade[1]:
                return None
        if panel:
            i, (x, y), available = panel
            if available and len(balance) == 1:
                prices = (50,) if i < 2 else (300,) if i < 4 else (50, 100) if i == 4 else (50, 200)
                cost = self._numbers(frame, (x - 57, y - 9, x - 26, y + 10))
                if len(cost) == 1 and cost[0] in prices and balance[0] >= cost[0]:
                    offer = (i, balance[0], cost[0])
                    if self.upgrade and self.upgrade != offer:
                        return None
                    self.upgrade = offer
                    return "upgrade", (x + 35, y)
            if self.upgrade:
                return None
            self.bonuses.add(i)
            if not available:
                self.maxed_bonuses.add(i)
            if i in (4, 5, 6, 7, 11):
                return "friends_done", (779, 19)
            return "close_upgrade", (159, 317)
        if len(balance) != 1:
            return None
        if balance[0] >= 50:
            for i, point in enumerate(BONUSES):
                if 5 <= i <= 7 and not (self.book and self.book[(2, 1, 3)[i - 5]]):
                    continue
                if i >= 8 and not (self.book and self.book[0]):
                    continue
                if i not in self.bonuses:
                    return "bonus", point
        self.bonuses.update(range(len(BONUSES)))
        return "friends_done", (779, 19)

    @staticmethod
    def _price_matches(price, bases):
        # 游历带来的九五折等优惠只作用于立即支付的部分，赊购物品另核对欠款。
        # 常驻九五折可与随机商店优惠叠加，例如 750 按九五折和八五折叠加会显示 605。
        return any(
            price == base * member * promo // 10000
            for base in bases
            for member in (100, 95)
            for promo in (100, 90, 85, 80)
        )

    def _guild(self, frame, view):
        balance = self._numbers(frame, (343, 11, 468, 32))
        if len(balance) != 1:
            return None
        available = [i for i in ui.available_hunts(view) if ui.DEPOSITS[i] <= balance[0]]
        if ui.hunt_details(view):
            for i in available:
                if not ui.hunt_selected(view, i):
                    continue
                cost = self._numbers(frame, (727, 403, 770, 427))
                if len(cost) != 1 or not self._price_matches(cost[0], (ui.DEPOSITS[i],)):
                    return None
                price = cost[0]
                offer = (i, balance[0], price)
                if self.hunt_offer and offer != self.hunt_offer:
                    return None
                self.hunt_offer = offer
                return "pass_buy", (664, 415)
            return None
        if self.hunt_offer:
            return None
        if available:
            return "hunt_select", ui.HUNTS[available[0]]
        self.hunts_done = ui.all_hunts_complete(view)
        self.hunt_checked = True
        return "guild_done", (779, 19)

    def _shop(self, frame, view):
        tab = ui.shop_tab(view)
        if tab is None:
            self.stage = None
            return None
        if self.purchase and tab != self.purchase[0]:
            self.purchase_item = None
            return None
        money = self._numbers(frame, (700, 9, 771, 31))
        if len(money) != 1:
            self.stage = None
            return None
        cash = money[0]
        if self.purchase:
            _, point, before, price = self.purchase
            if cash == before - price:
                self.bought.add((tab, point, price))
                if tab == 1 and self._price_matches(price, (2000,)):
                    self.bond_boost = True
                if tab == 0:
                    self.pages.add(0)
                    if point[1] > 300:
                        self.pages.add("dessert")
                self.purchase = None
                self.purchase_item = None
                self._confirm_payment()
                # 扣款与货架刷新可能不在同一帧，不能用结算帧继续购买。
                return None
            # 一旦余额、来源或商品有变化，只核对原单。即使随后又读到旧余额也不能补发。
            if cash != before or not ui.same_screen(self.purchase_item, ui.shop_item(view, point)):
                self.purchase_item = None
                return None
        if cash < (3100 if tab == 0 else 6400):
            self.shopped = True
            return "leave_shop", (663, 414)

        for point, price in self._shop_offers(frame, view, tab, cash):
            # 列表可能先枚举已售罄的邻格。待确认时只复核原格，不能改买其他商品。
            if self.purchase and point != self.purchase[1]:
                continue
            # 刚扣款时可能还显示旧商品。同一器材升到下一档后须重新核对新价格和余款。
            if (tab, point, price) in self.bought:
                if tab == 2 and not self._stable(("equipment_refresh", point, price), 2.1):
                    return None
                continue
            order = (tab, point, cash, price)
            if self.purchase and self.purchase != order:
                break
            x, y = point
            # 限购或售罄遮罩下仍可能看见购买按钮。只核对本格，邻格的文字不能阻止购买。
            if self._read(frame, (x - 171, y - 56, x + 46, y - 13), "shop_unavailable"):
                continue
            if not self.purchase:
                self.purchase = order
                self.purchase_item = ui.shop_item(view, point).copy()
            return "buy", point
        if self.purchase:
            # 新等级、变价或按钮消失都可能早于扣款。保留待确认记录，由主循环限制总等待时间。
            self.purchase_item = None
            return None
        if tab == 0 and "dessert" not in self.pages:
            self.pages.add(0)
            panel = view[100:379, 306:739]
            if not ui.same_screen(self.food_panel, panel):
                self.food_panel = panel.copy()
                self.stage = None
            if not self._stable("food_scroll", 2.1):
                return "food_scroll", (603, 252)
            self.pages.add("dessert")
        self.pages.add(tab)
        missing = []
        next_tab = None
        for target, action, x in ((2, "equipment_tab", 604), (1, "paint_tab", 481)):
            if target in self.pages or (target == 2 and cash <= 7300):
                continue
            visible = ui.shop_tab_visible(view, target)
            if visible is None:
                self.stage = None
                return None
            if visible:
                next_tab = action, (x, 64)
                break
            missing.append(target)
        # 只在同一摊位连续看到相同空栏时跳过，不能把尚未切到的页签记为已购物。
        if missing and not self._stable(("empty_shop_tabs", tab, tuple(missing)), 2.5):
            return None
        if next_tab:
            if not missing:
                self.stage = None
            return next_tab
        self.shopped = True
        return "leave_shop", (663, 414)

    def _shop_offers(self, frame, view, tab, cash):
        """按当前画面重新选择可购买的商品并核价，包括器材的分期余款。"""
        if tab == 0 and tab not in self.pages:
            sp = self._numbers(frame, (151, 164, 191, 182))
            if len(sp) == 1 and sp[0] <= 96:
                dishes = []
                for x, y in ui.meals(view):
                    price = self._numbers(frame, (x - 162, y - 10, x - 92, y + 10))
                    if len(price) == 1 and self._price_matches(price[0], (750, 900, 1050, 1200, 1350, 1500)):
                        dishes.append((price[0], (x, y)))
                for price, point in sorted(dishes, reverse=True):
                    yield point, price
        if tab == 0 and "dessert" not in self.pages:
            for x, y in ui.desserts(view):
                price = self._numbers(frame, (x - 173, y - 10, x - 88, y + 11))
                if len(price) == 1 and self._price_matches(price[0], (450, 600, 750, 900)):
                    yield (x, y), price[0]
        if tab == 2 and tab not in self.pages and cash > 7300:
            if point := ui.equipment(view, self.focus):
                x, y = point
                price = self._numbers(frame, (x - 169, y - 13, x - 90, y))
                debt = self._numbers(frame, (x - 169, y - 1, x - 111, y + 12))
                if len(price) == 1 and any(
                    self._price_matches(price[0], (base,)) and debt == [base * 3 // 2]
                    for base in (400, 1200, 2000, 2800)
                ):
                    yield point, price[0]
            elif cash >= 20500 and (point := ui.oil(view, self.focus)):
                x, y = point
                price = self._numbers(frame, (x - 174, y - 11, x - 82, y + 12))
                if len(price) == 1 and self._price_matches(price[0], (3200,)):
                    yield point, price[0]
        if tab == 1 and tab not in self.pages:
            if cash >= 7200:
                for x, y in ui.charms(view):
                    price = self._numbers(frame, (x - 174, y - 11, x - 82, y + 12))
                    if len(price) == 1 and self._price_matches(price[0], (2000,)):
                        desc = self._read(frame, (x - 65, y - 56, x + 53, y - 12))
                        if any(re.search(r"300\s*[%％]", b.name) for b in desc):
                            yield (x, y), price[0]
            attrs = self._numbers(frame, (42, 225, 205, 244))
            offers = dict(ui.paint_offers(view))
            if len(attrs) == 4:
                for i in dict.fromkeys((self.focus, 0, 1, 3, 2)):
                    if i not in offers or (i != self.focus and cash < 10300):
                        continue
                    x, y = offers[i]
                    price = self._numbers(frame, (x - 174, y - 11, x - 82, y + 12))
                    if len(price) == 1 and self._price_matches(price[0], (1600,)):
                        yield (x, y), price[0]

    def _numbers(self, frame, rect):
        boxes = self._read(frame, rect)
        values = []
        for box in sorted(boxes, key=lambda b: b.x):
            # 游历时的支出可以使尤尼变成负数。
            match = re.search(r"([-−－]?)\s*(\d+)", box.name)
            if match:
                values.append((-1 if match[1] else 1) * int(match[2]))
        return values
