"""按游戏 ID 核对国服、日服和台服解包文本。默认校验，--write 同步名称和 OCR 回归样本。"""

from __future__ import annotations

import argparse
import json
import re
import sys
from contextlib import suppress
from pathlib import Path

if __package__ in (None, ""):
    sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from src.core.i18n import (
    I18N_OUT_DIR,
    I18N_SRC_DIR,
    compile_all,
    ensure_mo_compiled,
    load_catalogs,
    mo_path_for,
    read_mo,
    update_source_entries,
)
from src.data.game_map import map_catalog
from src.data.home_buildings import HomeBuilding
from src.data.home_forging import EQUIPMENT_TARGETS, FORGING_RECIPES, ROMAN_DIFFICULTY
from src.data.home_orders import BACKPACK_ITEMS, PARTICLE_TAB
from src.data.home_recipes import HOME_RECIPES, RECIPES_BY_ID, Item
from src.data.lang import build_matcher
from tools.game_cdn import CACHE, GameResources, package_language

ROOT = Path(__file__).resolve().parents[1]
LANG = ROOT / "assets/lang"
LOCALES = {"cn": "zh_CN", "jp": "ja_JP", "tw": "zh_TW"}


def fixture_path(server: str) -> Path:
    return ROOT / f"tests/fixtures/{server}_ocr.json"


def _write_fixture(path: Path, snapshot: dict) -> None:
    # 家园配方的迭代顺序可能改变，内容相同时保留已审核样本的键顺序。
    with suppress(FileNotFoundError, UnicodeDecodeError, json.JSONDecodeError):
        if json.loads(path.read_text(encoding="utf-8")) == snapshot:
            return
    path.write_text(json.dumps(snapshot, indent=2, ensure_ascii=False) + "\n", encoding="utf-8", newline="\n")


class GameText:
    """按主表的实际文本引用读取。words 用有符号的 64 位 ID，部分表的文本列号与字段顺序不同。"""

    def __init__(self, resources: GameResources):
        self.server = resources.server
        self.version = resources.version
        self.archive = resources.archive
        self.lang = package_language(resources.server, self.archive)
        self.rows = {}
        self.values = {}

    def index(self, table):
        if table not in self.rows:
            main = self.archive.get_table(table)
            self.rows[table] = {row[main.names[0]]: row for row in main.rows}
        return self.rows[table]

    def text(self, table, key, field="name") -> str:
        try:
            ref = self.index(table)[key][field]
            if table not in self.values:
                localized = self.archive.get_table(table, self.lang)
                self.values[table] = {row["id"]: row["value"] for row in localized.rows}
            value = self.values[table][int(ref)]
            if not isinstance(value, str) or not value.strip():
                raise ValueError("空文本")
            return value
        except (KeyError, TypeError, ValueError) as exc:
            raise ValueError(f"缺少 {self.lang} 文本 {table}[{key}].{field}") from exc

    def word(self, title):
        return self.text("words", title, "words")

    def item_reference(self, item: Item):
        table = self.index("reward_type")[item.item_type]["tableName"]
        if table == "accessory_customed":
            return "accessory", self.index(table)[item.item_id]["accessoryId"]
        return table, item.item_id


def add_name(names, source, target):
    if names.setdefault(source, target) != target:
        raise ValueError(f"同一 msgid 存在不同译名：{source} → {names[source]} / {target}")


def game_names(cn: GameText, game: GameText):
    """只选项目使用的名称字段，避免用剧情或无关按钮的同名词覆盖应用文案。"""
    names = {}

    def pair(table, key, field="name", *, expected=None):
        source = cn.text(table, key, field)
        if expected is not None and source != expected:
            raise ValueError(f"国服 {table}[{key}] 名称与项目不符：{source} / {expected}")
        target = game.text(table, key, field)
        add_name(names, source, target)
        return target

    def pair_item(item: Item):
        ref = cn.item_reference(item)
        if game.item_reference(item) != ref:
            raise ValueError(f"产物引用不一致 {item.item_type}/{item.item_id}")
        pair(*ref, expected=item.name)

    for key, item in BACKPACK_ITEMS.items():
        table = "currency" if item.tab == PARTICLE_TAB else "common_item"
        label = pair(table, key, expected=item.name)
        # 种子商店不显示品质。日文品质前缀还包含连接助词，不能按中文长度截取。
        if item.name.startswith("普通") and item.name.endswith("种子"):
            prefix = "普通の" if game.server == "jp" else "普通"
            if not label.startswith(prefix):
                raise ValueError(f"需复核种子名称 {label}")
            add_name(names, item.name.removeprefix("普通"), label.removeprefix(prefix))
    for building in HomeBuilding:
        pair("home_building", building.game_id, expected=building.display_name)
    for recipe in RECIPES_BY_ID.values():
        if recipe.quality_id is not None:
            pair("products_multi_quality", recipe.quality_id, expected=recipe.name)
        else:
            pair_item(recipe.products[0].item)
    for target in EQUIPMENT_TARGETS.values():
        pair_item(target.item)
        if target.set_id:
            pair("accessory_set", target.set_id, expected=target.set_name)
    for recipe in FORGING_RECIPES.values():
        name = pair("accessory_product", recipe.recipe_id, expected=recipe.name)
        suffix = " " + ROMAN_DIFFICULTY[recipe.difficulty]
        add_name(names, recipe.name + suffix, name + suffix)

    for table, field in (("char_data", "characterName"), ("home_seeds", "cropName")):
        for key in cn.index(table):
            pair(table, key, field)
    for key in (101, 102, 103, 104, 105, 1002, 1003):
        pair("common_tab", key)
    pair("currency", 709)
    for key in (3602, 7901, 80004):
        pair("guide_pic", key, "title")
    # The old cooking menu lists two food groups that have no active terminal recipe.
    # Their names are valid OCR targets, but do not imply that either recipe is craftable.
    for key in (76, 77):
        pair("food_group", key)
    pair("collection_tool", 3, "wayDesc")
    pair("common_tab", 4006)
    for key in (
        "ui_moduleProduct_01",
        "ui_moduleProduct_02",
        "ui_home_common_1",
        "ui_home_orderrarity_1",
        "ui_home_orderrarity_2",
        "ui_home_orderrarity_3",
        "ui_cellFastProductQueue_02",
        "puzzle_qiboconnect_name",
    ):
        add_name(names, cn.word(key), game.word(key))

    # 简中保留项目任务名和分组格式，其他语言取游戏对应该分类的名称。
    daily = game.text("dungeon_entrust_type", 7)
    add_name(names, "委托每日", "委托每日" if game.server == "cn" else daily)
    group_prefix = {"cn": "每日委托-", "jp": f"{daily} - ", "tw": f"{daily}-"}[game.server]
    for key in (1, 2, 3):
        tag = cn.text("dungeon_material_tag", key)
        add_name(names, f"每日委托-{tag}", group_prefix + game.text("dungeon_material_tag", key))
    stages = {}
    for key in cn.index("dungeon_material"):
        source = cn.text("dungeon_material", key)
        add_name(stages, source, game.text("dungeon_material", key))
    for source, name in stages.items():
        add_name(names, source, name)
    # 台服的锁定版本尚无 game_events[10001]，三个区服均已有活动页标题。
    pair("ui_top_bar", 2, "backTxt", expected="活动")
    pair("ui_top_bar", 121, "backTxt", expected="祖灵战歌")

    maps = {}
    for area in map_catalog().values():
        maps[f"area_{area.id}"] = pair("world_area", area.id, expected=area.name)
        for point in area.waypoints:
            table = "world_borthpos" if point.category == "home_roadsign" else "world_filter_mark"
            maps[f"waypoint_{point.id}"] = pair(table, point.id, expected=point.name)
    return names, stages, maps


def production_examples(game: GameText, names):
    # Read the official recipe title instead of a graded backpack name. Use the
    # game translation map already checked by game_names, not the OCR patterns.
    result = {key: [names[recipe.name]] for key, recipe in HOME_RECIPES.items()}
    buildings = {building for recipe in RECIPES_BY_ID.values() for building in recipe.buildings}
    result.update({b.value: [names[b.display_name]] for b in HomeBuilding if b in buildings})
    # OCR also recognizes ingredients and menu entries without a named recipe key.
    for key, title in {
        "hardwood": "硬木",
        "bright_tin_ore": "闪锡矿",
        "mirror_iron_ore": "镜铁矿",
        "void_iron_ore": "空铁矿",
        "starbond_shard": "细碎的星结之辉",
        "hard_stone": "坚岩",
        "intact_hide": "完整的兽皮",
        "medium_popo_cake": "中份波波饼",
        "tomato_baked_eggs": "红茄烘蛋",
        "large_popo_cake": "大份波波饼",
    }.items():
        result[key] = [names[title]]
    for key, tab in {
        "all_recipes": 201,
        "merchandise": 1008,
        "exploration_tools": 1009,
        "other_recipes": 301,
        "elemental_fusion": 401,
        "starbond_cards": 7002,
        "memories": 7003,
    }.items():
        result[key] = [game.text("common_tab", tab)]
    # Only the conversion verb is visible in the tab, not the whole button label.
    convert = game.word("ui_product_alchemy_2")
    result["elemental_conversion"] = [convert.removeprefix("开始").removeprefix("開始").removesuffix("開始")]
    return result


def hatch_examples(game: GameText):
    def badge(key):
        return re.sub(r"</?color[^>]*>", "", game.text("egg_affix", key, "affixname"))

    eggs = [game.text("pet_egg", key) for key in (20101001, 20201001, 30101001, 30201001, 30101003)]
    return {
        "little_bobo": [game.text("products_multi_quality", 1051)],
        "egg_hatch_name": eggs,
        "egg_hatch_list": eggs,
        "egg_hatch_plain_desc": [game.text("pet_egg", key, "desc") for key in (20101001, 30101002, 30101003)],
        "egg_hatch_aptitude": [badge(1)],
        "egg_hatch_aptitude_desc": [game.text("egg_affix", 2, "affixtxt")],
        "egg_hatch_healthy_name": [eggs[-1]],
        "egg_hatch_special": [badge(5), badge(7)],
        "egg_hatch_start": [game.text("home_building_group", 3023, "startButtonWord")],
        "egg_hatch_cancel": [game.word("ui_shortcut_text_module_product_queue_cancel_item_egg")],
        "egg_hatch_confirm": [game.word("ui_eggSelectCard_tip_text_2").format("", game.text("common_item", 1000001))],
        "egg_hatch_stop": [game.text("pet_egg", 50001201)],
        "egg_hatch_pillar": [game.text("home_building_group", 3023)],
    }


def download_prompt(game: GameText) -> str:
    # The launcher's size prompt is rendered outside the word table. Use the
    # CN/TW launch fixtures and a size-bearing JP example built from error 105.
    if game.server == "jp":
        return f"ゲーム{game.text('errorCode', 105)} (1.2G)"
    return "需要更新 1.2G 的遊戲資源" if game.server == "tw" else "需要更新 1.2G 的游戏资源"


def ocr_examples(game: GameText, stages, maps, names):
    """保留屏幕可见文字，替换动态数量和道具名，去掉按键标记。"""
    word = game.word
    text = game.text
    hints = {
        i: re.sub(r"<(actionkey(?:double)?)>.*?</\1>", "", text("pc_button_hint", i, "text")).strip()
        for i in range(11, 18)
    }
    commission = json.loads((LANG / "commission.json").read_text(encoding="utf-8"))
    event = {
        "event_menu": [text("ui_top_bar", 2, "backTxt")],
        "event_view": [word("ui_gameevents_gotosee")],
        "ancestral_war_song": [text("ui_top_bar", 121, "backTxt")],
    }
    if 10001 in game.index("game_events") and text("game_events", 10001) != event["ancestral_war_song"][0]:
        raise ValueError("祖灵战歌的列表名称与活动页标题不一致")
    chiyo = game.index("game_events")[60002]
    if game.index("game_events_cul")[chiyo["systemId"]]["defaulthero"] != 104001:
        raise ValueError("活动 60002 的修行角色与源千代不符")
    title = text("game_events", 60002)
    guide = chiyo["guideTaskId"]
    prompt = word("gameevents_cul_task_unlock_tips")
    if game.server == "tw" and guide not in game.index("task"):
        # 台服旧版尚无序章任务，保留解锁提示原文，用活动标题核对「狩獵盛典」。
        opening = title
    else:
        opening = text("task", guide)
        prompt = prompt.format(title, opening)
    cards = {
        key: entry["zh_CN"]["string"]
        for key, entry in commission.items()
        if key not in event and "string" in entry["zh_CN"]
    }
    if set(cards.values()) != set(stages):
        raise ValueError(f"委托列表与解包数据不符：{set(cards.values()) ^ set(stages)}")
    signs = ("ranch", "house", "garden", "square")
    character = text("char_data", 101007, "characterName")
    hatch_prompt = word("ui_eggSelectCard_tip_text_2")
    production = production_examples(game, names)
    # 对话、设施修复、挑战、商店、双人交互等可能和拾取共用按键。
    blocked = (
        1,
        2,
        16,
        21,
        49,
        50,
        51,
        52,
        68,
        113,
        122,
        136,
        1000,
        1001,
        1002,
        1003,
        1013,
        4100,
        4101,
        4109,
        4113,
        6000,
        10030,
        40000,
    )
    return {
        "chiyo": {
            "event": [title],
            "quest_prompt": [prompt],
            "opening": [opening],
            "activity_menu": [text("ui_top_bar", 2, "backTxt")],
            "skip_scene": [word("ui_plot_skip"), word("ui_repeat_skip")],
            "leave_map": [word("ui_cul_events_tips")],
            "formation_button": [word("ui_cul_starting_choose_3")],
            "shop_unavailable": [
                word("Scenario_pageScenarioShop_1001"),
                word("Cul104001_pageScenarioTravel_cul104001_1040"),
            ],
            "claim": [word("ui_cul_101010_trail_desc_22")],
            "milestone_complete": [word("Cul104001_pageScenarioTravel_cul104001_1069")],
            "claimed": [word("ui_novicetask_alreadyreceived")],
        },
        "cloud_route": {"takeoff": [hints[13]], "altitude": [hints[14], hints[15]]},
        "commission": {
            **{key: [stages[name]] for key, name in cards.items()},
            **event,
            "investigate_objective": [word("dungeon_show_110").format("", 0, 1)],
            "reward_objective": [word("dungeon_show_27")],
        },
        "example": {"confirm_button": [word("common_window_1")], "cancel_button": [word("common_window_2")]},
        "home": hatch_examples(game),
        "home_mill": {
            "working": [word("notice_qibo_mutex_working")],
            "ready": [word("ui_homemanage_tag_tobeclaimed")],
            "crafted": [word("notice_cellProductQueueNew_03")],
            **{
                f"product_{key}": production[source]
                for key, source in {
                    "salt": "salt",
                    "wheat_flour": "wheat_flour",
                    "moon_potato": "moon_potato_mash",
                    "wolf_pepper": "wolf_pepper_powder",
                    "tomato_sauce": "tomato_sauce",
                    "corn_flour": "corn_flour",
                    "pie_flour": "pie_flour",
                }.items()
            },
        },
        "home_order": {
            "normal": [word("ui_home_orderrarity_1")],
            "intermediate": [word("ui_home_orderrarity_2")],
            "advanced": [word("ui_home_orderrarity_3")],
            "building_source": [text("collection_tool", 3, "wayDesc")],
            "external_source": [text("common_tab", 4006)],
            "queue_idle": [word("ui_cellFastProductQueue_02")],
            "praise_compass": [text("common_item", 1830001)],
            "fertility_compass": [text("common_item", 1830002)],
        },
        "home_production": {
            **production,
            "start_hatching": [text("home_building_group", 3023, "startButtonWord")],
            "hatch_card_prompt": [
                hatch_prompt.format("", text("common_item", key))
                for key, item in BACKPACK_ITEMS.items()
                if item.name.endswith("星结卡")
            ],
            "no_upgrade_chance": [word("ui_page_products_probability") + word("ui_page_products_probability_0")],
            "prefer_low_quality": [word("ui_moduleProduct_01")],
            "prefer_high_quality": [word("ui_moduleProduct_02")],
        },
        "kibo_pair": {
            "title": [word("puzzle_qiboconnect_name")],
            # 右下角的“剩余奇波”由两个独立词条组成。
            "remaining_label": [word("notice_DungeonCountDown") + word("notice_pagePet_01")],
        },
        "login": {
            "resource_update": [download_prompt(game)],
            "return_to_login_prompt": [word("notice_login_exit"), word("notice_option_logout")],
            "sign_out_prompt": [word("notice_logout_account_content")],
            "update_restart": [word("client_not_latest"), text("errorCode", 1909)],
        },
        "map_names": {k: [v] for k, v in maps.items()},
        "map_ui": {
            "difficulty_change": [word("world_difficulty_change")],
            "mount": [hints[16]],
            "flying": [hints[17], hints[14], hints[15]],
            "kibo_recall": [hints[12]],
            "kibo_summon": [hints[11]],
            "region_title": [text("ui_top_bar", 14, "backTxt")],
            "world_title": [text("ui_top_bar", 15, "backTxt")],
            "travel": [word("ui_moduleMapDungeonInfo_02")],
            "track": [word("ui_moduleMapCollectionInfo_04"), word("ui_moduleMapCollectionInfo_05")],
            "locked": [
                word(k)
                for k in (
                    "menu_common_lock",
                    "menu_common_unactivation",
                    "notice_sceneStore",
                    "notice_commonjump_lock_map",
                )
            ],
            "enter_home": [word("ui_home_common_2")],
            "leave_home": [text("main_bottom_buttons", 7, "exitText")],
            **{
                key: [word("ui_interactiveManager_07").format(maps[f"waypoint_{i}"])]
                for i, key in enumerate(signs, 70103)
            },
        },
        "navigation": {"panel_exit": [word("ui_shortcut_text_back"), word("ui_shortcut_text_close")]},
        "resource_gathering": {
            "egg_name": [text("common_tab", 1006)],
            "gather_result": [word("ui_pageReward")],
            "blocked_label": [text("world_interact", i, "desc").format(character) for i in blocked],
        },
        "skip_dialog": {"skip_story_prompt": [word("ui_plot_skip")]},
    }


def _matches(matcher, sample, module, key):
    if not isinstance(matcher, re.Pattern):
        return matcher == sample
    if module == "home_production" and key != "hatch_card_prompt":
        return matcher.fullmatch(sample) is not None
    return matcher.search(sample) is not None


def check_ocr(examples, locale, *, exclusions=None, prepare_maps=False):
    """逐项读取指定语言并核对规则，地图更新在 UI 翻译通过校验后才落盘。"""
    maps = None
    for module, entries in examples.items():
        labels = json.loads((LANG / f"{module}.json").read_text(encoding="utf-8"))
        if module == "map_names":
            if labels.keys() != entries.keys():
                raise ValueError(f"地图 OCR 键与地图目录不符：{labels.keys() ^ entries.keys()}")
            maps = labels
        for key, samples in entries.items():
            node = labels[key][locale]
            if not samples:
                raise ValueError(f"{locale} OCR {module}.{key} 缺少样本")
            if module == "map_names" and prepare_maps:
                if set(node) != {"string"}:
                    raise ValueError(f"地图名称 {key} 不是纯文本")
                (node["string"],) = samples
            matcher = build_matcher(node)
            for sample in samples:
                if not sample.strip() or not _matches(matcher, sample, module, key):
                    raise ValueError(f"OCR {module}.{key} 无法匹配 {locale} 原文 {sample!r}")
            for sample in (exclusions or {}).get(module, {}).get(key, []):
                if _matches(matcher, sample, module, key):
                    raise ValueError(f"OCR {module}.{key} 误匹配 {locale} 原文 {sample!r}")
    return maps if prepare_maps else None


def sync_text(cn: GameText, game: GameText, *, write: bool):
    locale = LOCALES[game.server]
    fixture = fixture_path(game.server)
    names, stages, maps = game_names(cn, game)
    examples = ocr_examples(game, stages, maps, names)
    # 放弃当前修行、更换用尽的卡片和检查资源完整性时都不能自动确认。
    exclusions = {
        "chiyo": {
            # 花会缘结之约与源千代共用活动类型和未选中图标。
            "event": [game.text("game_events", 60001)],
            "quest_prompt": [game.word("ui_cul_restart"), game.word("Cul104001_pageScenarioTravel_cul104001_1024")],
            "formation_button": [
                game.word("Cul104001_pageScenarioTravel_cul104001_1089"),
                game.word("Cul104001_pageScenarioTravel_cul104001_1090"),
            ],
            "shop_unavailable": [game.word("Cul_Scenario_pageScenarioShop_btnCost")],
            "claim": [game.word("ui_novicetask_alreadyreceived")],
        },
        "home_production": {"hatch_card_prompt": [game.word("ui_eggSelectCard_tip_text_1")]},
        "login": {
            "resource_update": [game.word("notice_res_check_content"), *examples["login"]["update_restart"]],
            # 两个步骤不可互换，也不能把关闭游戏的提示当作其中任一步。
            "return_to_login_prompt": [game.word("notice_option_quit"), *examples["login"]["sign_out_prompt"]],
            "sign_out_prompt": [game.word("notice_option_quit"), *examples["login"]["return_to_login_prompt"]],
            "update_restart": [game.word("notice_res_check_content"), *examples["login"]["resource_update"]],
        },
        "home": {
            "egg_hatch_name": [game.text("pet_egg", key) for key in (20101002, 30201003, 50001201)],
            "egg_hatch_plain_desc": [game.text("pet_egg", 20101002, "desc")],
        },
        "navigation": {"panel_exit": [game.word("common_window_1"), game.word("ui_challenge_retry_defeat_btn")]},
    }
    snapshot = {"cn": cn.version, game.server: game.version, "examples": examples, "exclusions": exclusions}
    map_labels = check_ocr(examples, locale, exclusions=exclusions, prepare_maps=write)
    if write:
        counts, _ = update_source_entries(
            {source: {locale: target} for source, target in names.items()},
            src_dir=I18N_SRC_DIR,
            locales=(locale,),
        )
        print(f"  [i18n] {locale} 更新 {counts[locale]} 条译文")
        if map_labels:
            path = LANG / "map_names.json"
            if json.loads(path.read_bytes()) != map_labels:
                lines = [f'    "{key}": {json.dumps(node, ensure_ascii=False)}' for key, node in map_labels.items()]
                path.write_text("{\n" + ",\n".join(lines) + "\n}\n", encoding="utf-8", newline="\n")
        _write_fixture(fixture, snapshot)
        compile_all(I18N_SRC_DIR, I18N_OUT_DIR)
    else:
        ensure_mo_compiled(I18N_SRC_DIR, I18N_OUT_DIR)
    if json.loads(fixture.read_text(encoding="utf-8")) != snapshot:
        raise ValueError(f"{locale} OCR 样本或资源版本已变化，请检查差异并用 --write 更新")
    catalog = load_catalogs(I18N_SRC_DIR)[locale]
    mo = read_mo(mo_path_for(locale, I18N_OUT_DIR))
    for source, target in names.items():
        if catalog.get(source) != target or mo.get(source) != target:
            raise ValueError(f"{locale} i18n_src/MO 与解包数据不符：{source} → {target}")
    samples = sum(len(samples) for module in examples.values() for samples in module.values())
    print(
        f"{locale} {game.version}：{len(names)} 条 UI 名称，{sum(map(len, examples.values()))} 个 OCR 键、{samples} 条样本校验通过。"
    )


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--cache", type=Path, default=CACHE)
    parser.add_argument("--server", choices=LOCALES, help="只检查指定区服，默认检查所有区服")
    parser.add_argument("--version", help="试用指定区服的配置表版本")
    parser.add_argument(
        "--write", action="store_true", help="更新 UI 翻译、地图名称和 OCR 样本并编译 ok.mo，保留手写匹配规则"
    )
    args = parser.parse_args(argv)
    if args.version and not args.server:
        parser.error("--version 需要同时指定 --server")
    cn = GameText(GameResources("cn", args.version if args.server == "cn" else None, args.cache))
    for server in [args.server] if args.server else LOCALES:
        game = cn if server == "cn" else GameText(GameResources(server, args.version, args.cache))
        sync_text(cn, game, write=args.write)


if __name__ == "__main__":
    main()
