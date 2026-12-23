"""由 tools/gen_lang_stubs.py 自动生成，请勿手改。

为 self.lang.<模块>.<key> 提供静态类型提示：
  - 自动补全：输入 self.lang.<模块>. 时列出全部 key
  - 悬浮提示：hover 显示该 key 在基准语言下的对应值

string 节点 -> str（运行时按当前 UI 语言取值，docstring 显示基准值）；
pattern 节点 -> re.Pattern[str]（docstring 显示文本）。
"""

import re
from typing import TYPE_CHECKING

if TYPE_CHECKING:
    from . import LangModule as _LangModuleBase

    _LangModuleBaseT = _LangModuleBase
else:
    _LangModuleBaseT = object


class ChiyoModule(_LangModuleBaseT):
    """chiyo — OCR 语言节点（值取自 zh_CN）"""

    event: re.Pattern[str]
    """刃鸣|狩猎盛典"""

    quest_prompt: re.Pattern[str]
    """解锁活动|完成任务|立即前往"""

    opening: re.Pattern[str]
    """开幕.{0,3}狩猎|狩猎盛典"""

    activity_menu: re.Pattern[str]
    """活动"""

    skip_scene: re.Pattern[str]
    """跳过|略过"""

    leave_map: re.Pattern[str]
    """行动力|游历"""

    formation_button: re.Pattern[str]
    """^\\s*编\\s*队\\s*$"""

    shop_unavailable: re.Pattern[str]
    """售罄|已达到每日购买上限"""

    claim: re.Pattern[str]
    """^\\s*领[取収]\\s*$"""

    milestone_complete: re.Pattern[str]
    """已完成|已领取"""

    claimed: re.Pattern[str]
    """已领取"""


class CloudRouteModule(_LangModuleBaseT):
    """cloud_route — OCR 语言节点（值取自 zh_CN）"""

    takeoff: re.Pattern[str]
    """起飞"""

    altitude: re.Pattern[str]
    """提升高度|降低高度"""


class CommissionModule(_LangModuleBaseT):
    """commission — OCR 语言节点（值取自 zh_CN）"""

    investigate_objective: re.Pattern[str]
    """前往调查"""

    reward_objective: re.Pattern[str]
    """宝箱|领取任务奖励"""

    event_menu: str
    """活动"""

    event_view: str
    """前往查看"""

    ancestral_war_song: str
    """祖灵战歌"""

    silver_glimmer: str
    """银光闪闪"""

    crystal_extraction: str
    """结晶萃取"""

    hundredfold_tempering: str
    """千锤百炼"""

    fearless_anvil: str
    """无惧之战砧"""

    withering_elegy: str
    """凋零的挽歌"""

    gentle_thunder: str
    """温和的雷鸣"""

    deep_nest_nightmare: str
    """深巢梦魇"""

    forest_dream: str
    """林间幻梦"""

    devouring_abyss: str
    """吞噬之渊"""

    scorching_domain: str
    """焚灼之域"""

    azure_thunder_guard: str
    """苍雷之卫"""

    blazing_flame_guard: str
    """烈炎之佑"""

    evergreen_shelter: str
    """常青之庇"""

    torrent_guard: str
    """湍流之守"""

    hill_frontier: str
    """丘薮之陲"""

    gale_guard: str
    """长风之护"""

    stone_shield: str
    """厚岩之盾"""

    frost_barrier: str
    """严寒之屏"""

    sun_moon_guard: str
    """日月之捍"""

    searing_guard: str
    """急炽之御"""


class ExampleModule(_LangModuleBaseT):
    """example — OCR 语言节点（值取自 zh_CN）"""

    confirm_button: str
    """确认"""

    cancel_button: str
    """取消"""


class HomeModule(_LangModuleBaseT):
    """home — OCR 语言节点（值取自 zh_CN）"""

    little_bobo: re.Pattern[str]
    """小份波波饼$"""

    egg_hatch_name: re.Pattern[str]
    """^[\\s]*(?:(?:普通|稀有)的(?:恩赞|丰壤)|健康的恩赞)奇波蛋[\\s]*$"""

    egg_hatch_list: re.Pattern[str]
    """^\\s*(?:(?:普通|稀有)的(?:恩赞|丰壤)|健康的恩赞)(?:奇(?:波(?:蛋)?)?)?(?:\\.{2,}|…+|。{2,})?\\s*$"""

    egg_hatch_plain_desc: re.Pattern[str]
    """^\\s*(?:可以孵化出未知奇波的蛋[。.]?\\s*$|栗栗花找到的蛋\\s*[,，]\\s*能够孵化出(?:未知奇|拥有更))"""

    egg_hatch_aptitude: re.Pattern[str]
    """^\\s*资质\\s*$"""

    egg_hatch_aptitude_desc: re.Pattern[str]
    """^\\s*孵化出资质更强的个体[。.]?\\s*$"""

    egg_hatch_healthy_name: re.Pattern[str]
    """^\\s*健康的恩赞奇波蛋\\s*$"""

    egg_hatch_special: re.Pattern[str]
    """闪光|星彩"""

    egg_hatch_start: re.Pattern[str]
    """^\\s*开始孵化\\s*$"""

    egg_hatch_cancel: re.Pattern[str]
    """^\\s*取消孵化\\s*$"""

    egg_hatch_confirm: re.Pattern[str]
    """是否确认孵化\\s*[？?]?\\s*$"""

    egg_hatch_stop: re.Pattern[str]
    """^\\s*曦光之蛋\\s*$"""

    egg_hatch_pillar: re.Pattern[str]
    """孵化[桩柱]"""


class HomeMillModule(_LangModuleBaseT):
    """home_mill — OCR 语言节点（值取自 zh_CN）"""

    working: re.Pattern[str]
    """(?i)^(?:工作中|等待中|©?(?:[0-9]{1,2}时)?[0-9]{1,2}分[0-5][0-9]秒)$"""

    ready: re.Pattern[str]
    """(?i)^(?:待收取)$"""

    crafted: re.Pattern[str]
    """(?i)^(?:制作完成|製作完成)[!！]?$"""

    product_salt: re.Pattern[str]
    """(?i)(?:盐|鹽)"""

    product_wheat_flour: re.Pattern[str]
    """(?i)(?:金麦面粉|金麥麵粉)"""

    product_moon_potato: re.Pattern[str]
    """(?i)(?:新月薯泥)"""

    product_wolf_pepper: re.Pattern[str]
    """(?i)(?:狼椒粉)"""

    product_tomato_sauce: re.Pattern[str]
    """(?i)(?:红茄酱|紅茄醬)"""

    product_corn_flour: re.Pattern[str]
    """(?i)(?:玉米粉)"""

    product_pie_flour: re.Pattern[str]
    """(?i)(?:派派粉)"""


class HomeOrderModule(_LangModuleBaseT):
    """home_order — OCR 语言节点（值取自 zh_CN）"""

    normal: re.Pattern[str]
    """(?i)^(?:普通)$"""

    intermediate: re.Pattern[str]
    """(?i)^(?:中级)$"""

    advanced: re.Pattern[str]
    """(?i)^(?:高级)$"""

    building_source: re.Pattern[str]
    """(?i)家[园圆][\\s.·:：—–\\-]+(.+)"""

    external_source: re.Pattern[str]
    """(?i)掉落|采集|野外|采矿|种植|捕捞"""

    queue_idle: re.Pattern[str]
    """(?i)^(?:空闲中?)$"""

    praise_compass: str
    """恩赞星律罗盘"""

    fertility_compass: str
    """丰壤星律罗盘"""


class HomeProductionModule(_LangModuleBaseT):
    """home_production — OCR 语言节点（值取自 zh_CN）"""

    all_recipes: str
    """全部"""

    merchandise: str
    """商品"""

    workshop: str
    """工作室"""

    workbench: str
    """工作台"""

    softwood_board: str
    """软木板"""

    chick_woodcarving: str
    """苗鸡木雕"""

    mini_wolf_god_figurine: str
    """迷你狼神石俑"""

    leather_kadori_ornament: str
    """皮制加多利摆件"""

    forest_mirror_wooden_drum: str
    """森镜木鼓"""

    floating_tone_wind_chime: str
    """浮音风铃"""

    carved_jewelry_box: str
    """雕花首饰盒"""

    light_feather_tin_crown: str
    """轻羽冠"""

    cipher_ring_ornament: str
    """密文环饰"""

    condensed_crystal_orb: str
    """凝质晶球"""

    soft_fleece_scarf: str
    """软绒围巾"""

    colorful_feather_crown: str
    """斑斓羽冠"""

    hardwood_board: str
    """硬木板"""

    carousel_music_box: str
    """旋转小马音乐盒"""

    patchwork_leather_landscape: str
    """拼色皮革风景画"""

    silver_garden_sculpture: str
    """铁艺花园雕塑"""

    guli_stove: str
    """古力炉"""

    rite_of_justice_ornament: str
    """公正之仪摆件"""

    jointed_rockhoof_toy: str
    """木关节岩蹄玩具"""

    stained_glass_ornament: str
    """彩窗装饰"""

    condensed_glow_pendant: str
    """凝辉吊坠"""

    new_sprout_incense: str
    """新芽塔香"""

    spirit_horn_ornament: str
    """灵角摆饰"""

    sharp_beak_seal: str
    """锋喙契印"""

    furnace: re.Pattern[str]
    """(?:熔炉|家园熔炉)"""

    smeltery: str
    """熔炼铺"""

    tanning_table: str
    """制革台"""

    tannery: str
    """制革铺"""

    spinning_wheel: str
    """纺车"""

    weavery: str
    """纺织铺"""

    elemental_kiln: str
    """元素石炉"""

    alchemy: str
    """炼金台"""

    resonance: str
    """共鸣石台"""

    large_seeking_totem: str
    """寻识图腾（大）"""

    small_seeking_totem: str
    """寻识图腾（小）"""

    large_sensing_lantern: str
    """感应行灯（大）"""

    small_sensing_lantern: str
    """感应行灯（小）"""

    enzan_compass: str
    """恩赞星律罗盘"""

    fengrang_compass: str
    """丰壤星律罗盘"""

    charcoal: str
    """木炭"""

    wind_copper_ingot: str
    """风铜锭"""

    bronze_ingot: str
    """青铜锭"""

    dust_stone_brick: str
    """尘石砖"""

    mirror_iron_ingot: str
    """镜铁锭"""

    void_iron_ingot: str
    """空铁锭"""

    hard_stone_brick: str
    """坚岩砖"""

    rough_leather: str
    """粗糙皮革"""

    fine_leather: str
    """精鞣皮革"""

    moon_hemp_cloth: str
    """月麻布"""

    cloud_cotton_cloth: str
    """云棉布"""

    hardwood: str
    """硬木"""

    bright_tin_ore: str
    """闪锡矿"""

    mirror_iron_ore: str
    """镜铁矿"""

    void_iron_ore: str
    """空铁矿"""

    starbond_shard: str
    """细碎的星结之辉"""

    hard_stone: str
    """坚岩"""

    intact_hide: str
    """完整的兽皮"""

    ancestral_spirit_droplet: str
    """祖灵水滴"""

    ancestral_spirit_rain: str
    """祖灵之雨"""

    precious_starbond_card: str
    """珍贵的星结卡"""

    distinguished_starbond_card: str
    """出众的星结卡"""

    radiant_starbond_card: str
    """闪耀的星结卡"""

    exceptional_starbond_card: str
    """卓然的星结卡"""

    gilded_starbond_card: str
    """鎏光的星结卡"""

    flawless_starbond_card: str
    """无瑕的星结卡"""

    unopened_ordinary_memory: str
    """未开封的平凡记忆"""

    unopened_special_memory: str
    """未开封的特别记忆"""

    unopened_precious_memory: str
    """未开封的珍贵记忆"""

    exploration_tools: re.Pattern[str]
    """(?:探索道具|探索工具|探索|冒险道具|工具|冒险)"""

    other_recipes: re.Pattern[str]
    """(?:道具|物品|其他|其它|材料|加工|生产)"""

    elemental_fusion: re.Pattern[str]
    """(?:融合|合成|元素融合|材料融合|素材融合)"""

    elemental_conversion: re.Pattern[str]
    """(?:转化|转换|元素转化|元素转换|元素)"""

    starbond_cards: re.Pattern[str]
    """(?:星结卡|星结)"""

    memories: re.Pattern[str]
    """(?:灵子|记忆|未开封的记忆)"""

    mill: str
    """磨坊"""

    cooking_pot: str
    """烹饪锅"""

    cooking_shop: str
    """料理铺"""

    salt: str
    """盐"""

    wheat_flour: str
    """金麦面粉"""

    moon_potato_mash: str
    """新月薯泥"""

    wolf_pepper_powder: str
    """狼椒粉"""

    tomato_sauce: str
    """红茄酱"""

    corn_flour: str
    """玉米粉"""

    pie_flour: str
    """派派粉"""

    golden_wheat_bread: str
    """金麦面包"""

    corn_pancake: str
    """玉米煎饼"""

    surprise_popcorn: str
    """惊奇爆谷"""

    poultry_wrap: str
    """禽肉卷饼"""

    charcoal_grilled_meat: str
    """大块头炭烤肉"""

    rolled_omelette: str
    """卷卷蛋饼"""

    creamy_mashed_potatoes: str
    """奶香薯泥"""

    tomato_juice: str
    """红茄汁"""

    tomato_meatballs: str
    """茄红肉丸"""

    warming_stew: str
    """暖洋洋炖菜"""

    tomato_braised_steak: str
    """红烩肉排"""

    moon_potato_stew: str
    """新月炖肉"""

    wolffang_moon_potato: str
    """狼牙月薯"""

    shalulu_skewers: str
    """夏露露风味烤串"""

    sweet_pickles: str
    """甘味酱菜"""

    rich_tomato_noodles: str
    """浓郁茄汁烩面"""

    carrot_rib_soup: str
    """红萝排骨汤"""

    wheat_and_thigh_layers: str
    """金麦腿扒千层"""

    savory_omelette: str
    """蛋烧满味"""

    small_popo_cake: str
    """小份波波饼"""

    luluca_remedy: str
    """璐璐卡爱心药膳(改)"""

    luluca_nutritious_meal: str
    """璐璐卡营养餐"""

    starborn_vegetable_meatballs: str
    """星临者素肉丸"""

    refreshing_salad: str
    """清爽沙拉"""

    wheatfield_breeze: str
    """风拂麦田"""

    harvest_blessing: str
    """丰获恩典"""

    jack_pumpkin_cake: str
    """南瓜杰克蛋糕"""

    fluffy_cloud_candy: str
    """浮浮云朵糖"""

    autumn_country_pie: str
    """秋日田园派"""

    round_pumpkin_bun: str
    """圆滚滚南瓜包"""

    two_tone_pie_candy: str
    """双色派派糖"""

    friendship_dumplings: str
    """友爱团子"""

    lucky_sweet_cake: str
    """幸运甜糕"""

    tomato_honey: str
    """红茄蜜"""

    golden_red_honey: str
    """金红蜜语"""

    juicy_meat_stew: str
    """汁汁炖肉"""

    flying_swallow_souffle: str
    """飞燕舒芙蕾"""

    crispy_pie_pastry: str
    """派派酥"""

    pearl_mashed_potato: str
    """珍珠薯泥"""

    swift_runner: str
    """跑得快"""

    honey_moon_potato: str
    """蜜汁新月薯"""

    three_flower_dew: str
    """三花露"""

    fiery_red_fruit: str
    """火辣辣辣红果"""

    overflowing_granary: str
    """谷仓满溢"""

    sizzling_salt_baked_meat: str
    """滋滋盐焗肉"""

    overnight_wheat: str
    """隔夜金麦"""

    medium_popo_cake: str
    """中份波波饼"""

    large_popo_cake: str
    """大份波波饼"""

    tomato_baked_eggs: str
    """红茄烘蛋"""

    honey_pancakes: str
    """蜂蜜松饼"""

    wheat_milk_breakfast: str
    """金麦奶早餐"""

    prefer_low_quality: re.Pattern[str]
    """(?:优先低品质食材|优先低星(?:级)?食材)"""

    prefer_high_quality: re.Pattern[str]
    """(?:优先高品质食材|优先高星(?:级)?食材)"""

    start_hatching: re.Pattern[str]
    """^开始孵化$"""

    hatch_card_prompt: re.Pattern[str]
    """(?=.*星结卡)(?=.*孵化)(?=.*消耗)"""

    no_upgrade_chance: re.Pattern[str]
    """升星概率[:：]?无"""


class KiboPairModule(_LangModuleBaseT):
    """kibo_pair — OCR 语言节点（值取自 zh_CN）"""

    title: re.Pattern[str]
    """奇波好伙伴"""

    remaining_label: re.Pattern[str]
    """剩余.{0,4}(?:奇波|数量)"""


class LoginModule(_LangModuleBaseT):
    """login — OCR 语言节点（值取自 zh_CN）"""

    resource_update: re.Pattern[str]
    """需要更新.*游戏资源|游戏资源.*需要更新"""

    return_to_login_prompt: re.Pattern[str]
    """^(?:是否确认返回登录界面|即将返回登录界面[，,]?是否确认)[？?]?$"""

    sign_out_prompt: re.Pattern[str]
    """^是否确认要登出账号[？?]?$"""

    update_restart: re.Pattern[str]
    """^(?:(?:检测到更新内容|当前存在未下载的更新内容)[，,。.]?游戏即将重启|检测到游戏更新[，,]?(?:需要|请)重启游戏完成更新)[。.!！]?$"""


class MapNamesModule(_LangModuleBaseT):
    """map_names — OCR 语言节点（值取自 zh_CN）"""

    area_100000: str
    """新芽山谷"""

    waypoint_1000001: str
    """狼嚎平原·星脉节点"""

    waypoint_1000002: str
    """倚风林地·星脉节点"""

    waypoint_1000003: str
    """雾叶密林·星脉节点"""

    waypoint_1000004: str
    """缘岩山地·星脉节点"""

    waypoint_1000005: str
    """迹影崖谷·星脉节点"""

    waypoint_1000011: str
    """灰石遗迹·简易节点"""

    waypoint_1000012: str
    """残迹深涧·简易节点"""

    waypoint_1000013: str
    """沐风小径·简易节点"""

    waypoint_1000014: str
    """风障山坞·简易节点"""

    waypoint_1000015: str
    """唤雷遗迹·简易节点"""

    waypoint_1000016: str
    """帝那图姆·简易节点"""

    waypoint_1000017: str
    """幽湾白陵·简易节点"""

    waypoint_1000100: str
    """夏露露村"""

    waypoint_1000101: str
    """弗利斯城邦"""

    waypoint_100101: str
    """日渡尘影·日渡塔遗迹"""

    waypoint_1001001: str
    """巨刺凶鸟"""

    waypoint_1001002: str
    """铁鬃霸主"""

    waypoint_1001003: str
    """角斗蜥"""

    waypoint_1001004: str
    """森彩灵蝶"""

    waypoint_1001005: str
    """怯影之翼"""

    area_101000: str
    """弗利斯城邦"""

    waypoint_1010002: str
    """融冬湖·星脉节点"""

    waypoint_1010003: str
    """弗利斯城·星脉节点"""

    waypoint_1010004: str
    """迷迹森林·星脉节点"""

    waypoint_1010005: str
    """终战之痕·星脉节点"""

    waypoint_1010001: str
    """贡多洛镇·简易节点"""

    waypoint_1010006: str
    """护林员之家·简易节点"""

    waypoint_1010007: str
    """缤纷巡游团·简易节点"""

    waypoint_1010008: str
    """花林幽境·简易节点"""

    waypoint_1010009: str
    """壬阳关·简易节点"""

    waypoint_1010010: str
    """执言者祭坛·简易节点"""

    waypoint_1010011: str
    """融冬飞瀑·简易节点"""

    waypoint_1010012: str
    """瀑布湖·简易节点"""

    waypoint_1010014: str
    """丰饶谷地·简易节点"""

    waypoint_1010013: str
    """委托·弗利斯城邦"""

    waypoint_1011001: str
    """雷冠牦"""

    waypoint_1011004: str
    """炎鬃霸主"""

    waypoint_1011002: str
    """幻域兽·柯瑞夏"""

    waypoint_1011003: str
    """幻域兽·阿玛尔蒂亚"""

    area_200000: str
    """夏露露村"""

    waypoint_2000001: str
    """夏露露村·星脉节点"""

    waypoint_2005003: str
    """委托·夏露露村"""

    area_701001: str
    """家园"""

    waypoint_70103: str
    """牧场"""

    waypoint_70104: str
    """主宅"""

    waypoint_70105: str
    """景观区"""

    waypoint_70106: str
    """中央广场"""


class MapUiModule(_LangModuleBaseT):
    """map_ui — OCR 语言节点（值取自 zh_CN）"""

    difficulty_change: re.Pattern[str]
    """难度|地图等级|地图等阶"""

    mount: re.Pattern[str]
    """^骑乘$"""

    flying: re.Pattern[str]
    """退出骑乘|提升高度|降低高度"""

    kibo_recall: re.Pattern[str]
    """唤回奇波"""

    kibo_summon: re.Pattern[str]
    """召出奇波"""

    marker_distance: re.Pattern[str]
    """(?i)^\\s*[0-9]{1,4}\\s*[m米]\\s*$"""

    region_title: re.Pattern[str]
    """冒险地图"""

    world_title: re.Pattern[str]
    """世界地图"""

    travel: re.Pattern[str]
    """^(?:传送|前往传送)$"""

    track: re.Pattern[str]
    """^(?:追踪|取消追踪)$"""

    locked: re.Pattern[str]
    """未解锁|尚未开启|尚未开放|暂未开放|未激活|未开启|未开放"""

    enter_home: re.Pattern[str]
    """(?:进入|前往)家园"""

    leave_home: re.Pattern[str]
    """离开家园"""

    ranch: re.Pattern[str]
    """前往牧场"""

    house: re.Pattern[str]
    """前往主宅"""

    garden: re.Pattern[str]
    """前往景观区"""

    square: re.Pattern[str]
    """前往中央广场"""


class NavigationModule(_LangModuleBaseT):
    """navigation — OCR 语言节点（值取自 zh_CN）"""

    panel_exit: re.Pattern[str]
    """^(?:返回|关闭)$"""


class ResourceGatheringModule(_LangModuleBaseT):
    """resource_gathering — OCR 语言节点（值取自 zh_CN）"""

    egg_name: re.Pattern[str]
    """蛋|卵"""

    gather_result: re.Pattern[str]
    """(?i)^\\s*(?:GET|获得)\\s*[!！]?\\s*$"""

    blocked_label: re.Pattern[str]
    """伐木[场場]|元素祭[坛壇]|[寻尋][觅覓][潜潛][影景]|修[复復]|坐[骑騎]挑[战戰]|奇波[变變]身|建造|星[辉輝][矿礦][场場]|[采採]石[场場]|[采採]集小屋|[调調][查査]|商店|小[铺鋪舖]|[阅閱][读讀]|互[动動]|前往|(?<!千)[层層]|[触觸]摸花瓣|推[动動]|按[压壓]|[开開][启啟](?:玩法|挑[战戰]|祖[灵靈][试試][炼煉])|[进進]入[试試][炼煉]|[双雙]人交互|[采採][矿礦][场場]|[对對][话話]|投食[点點]|[开開]始|看[书書]|深藏器中[·・•‧]?[乌烏]咪|藏在[这這][里裡裏]|堆[叠疊]抱枕|[继繼][续續]前[进進]|下一[阶階]段|[结結]束教程|退出副本"""


class SkipDialogModule(_LangModuleBaseT):
    """skip_dialog — OCR 语言节点（值取自 zh_CN）"""

    skip_story_prompt: re.Pattern[str]
    """跳过.{0,6}剧情"""


class _LangAccessorTyped:
    """self.lang 的类型化声明（仅类型提示，运行时由 __getattr__ 动态加载）"""

    chiyo: ChiyoModule
    cloud_route: CloudRouteModule
    commission: CommissionModule
    example: ExampleModule
    home: HomeModule
    home_mill: HomeMillModule
    home_order: HomeOrderModule
    home_production: HomeProductionModule
    kibo_pair: KiboPairModule
    login: LoginModule
    map_names: MapNamesModule
    map_ui: MapUiModule
    navigation: NavigationModule
    resource_gathering: ResourceGatheringModule
    skip_dialog: SkipDialogModule
