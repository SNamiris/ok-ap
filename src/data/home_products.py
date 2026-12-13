"""Regular production and cooking recipes available in the queue."""

from dataclasses import dataclass, replace

from src.data.feature_list import FeatureList

MAX_REQUESTED_QUANTITY = 99999
QUEUE_KEY = "家园生产队列"
MODE_KEY = "执行模式"
ONCE = "单轮补产"
TARGET = "定量生产"
CONTINUOUS = "循环生产"
AUTO_KEY = "自动生产"
PLAN_KEY = "生产方案"
INTERVAL_KEY = "补产间隔(分钟)"

WORKBENCH = "workbench"
WORKSHOP = "workshop"
FURNACE = "furnace"
SMELTERY = "smeltery"
TANNING_TABLE = "tanning_table"
TANNERY = "tannery"
SPINNING_WHEEL = "spinning_wheel"
WEAVERY = "weavery"
ELEMENTAL_KILN = "elemental_kiln"
ALCHEMY = "alchemy"
RESONANCE = "resonance"
MILL = "mill"
COOKING_POT = "cooking_pot"
COOKING_SHOP = "cooking_shop"
BUILDINGS = {
    WORKBENCH: ("工作台", FeatureList.home_building_crafting_table),
    WORKSHOP: ("工作室", FeatureList.home_building_workshop),
    FURNACE: ("熔炉", None),
    SMELTERY: ("熔炼铺", FeatureList.home_building_smeltery),
    TANNING_TABLE: ("制革台", None),
    TANNERY: ("制革铺", FeatureList.home_building_tannery),
    SPINNING_WHEEL: ("纺车", None),
    WEAVERY: ("纺织铺", FeatureList.home_building_weavery),
    ELEMENTAL_KILN: ("元素石炉", FeatureList.home_building_elemental_kiln),
    ALCHEMY: ("炼金台", FeatureList.home_building_alchemy),
    RESONANCE: ("共鸣石台", FeatureList.home_building_resonance),
    MILL: ("磨坊", FeatureList.home_building_mill),
    COOKING_POT: ("烹饪锅", None),
    COOKING_SHOP: ("料理铺", FeatureList.home_building_kitchen),
}


@dataclass(frozen=True)
class HomeProduct:
    name: str
    buildings: tuple[str, ...]
    preferred_tab: str | None = None
    selectable_quality: bool = False
    feature: FeatureList | None = None


# Wiki recipe assignments, including the workbench recipes that the workshop inherits.
_WORKBENCH_PRODUCTS = {
    "softwood_board": "软木板",
    "chick_woodcarving": "苗鸡木雕",
    "mini_wolf_god_figurine": "迷你狼神石俑",
    "leather_kadori_ornament": "皮制加多利摆件",
    "forest_mirror_wooden_drum": "森镜木鼓",
    "floating_tone_wind_chime": "浮音风铃",
    "carved_jewelry_box": "雕花首饰盒",
    "light_feather_tin_crown": "轻羽冠",
    "cipher_ring_ornament": "密文环饰",
    "condensed_crystal_orb": "凝质晶球",
    "soft_fleece_scarf": "软绒围巾",
    "colorful_feather_crown": "斑斓羽冠",
}
_WORKSHOP_PRODUCTS = {
    "hardwood_board": "硬木板",
    "carousel_music_box": "旋转小马音乐盒",
    "patchwork_leather_landscape": "拼色皮革风景画",
    "silver_garden_sculpture": "铁艺花园雕塑",
    "guli_stove": "古力炉",
    "rite_of_justice_ornament": "公正之仪摆件",
    "jointed_rockhoof_toy": "木关节岩蹄玩具",
    "stained_glass_ornament": "彩窗装饰",
    "condensed_glow_pendant": "凝辉吊坠",
    "new_sprout_incense": "新芽塔香",
    "spirit_horn_ornament": "灵角摆饰",
    "sharp_beak_seal": "锋喙契印",
}
_MILL_PRODUCTS = {
    "wheat_flour": "金麦面粉",
    "moon_potato_mash": "新月薯泥",
    "wolf_pepper_powder": "狼椒粉",
    "tomato_sauce": "红茄酱",
    "corn_flour": "玉米粉",
    "pie_flour": "派派粉",
}
# Recipes shared by both cooking buildings and those unlocked at the cooking shop.
_COOKING_POT_PRODUCTS = {
    "golden_wheat_bread": "金麦面包",
    "corn_pancake": "玉米煎饼",
    "surprise_popcorn": "惊奇爆谷",
    "poultry_wrap": "禽肉卷饼",
    "charcoal_grilled_meat": "大块头炭烤肉",
    "creamy_mashed_potatoes": "奶香薯泥",
    "tomato_braised_steak": "红烩肉排",
    "moon_potato_stew": "新月炖肉",
    "wolffang_moon_potato": "狼牙月薯",
    "shalulu_skewers": "夏露露风味烤串",
    "sweet_pickles": "甘味酱菜",
    "carrot_rib_soup": "红萝排骨汤",
    "savory_omelette": "蛋烧满味",
    "small_popo_cake": "小份波波饼",
    "luluca_remedy": "璐璐卡爱心药膳(改)",
    "luluca_nutritious_meal": "璐璐卡营养餐",
    "starborn_vegetable_meatballs": "星临者素肉丸",
    "refreshing_salad": "清爽沙拉",
    "wheatfield_breeze": "风拂麦田",
    "fluffy_cloud_candy": "浮浮云朵糖",
    "autumn_country_pie": "秋日田园派",
    "round_pumpkin_bun": "圆滚滚南瓜包",
    "two_tone_pie_candy": "双色派派糖",
    "lucky_sweet_cake": "幸运甜糕",
    "tomato_honey": "红茄蜜",
    "golden_red_honey": "金红蜜语",
    "juicy_meat_stew": "汁汁炖肉",
    "flying_swallow_souffle": "飞燕舒芙蕾",
    "crispy_pie_pastry": "派派酥",
    "swift_runner": "跑得快",
    "honey_moon_potato": "蜜汁新月薯",
    "three_flower_dew": "三花露",
    "fiery_red_fruit": "火辣辣辣红果",
    "overflowing_granary": "谷仓满溢",
    "sizzling_salt_baked_meat": "滋滋盐焗肉",
    "overnight_wheat": "隔夜金麦",
    "medium_popo_cake": "中份波波饼",
    "tomato_baked_eggs": "红茄烘蛋",
    "honey_pancakes": "蜂蜜松饼",
    "wheat_milk_breakfast": "金麦奶早餐",
}
_COOKING_SHOP_PRODUCTS = {
    "rolled_omelette": "卷卷蛋饼",
    "tomato_juice": "红茄汁",
    "tomato_meatballs": "茄红肉丸",
    "warming_stew": "暖洋洋炖菜",
    "rich_tomato_noodles": "浓郁茄汁烩面",
    "wheat_and_thigh_layers": "金麦腿扒千层",
    "harvest_blessing": "丰获恩典",
    "jack_pumpkin_cake": "南瓜杰克蛋糕",
    "friendship_dumplings": "友爱团子",
    "pearl_mashed_potato": "珍珠薯泥",
    "large_popo_cake": "大份波波饼",
}
HOME_PRODUCTS = {
    **{key: HomeProduct(name, (WORKBENCH, WORKSHOP), "merchandise") for key, name in _WORKBENCH_PRODUCTS.items()},
    **{key: HomeProduct(name, (WORKSHOP,), "merchandise") for key, name in _WORKSHOP_PRODUCTS.items()},
    "large_seeking_totem": HomeProduct("寻识图腾（大）", (WORKBENCH, WORKSHOP), "exploration_tools"),
    "small_seeking_totem": HomeProduct("寻识图腾（小）", (WORKBENCH, WORKSHOP), "exploration_tools"),
    "large_sensing_lantern": HomeProduct("感应行灯（大）", (WORKSHOP,), "exploration_tools"),
    "small_sensing_lantern": HomeProduct("感应行灯（小）", (WORKSHOP,), "exploration_tools"),
    "enzan_compass": HomeProduct("恩赞星律罗盘", (WORKBENCH, WORKSHOP), "exploration_tools"),
    "fengrang_compass": HomeProduct("丰壤星律罗盘", (WORKSHOP,), "exploration_tools"),
    "charcoal": HomeProduct("木炭", (FURNACE, SMELTERY)),
    "wind_copper_ingot": HomeProduct("风铜锭", (FURNACE, SMELTERY)),
    "bronze_ingot": HomeProduct("青铜锭", (FURNACE, SMELTERY)),
    "dust_stone_brick": HomeProduct("尘石砖", (FURNACE, SMELTERY)),
    "mirror_iron_ingot": HomeProduct("镜铁锭", (SMELTERY,)),
    "void_iron_ingot": HomeProduct("空铁锭", (SMELTERY,)),
    "hard_stone_brick": HomeProduct("坚岩砖", (SMELTERY,)),
    "rough_leather": HomeProduct("粗糙皮革", (TANNING_TABLE, TANNERY)),
    "fine_leather": HomeProduct("精鞣皮革", (TANNERY,)),
    "moon_hemp_cloth": HomeProduct("月麻布", (SPINNING_WHEEL, WEAVERY)),
    "cloud_cotton_cloth": HomeProduct("云棉布", (WEAVERY,)),
    "hardwood": HomeProduct("硬木", (ELEMENTAL_KILN,), "elemental_fusion"),
    "bright_tin_ore": HomeProduct("闪锡矿", (ELEMENTAL_KILN,), "elemental_fusion"),
    "mirror_iron_ore": HomeProduct("镜铁矿", (ELEMENTAL_KILN,), "elemental_fusion"),
    "void_iron_ore": HomeProduct("空铁矿", (ELEMENTAL_KILN,), "elemental_fusion"),
    "starbond_shard": HomeProduct("细碎的星结之辉", (ELEMENTAL_KILN,), "elemental_fusion"),
    "hard_stone": HomeProduct("坚岩", (ELEMENTAL_KILN,), "elemental_fusion"),
    "intact_hide": HomeProduct("完整的兽皮", (ELEMENTAL_KILN,), "elemental_fusion"),
    "ancestral_spirit_droplet": HomeProduct("祖灵水滴", (ALCHEMY,)),
    "ancestral_spirit_rain": HomeProduct("祖灵之雨", (ALCHEMY,)),
    "precious_starbond_card": HomeProduct("珍贵的星结卡", (RESONANCE,), "starbond_cards"),
    "distinguished_starbond_card": HomeProduct("出众的星结卡", (RESONANCE,), "starbond_cards"),
    "radiant_starbond_card": HomeProduct("闪耀的星结卡", (RESONANCE,), "starbond_cards"),
    "exceptional_starbond_card": HomeProduct("卓然的星结卡", (RESONANCE,), "starbond_cards"),
    "gilded_starbond_card": HomeProduct("鎏光的星结卡", (RESONANCE,), "starbond_cards"),
    "flawless_starbond_card": HomeProduct("无瑕的星结卡", (RESONANCE,), "starbond_cards"),
    "unopened_ordinary_memory": HomeProduct("未开封的平凡记忆", (RESONANCE,), "memories"),
    "unopened_special_memory": HomeProduct("未开封的特别记忆", (RESONANCE,), "memories"),
    "unopened_precious_memory": HomeProduct("未开封的珍贵记忆", (RESONANCE,), "memories"),
    "salt": HomeProduct("盐", (MILL,)),
    **{key: HomeProduct(name, (MILL,), selectable_quality=True) for key, name in _MILL_PRODUCTS.items()},
    **{
        key: HomeProduct(name, (COOKING_POT, COOKING_SHOP), selectable_quality=True)
        for key, name in _COOKING_POT_PRODUCTS.items()
    },
    **{
        key: HomeProduct(name, (COOKING_SHOP,), selectable_quality=True) for key, name in _COOKING_SHOP_PRODUCTS.items()
    },
}


# Templates target only the icon; the detail title is checked after selecting a card.
_PRODUCT_ICONS = {
    "softwood_board": FeatureList.goods_softwood_plank,
    "chick_woodcarving": FeatureList.goods_chick_carving,
    "mini_wolf_god_figurine": FeatureList.goods_wolf_figurine,
    "leather_kadori_ornament": FeatureList.goods_leather_ornament,
    "floating_tone_wind_chime": FeatureList.goods_wind_chime,
    "cipher_ring_ornament": FeatureList.goods_cipher_ring,
    "condensed_crystal_orb": FeatureList.goods_crystal_ball,
    "soft_fleece_scarf": FeatureList.goods_plush_scarf,
    "colorful_feather_crown": FeatureList.goods_colorful_crown,
    "hardwood_board": FeatureList.goods_hardwood_plank,
    "forest_mirror_wooden_drum": FeatureList.goods_forest_drum,
    "carved_jewelry_box": FeatureList.goods_jewelry_box,
    "light_feather_tin_crown": FeatureList.goods_feather_crown,
    "patchwork_leather_landscape": FeatureList.goods_leather_landscape,
    "guli_stove": FeatureList.goods_guli_stove,
    "rite_of_justice_ornament": FeatureList.goods_scales_of_justice,
    "jointed_rockhoof_toy": FeatureList.goods_wooden_toy,
    "condensed_glow_pendant": FeatureList.goods_radiant_pendant,
    "new_sprout_incense": FeatureList.goods_sprout_incense,
    "spirit_horn_ornament": FeatureList.goods_horn_ornament,
    "sharp_beak_seal": FeatureList.goods_beak_seal,
    "carousel_music_box": FeatureList.goods_carousel_music_box,
    "silver_garden_sculpture": FeatureList.goods_garden_sculpture,
    "stained_glass_ornament": FeatureList.goods_stained_glass,
    "tomato_juice": FeatureList.food_tomato_juice,
    "tomato_meatballs": FeatureList.food_tomato_meatballs,
    "rich_tomato_noodles": FeatureList.food_tomato_pasta,
    "harvest_blessing": FeatureList.food_harvest_blessing,
    "jack_pumpkin_cake": FeatureList.food_pumpkin_jack_cake,
    "pearl_mashed_potato": FeatureList.food_pearl_mashed_potatoes,
    "warming_stew": FeatureList.food_warm_stew,
    "wheat_and_thigh_layers": FeatureList.food_golden_wheat_ham_sandwich,
}
for _key, _icon in _PRODUCT_ICONS.items():
    HOME_PRODUCTS[_key] = replace(HOME_PRODUCTS[_key], feature=_icon)


def empty_production_row():
    return {"building": "", "product": "", "quantity": None, "quality": "high"}
