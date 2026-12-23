from __future__ import annotations

import collections
import traceback
from collections.abc import Callable, Sequence
from typing import TYPE_CHECKING, ClassVar, TypedDict

from src.data.feature_list import FeatureList
from src.image.frame_processes import make_hsv_isolator
from src.image.hsv_config import HSVRange

if TYPE_CHECKING:
    import numpy as np
    from ok import Box

    from src.core.base_mixin._typing import TaskMixinBase
    from src.core.detector import Hit


class PageCheckKwargs(TypedDict, total=False):
    mask_function: Callable[[np.ndarray], np.ndarray]
    use_gray_scale: bool
    threshold: float
    horizontal_variance: float
    vertical_variance: float
    box: Box


type PageCheckFeature = FeatureList | str | Sequence[FeatureList | str]
type PageAction = Callable[[TaskMixinBase], object] | Box | Hit | str | int | float | list[Box]


class PageNotFoundError(Exception):
    """当前画面持续未匹配到任何已注册的 Page 拓扑节点时抛出。"""

    def __init__(self, message: str = "Unknown page.", *, frame: np.ndarray | None = None):
        super().__init__(message)
        # 只对导航刚核验过的这一帧尝试恢复，不能把旧页面的超时套到切页后的新画面上。
        self.frame = frame


class Page:
    """页面定义与寻路拓扑节点。

    类属性 `all_pages` 静态保存所有预构建的页面实例。
    声明所有页面与调用 `link` 记录边后，需手动调用 `Page.build()` 正式构建静态图。
    """

    all_pages: ClassVar[dict[str, Page]] = {}

    @classmethod
    def get(cls, name_or_page: Page | str) -> Page:
        """根据名称或实例获取已注册的 Page。

        Args:
            name_or_page: Page 实例或页面名称字符串。

        Returns:
            Page: 对应的页面实例。

        Raises:
            KeyError: 页面未注册。
        """
        if isinstance(name_or_page, Page):
            return name_or_page
        if name_or_page in cls.all_pages:
            return cls.all_pages[name_or_page]
        raise KeyError(f"Page '{name_or_page}' not found. Registered pages: {list(cls.all_pages.keys())}")

    @classmethod
    def clear_connection(cls) -> None:
        """清除所有页面上的 parent 寻路指针。"""
        for page in cls.all_pages.values():
            page.parent = None

    @classmethod
    def clear_all_pages(cls) -> None:
        """清空全局页面注册表及拓扑连接（主要供测试隔离使用）。"""
        for page in cls.all_pages.values():
            page._pending_links.clear()
            page.links.clear()
            page.parent = None
        cls.all_pages.clear()

    @classmethod
    def build(cls) -> None:
        """正式建立所有 Page 之间的静态拓扑图。

        在所有 Page 实例化并完成 `link(...)` 边声明后手动调用。
        将解析所有预先记录的边（无论目标页面是晚于源页面定义还是以字符串形式引用），
        并填充每个 Page 的 `links` 映射。
        """
        for page in cls.all_pages.values():
            page.links.clear()

        for page in cls.all_pages.values():
            for button, destination, back_button in page._pending_links:
                try:
                    dest_page = cls.get(destination)
                except KeyError as exc:
                    raise KeyError(
                        f"Failed to build link from '{page.name}' to '{destination}': "
                        f"destination page is not registered."
                    ) from exc
                page.links[dest_page] = button
                if back_button is not None:
                    dest_page.links[page] = back_button

    @classmethod
    def dump_graph(cls) -> dict[str, dict[str, PageAction]]:
        """导出当前拓扑图结构的字典形式，便于调试与校验。"""
        graph: dict[str, dict[str, PageAction]] = {}
        for name, page in cls.all_pages.items():
            graph[name] = {dst.name: btn for dst, btn in page.links.items()}
        return graph

    @classmethod
    def validate_graph(cls) -> list[str]:
        """校验拓扑图的完整性与有效性，返回发现的潜在问题列表。"""
        issues: list[str] = []
        for name, page in cls.all_pages.items():
            if page.check_feature is None:
                issues.append(f"Page '{name}' has no check_feature.")
            if not page.links:
                issues.append(f"Page '{name}' has no outgoing links.")
        return issues

    @classmethod
    def init_connection(cls, destination: Page | str) -> None:
        """初始化页面间的 BFS 寻路连接。

        从目标页面开始反向广度优先搜索，为所有可达页面建立
        指向最短路径下一跳页面的 parent 指针。

        Args:
            destination: 目标页面实例或页面名称。
        """
        dest_page = cls.get(destination)
        cls.clear_connection()

        queue: collections.deque[Page] = collections.deque([dest_page])
        visited: set[Page] = {dest_page}

        while queue:
            current = queue.popleft()
            for page in cls.all_pages.values():
                if page in visited:
                    continue
                if current in page.links:
                    page.parent = current
                    visited.add(page)
                    queue.append(page)

    @classmethod
    def iter_pages(cls):
        """遍历所有已注册的页面。"""
        return cls.all_pages.values()

    @classmethod
    def iter_check_features(cls):
        """遍历所有页面的检查特征。"""
        for page in cls.all_pages.values():
            if page.check_feature is not None:
                yield page.check_feature

    def __init__(
        self,
        check_feature: PageCheckFeature | None = None,
        check_kwargs: PageCheckKwargs | None = None,
        name: str | None = None,
        relative_box: tuple[float, float, float, float] | None = None,
    ):
        self.check_feature = check_feature
        self.check_kwargs: PageCheckKwargs = check_kwargs if check_kwargs is not None else {}
        self.relative_box = relative_box
        self.links: dict[Page, PageAction] = {}
        self._pending_links: list[tuple[PageAction, Page | str, PageAction | None]] = []
        self.parent: Page | None = None

        if name is not None:
            self.name = name
        else:
            self.name = self._resolve_caller_name()

        Page.all_pages[self.name] = self

    @staticmethod
    def _resolve_caller_name() -> str:
        """尝试从调用栈中解析赋值变量名作为页面名称（兜底保证不崩溃）。"""
        try:
            frames = traceback.extract_stack()
            # 倒数第 1 帧为当前方法，倒数第 2 帧为 __init__，倒数第 3 帧为实例化处
            if len(frames) >= 3 and frames[-3].line:
                line = frames[-3].line
                eq_idx = line.find("=")
                if eq_idx != -1:
                    candidate = line[:eq_idx].strip()
                    if ":" in candidate:
                        candidate = candidate.split(":", 1)[0].strip()
                    if candidate.isidentifier():
                        return candidate
        except Exception:
            pass
        return f"page_{id(object())}"

    def __eq__(self, other: object) -> bool:
        if not isinstance(other, Page):
            return False
        return self.name == other.name

    def __hash__(self) -> int:
        return hash(self.name)

    def __repr__(self) -> str:
        return f"Page({self.name})"

    def __str__(self) -> str:
        return self.name

    def link(
        self,
        button: PageAction,
        destination: Page | str,
        back_button: PageAction | None = None,
    ) -> Page:
        """记录从当前页面前往 destination 的导航动作，支持链式调用。

        此方法仅负责记录边信息。待所有 Page 注册完成后，
        需手动调用 `Page.build()` 解析并正式建立拓扑图。

        Args:
            button: 点击目标（Box、特征名称、坐标或以 task 为参数的回调函数）。
            destination: 目标页面实例或页面名称（可引用尚未定义的 Page 名称）。
            back_button: 可选的反向返回动作。

        Returns:
            Page: 当前页面实例（self），支持链式调用。
        """
        self._pending_links.append((button, destination, back_button))
        return self


def _send_key(key):
    return lambda task: task.send_key(key)


def _click_box(x, y, to_x, to_y):
    return lambda task: task.click(task.box_of_screen(x, y, to_x, to_y))


# 主界面由 UIMixin 在标注位置对图标和画面使用相同的白色强度转换。
page_main = Page(FeatureList.char_button, check_kwargs={"threshold": 0.85})

# menu
page_menu = Page(
    FeatureList.menu_backpack,
    check_kwargs={"mask_function": make_hsv_isolator(HSVRange.WHITE, invert=False)},
    relative_box=(0.55, 0.85, 0.65, 0.95),
)
page_main.link(_send_key("esc"), page_menu, back_button=_send_key("esc"))

# home
page_home = Page(FeatureList.home_kibo_manage)
page_menu.link(_click_box(0.2932, 0.8861, 0.3099, 0.9204), page_home, back_button=_send_key("esc"))

# 后续任务可按 Esc 逐级返回：种子仓库 → 耕作小屋 → 家园中枢。
page_home_farm_hut = Page(FeatureList.home_seed_manage).link(_send_key("esc"), page_home)
page_home_seed_storage = Page(FeatureList.home_seed_storage).link(_send_key("esc"), page_home_farm_hut)

# 建筑只能由业务按目标选入，导航只负责逐层退出。队列折角在详情页位置固定，
# 扩大搜索范围会误匹配商店、邮件等页面的卡片边缘。
page_home_buildings = Page(FeatureList.home_building_check).link(_send_key("esc"), page_home)
page_home_building_detail = Page(FeatureList.home_production_queue, check_kwargs={"threshold": 0.94}).link(
    _send_key("esc"), page_home_buildings
)

# page_home_order
page_home_order = Page(FeatureList.home_order_sell)
page_home.link(_click_box(0.7917, 0.8769, 0.8130, 0.9120), page_home_order, back_button=_send_key("esc"))

# commission
page_commission = Page(FeatureList.commission_check)
page_main.link(_send_key("f4"), page_commission, _send_key("esc"))

# commission_daily
page_commission_daily_material = Page(FeatureList.commission_daily_material_check).link(
    _send_key("esc"), page_commission
)
page_commission_daily_boss = Page(FeatureList.commission_daily_boss_check).link(_send_key("esc"), page_commission)
page_commission_daily_equipment = Page(FeatureList.commission_daily_equipment_check).link(
    _send_key("esc"), page_commission
)
page_commission.link(_click_box(0.6635, 0.6713, 0.7042, 0.7074), page_commission_daily_material)
page_commission_daily_boss.link(_click_box(0.3000, 0.9398, 0.3208, 0.9565), page_commission_daily_material)
page_commission_daily_equipment.link(_click_box(0.3000, 0.9398, 0.3208, 0.9565), page_commission_daily_material)
page_commission_daily_material.link(_click_box(0.4932, 0.9361, 0.5146, 0.9602), page_commission_daily_boss)
page_commission_daily_equipment.link(_click_box(0.4932, 0.9361, 0.5146, 0.9602), page_commission_daily_boss)
page_commission_daily_material.link(_click_box(0.6885, 0.9389, 0.7089, 0.9593), page_commission_daily_equipment)
page_commission_daily_boss.link(_click_box(0.6885, 0.9389, 0.7089, 0.9593), page_commission_daily_equipment)

# 空邮箱会隐藏底部按钮。保留按钮匹配，兼容左栏「全部邮件」未选中的情况。
page_mail = Page(
    [FeatureList.mail_all_icon, FeatureList.mail_button_claim_all],
    check_kwargs={"mask_function": make_hsv_isolator(HSVRange.WHITE, invert=False)},
)
page_menu.link(_click_box(0.1401, 0.0972, 0.1563, 0.1194), page_mail, back_button=_send_key("esc"))

# shop
page_shop = Page(
    FeatureList.shop_check, check_kwargs={"mask_function": make_hsv_isolator(HSVRange.WHITE, invert=False)}
)
page_main.link(_send_key("f6"), page_shop, _send_key("esc"))

# active
page_active = Page(FeatureList.active_check)
page_main.link(_send_key("f5"), page_active, _send_key("esc"))

# big_month_card
# 中日文页签的图标横坐标不同；每个标记围绕自己的标注位置搜索。
page_big_month_card = Page(
    [FeatureList.big_month_card_task_check, FeatureList.big_month_card_reward_check, FeatureList.big_month_card_check],
    check_kwargs={"horizontal_variance": 0.016, "vertical_variance": 0.005},
)
page_main.link(_send_key("f2"), page_big_month_card, _send_key("esc"))

# login
_click_bottom_blank = _click_box(0.4786, 0.8722, 0.5245, 0.9120)
page_login = Page(
    FeatureList.login_setting,
    check_kwargs={"mask_function": make_hsv_isolator(HSVRange.WHITE, invert=False), "threshold": 0.65},
    relative_box=(0.92, 0.35, 0.99, 0.85),
).link(_click_bottom_blank, page_main)
page_claim_popup = Page(FeatureList.claim_popup, check_kwargs={"threshold": 0.97}).link(_click_bottom_blank, page_main)
page_small_month_card = Page(FeatureList.small_month_card).link(_click_bottom_blank, page_claim_popup)


Page.build()
