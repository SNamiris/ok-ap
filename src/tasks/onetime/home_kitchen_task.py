"""料理铺按队列优先级连续排产，工位满或队列耗尽后结束。"""

from __future__ import annotations

from src.core.config_migration import kitchen_queue_with_quality
from src.data.feature_list import FeatureList
from src.icons import Icons
from src.tasks.onetime.home_recipe_task import HomeRecipeTask, RecipeChoice

# 队列保存稳定的模板名。配方底色与右侧的食材品质是两套独立信息。
DISHES = {
    FeatureList.food_tomato_juice: "紫色 · 红茄汁",
    FeatureList.food_tomato_meatballs: "紫色 · 茄红肉丸",
    FeatureList.food_tomato_pasta: "紫色 · 浓郁茄汁烩面",
    FeatureList.food_harvest_blessing: "紫色 · 丰获恩典",
    FeatureList.food_pumpkin_jack_cake: "紫色 · 南瓜杰克蛋糕",
    FeatureList.food_pearl_mashed_potatoes: "紫色 · 珍珠薯泥",
    FeatureList.food_warm_stew: "金色 · 暖洋洋炖菜",
    FeatureList.food_golden_wheat_ham_sandwich: "金色 · 金麦腿扒千层",
}

_RECENT = (0.291, 0.169)
_ALL = (0.366, 0.169)
_PREFERENCE = (0.638, 0.490, 0.736, 0.523)
_TOGGLE = (2612 / 3840, 1095 / 2160)  # 「优先高/低品质食材」中第三个字的中心
_MAX = (0.865, 0.754)


class HomeKitchenTask(HomeRecipeTask):
    config_value_migrations = {"料理队列": kitchen_queue_with_quality}
    building_feature = FeatureList.home_building_kitchen
    BUILDING_KEY = "kitchen"
    NOT_FOUND = "未在建筑管理中找到料理铺。"
    RECIPES = DISHES
    TABS = (_RECENT, _ALL)
    MAX_BUTTON = _MAX

    @property
    def recipe_lang(self):
        return self.lang.home_kitchen

    def __init__(self, *args, **kwargs):
        super().__init__(*args, **kwargs)
        self.name = "料理生产"
        self.description = "在料理铺按顺序制作料理，工位满或队列执行一遍后结束。"
        self.icon = Icons.Task
        self.default_config = {"料理队列": []}
        self.sub_task_default_config = self.default_config
        self.config_type = {
            "料理队列": {
                "type": "kitchen_queue",
                "options_provider": self.choices,
                "option_labels": {"high": "优先高品质", "low": "优先低品质"},
            }
        }
        self.config_description = {
            "料理队列": "每行单独选择食材品质。每批取 MAX，成功后继续做同一道，连续两次未开工才换下一道。"
        }

    def _configured_recipes(self):
        values = self._production_config("料理队列")
        if not isinstance(values, (list, tuple)) or not values:
            raise ValueError(self.tr("请先添加料理。"))
        dishes = []
        for index, value in enumerate(values, 1):
            key, separator, quality = value.partition(":") if isinstance(value, str) else ("", "", "")
            if key not in DISHES or (separator and quality not in ("high", "low")):
                raise ValueError(self.tr("请为队列第 {number} 项选择料理。").format(number=index))
            dishes.append(RecipeChoice(FeatureList(key), quality != "low"))
        return dishes

    def _queue_error(self):
        return RuntimeError(self.tr("无法确认料理铺工位，请检查游戏画面和生产队列。"))

    def _quality(self, frame) -> bool | None:
        words = self._words(frame, _PREFERENCE)
        states = {
            high
            for high, key in ((True, "high"), (False, "low"))
            if any(self._matches(key, word.name, module=self.lang.home_kitchen) for word in words)
        }
        return states.pop() if len(states) == 1 else None

    def _wait_quality(self, dish, expected=None):
        for frame in self.loop(2, raise_if_time_out=False):
            if self._queue_visible(frame, dish):
                high = self._quality(frame)
                if high is not None and (expected is None or high == expected):
                    return high
            self.sleep(0.1)
        return None

    def _refresh_ingredients(self, dish, prefer_high: bool):
        current = self._wait_quality(dish)
        if current is None:
            return False
        # 先校正初始偏好，然后完整走一次高→低→高（或低→高→低）。两次点击之间等游戏响应。
        cycle = (not prefer_high, prefer_high)
        if current != prefer_high:
            cycle = (prefer_high, *cycle)
        for expected in cycle:
            self._tap(*_TOGGLE)
            if self._wait_quality(dish, expected) is None:
                return False
        return True

    def _prepare_choice(self, choice):
        return self._refresh_ingredients(choice.recipe, choice.prefer_high)

    def _choice_ready(self, frame, choice):
        return super()._choice_ready(frame, choice) and self._quality(frame) == choice.prefer_high
