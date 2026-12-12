"""按优先级制作工作室「商品」页的配方。"""

from src.data.feature_list import FeatureList
from src.icons import Icons
from src.tasks.onetime.home_recipe_task import HomeRecipeTask, RecipeChoice

# 按游戏中的排列顺序显示。底色表示商品稀有度，工作室没有料理的食材品质开关。
GOODS = {
    FeatureList.goods_softwood_plank: "白色 · 软木板",
    FeatureList.goods_chick_carving: "绿色 · 苗鸡木雕",
    FeatureList.goods_wolf_figurine: "绿色 · 迷你狼神石俑",
    FeatureList.goods_leather_ornament: "绿色 · 皮制加多利摆件",
    FeatureList.goods_wind_chime: "绿色 · 浮音风铃",
    FeatureList.goods_cipher_ring: "绿色 · 密文环饰",
    FeatureList.goods_crystal_ball: "绿色 · 凝质晶球",
    FeatureList.goods_plush_scarf: "绿色 · 软绒围巾",
    FeatureList.goods_colorful_crown: "绿色 · 斑斓羽冠",
    FeatureList.goods_hardwood_plank: "蓝色 · 硬木板",
    FeatureList.goods_forest_drum: "蓝色 · 森镜木鼓",
    FeatureList.goods_jewelry_box: "蓝色 · 雕花首饰盒",
    FeatureList.goods_feather_crown: "蓝色 · 轻羽冠",
    FeatureList.goods_leather_landscape: "紫色 · 拼色皮革风景画",
    FeatureList.goods_guli_stove: "紫色 · 古力炉",
    FeatureList.goods_scales_of_justice: "紫色 · 公正之仪摆件",
    FeatureList.goods_wooden_toy: "紫色 · 木关节岩蹄玩具",
    FeatureList.goods_radiant_pendant: "紫色 · 凝辉吊坠",
    FeatureList.goods_sprout_incense: "紫色 · 新芽塔香",
    FeatureList.goods_horn_ornament: "紫色 · 灵角摆饰",
    FeatureList.goods_beak_seal: "紫色 · 锋喙契印",
    FeatureList.goods_carousel_music_box: "金色 · 旋转小马音乐盒",
    FeatureList.goods_garden_sculpture: "金色 · 铁艺花园雕塑",
    FeatureList.goods_stained_glass: "金色 · 彩窗装饰",
}

_GOODS_TAB = (0.477, 0.168)


class HomeWorkshopTask(HomeRecipeTask):
    building_feature = FeatureList.home_building_workshop
    BUILDING_KEY = "workshop"
    NOT_FOUND = "未在建筑管理中找到工作室。"
    RECIPES = GOODS
    TABS = (_GOODS_TAB,)
    MAX_BUTTON = (0.866, 0.770)
    DETAIL_BOX = (0.653, 0.187, 0.816, 0.230)
    IDLE_SLOT_BOX = (0.105, 0.510, 0.165, 0.866)

    def __init__(self, *args, **kwargs):
        super().__init__(*args, **kwargs)
        self.name = "商品生产"
        self.description = "在工作室按顺序制作商品，工位满或队列执行一遍后结束。"
        self.icon = Icons.Task
        self.default_config = {"商品队列": []}
        self.sub_task_default_config = self.default_config
        self.config_type = {"商品队列": {"type": "goods_queue", "options_provider": self.choices}}
        self.config_description = {"商品队列": "每批取 MAX，成功后继续制作同一商品。连续两次未开工才换下一项。"}

    @property
    def recipe_lang(self):
        return self.lang.home_workshop

    def _configured_recipes(self):
        values = self._production_config("商品队列")
        if not isinstance(values, (list, tuple)) or not values:
            raise ValueError(self.tr("请先添加商品。"))
        entries = []
        for index, value in enumerate(values, 1):
            if not isinstance(value, str) or value not in GOODS:
                raise ValueError(self.tr("请为队列第 {number} 项选择商品。").format(number=index))
            entries.append(RecipeChoice(FeatureList(value)))
        return entries

    def _queue_error(self):
        return RuntimeError(self.tr("无法确认工作室工位，请检查游戏画面和生产队列。"))

    def _card_threshold(self, recipe):
        # 两种木板轮廓相同。滚到底部只剩硬木板时，软木板模板仍能匹配到约 0.83。
        if recipe in (FeatureList.goods_softwood_plank, FeatureList.goods_hardwood_plank):
            return 0.87
        return super()._card_threshold(recipe)

    def _tab_active(self, frame, tab):
        return (
            super()._tab_active(frame, tab)
            and self.find_one(FeatureList.home_workshop_goods_tab, frame=frame) is not None
        )

    def _detail_matches(self, frame, recipe):
        # 在点击 MAX 和开工前都核对分类及右页标题，不能只凭中间的卡片判定。
        return self._tab_active(frame, _GOODS_TAB) and self._text_matches(frame, self.DETAIL_BOX, recipe.value)
