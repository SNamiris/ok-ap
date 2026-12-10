"""从家园出生点前往栗栗花小铺，选齐每日限购种子后统一结算。"""

from contextlib import ExitStack

from ok import WaitFailedException

from src.core.base_game_task import BaseGameTask
from src.data.feature_list import FeatureList as F
from src.data.page import page_claim_popup
from src.icons import Icons
from src.image import seed_shop as shop

SEEDS = {
    "金麦种子": F.seed_shop_wheat,
    "新月薯种子": F.seed_shop_potato,
    "丰盈玉米种子": F.seed_shop_corn,
    "脆心红萝种子": F.seed_shop_carrot,
    "红茄种子": F.seed_shop_tomato,
    "糖心包菜种子": F.seed_shop_cabbage,
    "狼椒种子": F.seed_shop_pepper,
    "水灵瓜种子": F.seed_shop_melon,
    "金沙南瓜种子": F.seed_shop_pumpkin,
    "派派种子": F.seed_shop_pie,
    "月麻种子": F.seed_shop_flax,
    "云棉种子": F.seed_shop_cotton,
}


class SeedShopTask(BaseGameTask):
    def __init__(self, *args, **kwargs):
        super().__init__(*args, **kwargs)
        self.name = "自动买种子"
        self.description = "自动进家园，按每日剩余限额批量购买勾选的种子。已在家园时会先退出再进入。"
        self.icon = Icons.Task
        self.default_config.update(dict.fromkeys(SEEDS, False))

    def should_ensure_main_on_start(self):
        return bool(self._requested()) and super().should_ensure_main_on_start()

    def _requested(self):
        config = self.config if self.config is not None else self.default_config
        return [name for name in SEEDS if config.get(name) is True]

    def _click(self, target):
        if not target or not self.click(target):
            raise WaitFailedException(self.tr("点击失败，已停止购买。"))

    def _switch_home(self, *, entering_only=False):
        """H 的确认框直接说明当前是在家园内还是家园外。仅确认识别到的进出家园提示。"""
        self.send_key("h", down_time=0.09)
        error = WaitFailedException(self.tr("无法确认进出家园的提示。"))
        for frame in self.loop(time_out=10, raise_if_time_out=error):
            confirm = self.find_one(F.confirm_button_2, box=self.box_of_screen(0.565, 0.58, 0.61, 0.65), frame=frame)
            if not confirm:
                continue
            prompt = (0.27, 0.43, 0.73, 0.56)
            entering = bool(self._map_text(frame, "enter_home", prompt))
            if not entering and (entering_only or not self._map_text(frame, "leave_home", prompt)):
                continue
            self._click(confirm)
            # 确认后旧场景的主界面可能仍显示数秒。看到加载页后才能用主界面判断到达。
            loading_error = WaitFailedException(self.tr("进出家园后未检测到加载画面，已停止移动。"))
            for transition in self.loop(time_out=30, raise_if_time_out=loading_error):
                if self.is_loading_screen(transition):
                    break
                self.sleep(0.1)
            self._wait_arrival_hud()
            return entering

    def _open_shop(self):
        if not self._switch_home():
            self._switch_home(entering_only=True)

        # 只在第一条交互为商店时按 F，避免选中同一 NPC 的普通对话。
        error = WaitFailedException(self.tr("未找到栗栗花小铺的交互图标。"))
        with ExitStack() as keys:
            for key in ("w", "d"):
                keys.callback(self.send_key_up, key)
                self.send_key_down(key)
            for frame in self.loop(time_out=1.8, raise_if_time_out=error):
                if self.find_one(F.seed_shop_interact, frame=frame, threshold=0.84):
                    break
        self._interact()

    def _interact(self):
        # 提示会在角色停稳前出现，此时按 F 可能被游戏忽略。重试前再次检查交互图标。
        self.sleep(0.35)
        next_press = 0
        for frame in self.loop(
            time_out=10, raise_if_time_out=WaitFailedException(self.tr("未能打开小铺或开启批量购买。"))
        ):
            if self._shop_visible(frame):
                return
            if self.active_time() >= next_press and self.find_one(F.seed_shop_interact, frame=frame, threshold=0.84):
                self.send_key("f", down_time=0.09)
                next_press = self.active_time() + 1.5

    def _shop_visible(self, frame):
        return bool(self.find_one(F.seed_shop_logo, frame=frame, threshold=0.85))

    def _buy_button(self, frame):
        # 略过圆角外透出的场景，避免深色背景被识别成按钮文字。
        return self.find_button(shop.region(frame, 1550, 985, 1772, 1027), frame=frame, thresholds=shop.BUY_BUTTON)

    def _quantity_control(self, frame):
        return self.find_one(F.seed_shop_plus, frame=frame, use_gray_scale=True, threshold=0.8)

    def _selected(self, frame):
        return {
            slot
            for slot in shop.SLOTS
            if self.find_one(F.seed_shop_selected, box=shop.selection_box(frame, slot), frame=frame, threshold=0.85)
        }

    def _prepare_batch(self):
        switched = False
        error = WaitFailedException(self.tr("未能打开小铺或开启批量购买。"))
        for frame in self.loop(time_out=15, raise_if_time_out=error):
            if not self._shop_visible(frame):
                continue
            enabled = shop.batch_enabled(frame)
            if enabled is None:
                continue
            if self._buy_button(frame) or self._quantity_control(frame) or self._selected(frame):
                raise WaitFailedException(self.tr("小铺已有待购买商品，请清空后重试。"))
            if not enabled:
                if not switched:
                    self._click(shop.region(frame, 634, 990, 698, 1014))
                    switched = True
                continue
            if not shop.cards_loaded(frame):
                continue
            if not self.wait_ui_stable(box=shop.region(frame, 99, 257, 796, 943), refresh_interval=0.15):
                continue
            frame = self.next_frame()
            if not self._cart_matches(frame, {}):
                raise error
            if shop.cards_loaded(frame) and (stock := self._read_stock(frame)) is not None:
                return stock

    def _read_stock(self, frame):
        """逐格识别有每日限购条的商品。仍有未识别或重复的卡片时等待下一帧。"""
        stock = {}
        for slot in shop.SLOTS:
            if not shop.daily_card(frame, slot):
                continue
            box = shop.icon_box(frame, slot)
            names = [name for name, icon in SEEDS.items() if self.find_one(icon, box=box, frame=frame, threshold=0.85)]
            if len(names) != 1 or names[0] in stock:
                return None
            stock[names[0]] = slot
        return stock

    def _matches_seed(self, frame, slot, name):
        return shop.daily_card(frame, slot) and self.find_one(
            SEEDS[name], box=shop.icon_box(frame, slot), frame=frame, threshold=0.85
        )

    def _cart_matches(self, frame, cart):
        return (
            self._shop_visible(frame)
            and shop.batch_enabled(frame) is True
            and self._selected(frame) == set(cart)
            and all(
                self._matches_seed(frame, slot, name) and shop.same_quantity(frame, slot, mark)
                for slot, (name, mark) in cart.items()
            )
            and bool(cart) == bool(self._quantity_control(frame))
            and bool(cart) == bool(self._buy_button(frame))
        )

    def _add_seed(self, frame, slot, name, cart):
        error = WaitFailedException(self.tr("无法核对商品或最大数量，已停止购买。"))
        if not self._cart_matches(frame, cart) or not (card := self._matches_seed(frame, slot, name)):
            raise error
        self._click(card)
        retry_at = self.active_time() + 1
        pressed_max = False
        for frame in self.loop(time_out=8, raise_if_time_out=error):
            if not self._shop_visible(frame) or shop.batch_enabled(frame) is not True:
                continue
            selected = self._selected(frame)
            card = self._matches_seed(frame, slot, name)
            if not card:
                continue
            # 游戏有时会忽略紧接 MAX 的下一次点选。仅当原购物清单未变时重试选卡。
            if selected == set(cart) and not pressed_max:
                if self.active_time() >= retry_at and self._cart_matches(frame, cart):
                    self._click(card)
                    retry_at = self.active_time() + 1
                continue
            if selected != set(cart) | {slot}:
                continue
            if not self._quantity_control(frame):
                continue
            at_maximum = shop.at_maximum(frame)
            if not pressed_max or (not at_maximum and self.active_time() >= retry_at):
                self._click(shop.region(frame, 1713, 900, 1744, 931))
                pressed_max = True
                retry_at = self.active_time() + 1
                # 等详情和卡片刷新，避免沿用上一件商品的灰色加号。
                self.sleep(0.25)
                continue
            if at_maximum and (mark := shop.quantity_mark(frame, slot)) is not None:
                cart[slot] = (name, mark)
                return

    def _checkout(self, cart):
        frame = self.next_frame()
        if not cart or not self._cart_matches(frame, cart) or not shop.at_maximum(frame):
            raise WaitFailedException(self.tr("结算前商品或数量发生变化，已取消付款。"))
        self._click(self._buy_button(frame))
        # 付款不可重试。只有看到实际获得物品的弹窗才记录成功。
        error = WaitFailedException(self.tr("已点击购买但未确认到账，请检查背包后再运行。"))
        for frame in self.loop(time_out=15, raise_if_time_out=error):
            if self._ui_page_appear_in_frame(page_claim_popup, frame):
                self.info_set(self.tr("已购买种子"), ", ".join(self.tr(name) for name, _ in cart.values()))
                return

    def run(self):
        requested = self._requested()
        if not requested:
            self.log_info(self.tr("请先勾选要购买的种子。"))
            return
        self._open_shop()
        stock = self._prepare_batch()
        cart = {}
        skipped = []
        for name in requested:
            if name not in stock:
                skipped.append(self.tr(name))
                continue
            self._add_seed(self.next_frame(), stock[name], name, cart)
        if skipped:
            self.info_set(self.tr("未找到可购买的种子"), ", ".join(skipped))
        if cart:
            self._checkout(cart)
        for frame in self.loop(time_out=8):
            if self._shop_visible(frame):
                self.send_key("esc")
                self._wait_arrival_hud()
                return
            if cart and self._ui_page_appear_in_frame(page_claim_popup, frame):
                self._click(self.safe_box)
                self.sleep(0.3)
