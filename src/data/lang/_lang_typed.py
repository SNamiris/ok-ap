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


class HomeKitchenModule(_LangModuleBaseT):
    """home_kitchen — OCR 语言节点（值取自 zh_CN）"""

    kitchen: str
    """料理铺"""

    high: str
    """优先高品质食材"""

    low: str
    """优先低品质食材"""

    food_tomato_juice: str
    """红茄汁"""

    food_tomato_meatballs: str
    """茄红肉丸"""

    food_tomato_pasta: str
    """浓郁茄汁烩面"""

    food_harvest_blessing: str
    """丰获恩典"""

    food_pumpkin_jack_cake: str
    """南瓜杰克蛋糕"""

    food_pearl_mashed_potatoes: str
    """珍珠薯泥"""

    food_warm_stew: str
    """暖洋洋炖菜"""

    food_golden_wheat_ham_sandwich: str
    """金麦腿扒千层"""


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


class HomeWorkshopModule(_LangModuleBaseT):
    """home_workshop — OCR 语言节点（值取自 zh_CN）"""

    workshop: str
    """工作室"""

    goods_softwood_plank: str
    """软木板"""

    goods_chick_carving: str
    """苗鸡木雕"""

    goods_wolf_figurine: str
    """迷你狼神石俑"""

    goods_leather_ornament: str
    """皮制加多利摆件"""

    goods_wind_chime: str
    """浮音风铃"""

    goods_cipher_ring: str
    """密文环饰"""

    goods_crystal_ball: str
    """凝质晶球"""

    goods_plush_scarf: str
    """软绒围巾"""

    goods_colorful_crown: str
    """斑斓羽冠"""

    goods_hardwood_plank: str
    """硬木板"""

    goods_forest_drum: str
    """森镜木鼓"""

    goods_jewelry_box: str
    """雕花首饰盒"""

    goods_feather_crown: str
    """轻羽冠"""

    goods_leather_landscape: str
    """拼色皮革风景画"""

    goods_guli_stove: str
    """古力炉"""

    goods_scales_of_justice: str
    """公正之仪摆件"""

    goods_wooden_toy: str
    """木关节岩蹄玩具"""

    goods_radiant_pendant: str
    """凝辉吊坠"""

    goods_sprout_incense: str
    """新芽塔香"""

    goods_horn_ornament: str
    """灵角摆饰"""

    goods_beak_seal: str
    """锋喙契印"""

    goods_carousel_music_box: str
    """旋转小马音乐盒"""

    goods_garden_sculpture: str
    """铁艺花园雕塑"""

    goods_stained_glass: str
    """彩窗装饰"""


class LoginModule(_LangModuleBaseT):
    """login — OCR 语言节点（值取自 zh_CN）"""

    resource_update: re.Pattern[str]
    """需要更新.*游戏资源|游戏资源.*需要更新"""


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


class ResourceGatheringModule(_LangModuleBaseT):
    """resource_gathering — OCR 语言节点（值取自 zh_CN）"""

    blocked_label: re.Pattern[str]
    """伐木[场場]|元素祭[坛壇]|[寻尋][觅覓][潜潛][影景]|修[复復]|坐[骑騎]挑[战戰]|奇波[变變]身|建造|星[辉輝][矿礦][场場]|[采採]石[场場]|[采採]集小屋|[调調][查査]|商店|[阅閱][读讀]|互[动動]|前往|[层層]|[触觸]摸花瓣|推[动動]|按[压壓]|[开開][启啟]玩法|[采採][矿礦][场場]|[对對][话話]|投食[点點]|[开開]始|看[书書]|深藏器中[·・•‧]?[乌烏]咪|藏在[这這][里裡裏]|堆[叠疊]抱枕|[继繼][续續]前[进進]|下一[阶階]段|[结結]束教程|退出副本"""


class SkipDialogModule(_LangModuleBaseT):
    """skip_dialog — OCR 语言节点（值取自 zh_CN）"""

    skip_story_prompt: re.Pattern[str]
    """跳过.{0,6}剧情"""


class _LangAccessorTyped:
    """self.lang 的类型化声明（仅类型提示，运行时由 __getattr__ 动态加载）"""

    cloud_route: CloudRouteModule
    commission: CommissionModule
    example: ExampleModule
    home: HomeModule
    home_kitchen: HomeKitchenModule
    home_mill: HomeMillModule
    home_order: HomeOrderModule
    home_workshop: HomeWorkshopModule
    login: LoginModule
    map_names: MapNamesModule
    map_ui: MapUiModule
    resource_gathering: ResourceGatheringModule
    skip_dialog: SkipDialogModule
