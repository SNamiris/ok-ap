"""源千代「刃鸣！狩猎盛典！」画面识别。返回坐标均基于 800×450 的游戏客户区。"""

from __future__ import annotations

import cv2
import numpy as np

Point = tuple[int, int]


def _in_range(image: np.ndarray, lower: int | tuple[int, int, int], upper: int | tuple[int, int, int]) -> np.ndarray:
    return cv2.inRange(image, np.asarray(lower, dtype=np.uint8), np.asarray(upper, dtype=np.uint8))


def tutorial(frame: np.ndarray) -> Point | None:
    """新手提示有两种形式：中间的枫糖对话框，和蒙层中青白色细线圈出的操作区。"""
    # 从结算退回主页时有一道白色转场，不是引导高亮。
    if fraction(frame[::8, ::8], PAPER) > 0.48 or fraction(frame[::8, ::8], DARK) < 0.13:
        return None
    if frame.shape[:2] != (1080, 1920):
        frame = cv2.resize(frame, (1920, 1080), interpolation=cv2.INTER_AREA)
    if (
        count(frame[935:1044, 1833:1900], RED) > 420
        and count(frame[362:469, 334:650], PAPER) > 8300
        and count(frame[351:457, 232:350], ((80, 140, 190), (210, 228, 255))) > 2400
    ):
        return 200, 175
    if (
        count(frame[961:1031, 1350:1820], BLUE) > 11000
        and count(frame[479:605, 265:566], PAPER) > 17000
        and count(frame[456:565, 121:257], ((80, 140, 190), (210, 228, 255))) > 3900
    ):
        return 203, 225
    if (
        fraction(frame[69:116, 956:1353], PAPER) > 0.87
        and fraction(frame[260:322, 1013:1320], PAPER) > 0.7
        and count(frame[221:344, 867:996], ((80, 140, 190), (210, 228, 255))) > 2300
        and fraction(frame[967:1010, 1352:1813], ((44, 26, 29), (102, 98, 108))) > 0.58
    ):
        return 482, 64
    text = frame[507:573, 820:1125]
    if (text.min(axis=2) > 190).mean() > 0.65:
        mascot = frame[445:615, 690:810]
        arrow = frame[470:630, 1106:1126]
        if (
            count(mascot, ((80, 140, 190), (210, 228, 255))) > 3200
            and count(arrow, ((180, 115, 10), (255, 195, 145))) >= 19
        ):
            return 448, 225

    # 遮罩以外的画面变暗，边框宽仅 1~2 像素。用长直线排除场景中的浅色块。
    if count(frame[::4, ::4], ((191, 191, 191), (255, 255, 255))) < 820:
        return None
    if (frame[::8, ::8].max(axis=2) < 145).mean() < 0.83:
        return None
    paper = _in_range(frame[::4, ::4], (189, 189, 189), (255, 255, 255))
    if cv2.boxFilter(paper, -1, (60, 17)).max() < 195:
        return None
    b, g, r = cv2.split(frame)
    mask = _in_range(frame, (170, 170, 90), (255, 255, 245))
    mask &= _in_range(cv2.subtract(b, r), 12, 92) & _in_range(cv2.absdiff(b, g), 0, 19)
    mask = cv2.morphologyEx(mask, cv2.MORPH_CLOSE, np.ones((7, 7), np.uint8))
    boxes = cv2.connectedComponentsWithStats(mask)[2][1:]
    sides = [int(x) for x, _, w, h, _ in boxes if w < 10 and h >= 1070]
    if len(sides) == 2 and 105 < sides[1] - sides[0] < 135:
        # 首次引导只照亮启行一栏，另外两栏和底部入口均被遮罩覆盖。
        point = _journey_arrow(cv2.resize(frame, (800, 450), interpolation=cv2.INTER_AREA))
        return point if point and sides[0] < point[0] * 2.4 < sides[1] else None
    for x, y, w, h, _ in boxes:
        if w < 65 or h < 40:
            continue
        region = mask[y : y + h, x : x + w]
        if abs(w - h) < 7 and 62 <= w <= 470:
            # “点击这里”用一圈青色的脉冲光标，四边没有直线。
            contours, _ = cv2.findContours(region, cv2.RETR_EXTERNAL, cv2.CHAIN_APPROX_SIMPLE)
            if any(0.71 * w * h < cv2.contourArea(c) < 0.84 * w * h for c in contours):
                return round((x + w / 2) / 2.4), round((y + h / 2) / 2.4)
        if (
            region.sum(axis=1).max() > 255 * w * 0.7
            and region.sum(axis=0).max() > 255 * h * 0.7
            and cv2.countNonZero(region) < w * h * 0.38
        ):
            return round((x + w / 2) / 2.4), round((y + h / 2) / 2.4)
    return None


# 色值以 OpenCV 的 BGR 顺序给出。用区域覆盖率区分高亮、蒙层和换页动画。
WHITE = ((183, 183, 183), (255, 255, 255))
PAPER = ((202, 201, 202), (255, 255, 255))
RED = ((62, 48, 143), (169, 142, 237))
BLUE = ((115, 63, 60), (181, 132, 132))
GOLD = ((97, 165, 183), (215, 252, 255))
GREEN = ((60, 135, 90), (165, 250, 220))


def count(image, color=WHITE) -> int:
    return cv2.countNonZero(_in_range(image, *color))


def fraction(image, color=WHITE) -> float:
    return count(image, color) / (image.shape[0] * image.shape[1])


def groups(indices, gap=1):
    return np.split(indices, np.where(np.diff(indices) > gap)[0] + 1) if len(indices) else []


# 同一张游历地图的事件锚点。每个锚点可能空着，每次点击都重新检查图章和下方的标题条。
MAP_POINTS = (
    (257, 177),
    (313, 173),
    (169, 291),
    (215, 307),
    (257, 283),
    (321, 301),
    (359, 265),
    (425, 274),
    (519, 303),
    (536, 240),
    (650, 307),
    (270, 395),
    (370, 387),
    (418, 334),
)


def travel_node(view: np.ndarray) -> Point | None:
    """优先结交同伴，其次是修行卷轴、狩猎和资金。常驻事件没有剩余天数标识。"""
    candidates = []
    for x, y in MAP_POINTS:
        icon = view[y - 12 : y + 13, x - 13 : x + 13]
        strip = view[y + 15 : y + 24, x - 18 : x + 18]
        if count(strip, ((50, 40, 72), (125, 94, 149))) < 40 or count(icon, DARK) < 85:
            continue
        light = count(icon, ((115, 115, 115), (255, 255, 255)))
        red = count(icon, ((30, 25, 110), (110, 100, 209)))
        if light < 46 and red < 42:
            continue
        if count(icon) > 215:
            priority = 4
        elif light > 212:
            priority = 5
        elif red > 41:
            priority = 3
        else:
            priority = 2
        candidates.append((priority, x, y))
    return max(candidates)[1:] if candidates else None


def encounter(view: np.ndarray) -> tuple[str, Point] | None:
    """游历中的右侧纸卷。进入、读剧情、选项和结算是不同状态。"""
    if fraction(view[:135, 556:771], PAPER) < 0.70 or fraction(view[335:390, 550:777], WHITE) < 0.46:
        return None
    if fraction(view[:60, :510], WHITE) > 0.65:
        return None
    if count(view[16:120, 649:683], ((30, 54, 85), (140, 160, 199))) < 42:
        return None
    if fraction(view[20:125, 641:683], GOLD) < 0.025 or fraction(view[140:420, 784:798], PAPER) > 0.7:
        return None
    if fraction(view[394:410, 570:758], BLUE) > 0.5:
        if fraction(view[357:372, 570:759], RED) > 0.55:
            return "encounter_start", (667, 364)
        return "encounter_leave", (669, 401)
    if (
        count(view[47:141, 299:529], ((0, 0, 0), (103, 103, 106))) > 17100
        and fraction(view[283:346, 584:763], PAPER) > 0.55
        and count(view[409:424, 567:757], RED) < 400
    ):
        return "guide_option", (641, 330)
    if fraction(view[409:424, 567:757], RED) > 0.5:
        return "option_ok", (665, 416)
    if fraction(view[409:424, 567:757], BLUE) > 0.5:
        return "encounter_end", (665, 416)
    if count(view[416:427, 612:706], ((95, 95, 95), (216, 216, 216))) > 65:
        # 序号比正文深。右栏滚动后第一项的纵坐标并不固定。
        ink = view[148:385, 564:574].max(axis=2)
        lines = groups(np.where((ink < 158).sum(axis=1) >= 1)[0], 6)
        options = []
        for line in lines:
            y = 148 + int(line[0]) + 2
            b, _, r = cv2.split(view[y - 5 : y + 5, 577:697])
            dice = count(view[y - 6 : y + 7, 578:670], DARK) > 65
            if np.count_nonzero((cv2.subtract(b, r) > (20 if dice else 25)) & (r < 197)) > 65:
                # 带骰子的检定通常能额外结交益友或获得机缘，保留普通选项作为兜底。
                if dice:
                    return "option", (595, y)
                options.append(y)
        if options:
            return "option", (595, options[0])
    return "encounter_text", (660, 417)


def day_action(view, focus: int) -> tuple[str, Point] | None:
    """修行的状态页、项目页、结果页和跨日小结。体力不足时卖艺恢复 30。"""
    if (
        count(view[9:29, 766:789]) > 22
        and count(view[62:83, 570:622], PAPER) > 400
        and count(view[80:354, 130:668], ((36, 36, 36), (154, 139, 143))) > 114000
        and sum(count(view[y - 12 : y + 12, 203:233]) > 45 for y in (147, 230, 272, 315)) >= 3
    ):
        return "close_skills", (779, 19)
    if 25 <= count(view[9:29, 766:789]) < 105 and count(view[13:28, 340:461], ((0, 0, 0), (133, 120, 120))) > 110:
        if (
            count(view[394:421, 103:140], RED) > 185
            and count(view[167:178, 161:214], ((155, 155, 155), (255, 255, 255))) >= 17
            and count(view[250:262, 48:211], ((158, 158, 158), (255, 255, 255))) > 35
            and count(view[147:289, 653:686], GOLD) > 175
            and count(view[215:323, 704:731], GOLD) > 80
            and count(view[32:43, 735:745]) >= 7
        ):
            bar = view[171:174, 66:160]
            if (
                count(bar, GREEN) + count(bar, ((0, 0, 0), (52, 57, 59))) + count(bar, ((54, 77, 186), (144, 189, 255)))
                < 188
            ):
                return None
            if count(bar, GREEN) < 43:
                return "perform", (718, 260)
            return "training", (666, 215)

        if (
            count(view[34:38, 276:498], GREEN) > 90
            and count(view[29:33, 278:431], GREEN) < 120
            and count(view[132:230, 660:775], GOLD) > 85
            and sum(count(view[393:433, x - 25 : x + 25]) >= 65 for x in (297, 365, 435, 503)) >= 3
        ):
            x = (297, 365, 435, 503)[focus]
            selected = count(view[345:365, x - 18 : x + 18], GOLD) > 220
            return ("train", (x, 364)) if selected else ("select", (x, 383))

    if (
        count(view[330:385, 266:534], ((0, 0, 0), (114, 114, 114))) > 550
        and fraction(view[432:440, 226:590], ((150, 165, 181), (255, 255, 255))) > 0.70
        and all(22 <= count(view[366:386, x - 22 : x + 20]) < 480 for x in (291, 364, 436, 509))
    ):
        return "stats", (400, 409)
    if fraction(view[417:439, 226:590], PAPER) > 0.85:
        # 卖艺结果横幅居中，修行结果的四个等级环居下。
        if fraction(view[198:239, 367:525], PAPER) > 0.7 and count(view[217:224, 382:469], GREEN) > 50:
            return "income", (400, 385)
        if count(view[356:416, 78:127], RED) > 1120 and count(view[86:128, 514:660], ((0, 0, 0), (86, 86, 86))) > 80:
            return "summary", (400, 405)
    return None


def travel_map(view):
    return (
        count(view[409:428, 770:788], RED) > 130
        and fraction(view[394:440, 680:765], WHITE) > 0.65
        and count(view[208:243, 14:26], ((0, 0, 0), (95, 83, 94))) > 320
        and count(view[17:31, 404:456]) > 19
    )


def travel_action(view):
    if not travel_map(view):
        return None
    if count(view[32:43, 735:745]) >= 6:
        if point := hunt_marker(view) or travel_node(view):
            return "travel", point
        return None
    return "travel_done", (777, 418)


def deployment(view):
    if (
        count(view[152:194, 522:643]) > 230
        and count(view[93:125, 451:652], GOLD) > 600
        and fraction(view[348:362, 483:578], GOLD) > 0.62
        and fraction(view[348:362, 615:701], DARK) > 0.70
        and count(view[248:288, 496:694], DARK) > 4500
    ):
        return "trial_result", (660, 354)
    if (
        fraction(view[184:243, 311:490]) > 0.81
        and fraction(view[427:446, 111:706]) > 0.92
        and count(view[251:277, 206:596]) > 138
        and count(view[170:180, 261:323]) < 60
        and count(view[180:190, 251:534]) > 1530
    ):
        return "last_day", (400, 216)
    if (
        count(view[143:186, 482:531]) > 135
        and count(view[134:191, 459:559]) > 223
        and count(view[77:110, 450:651], GOLD) > 935
        and (
            fraction(view[386:401, 481:578], GOLD) > 0.57
            or all(count(view[y - 8 : y + 8, 494:696], DARK) > 2180 for y in (243, 268, 294, 319))
        )
        and fraction(view[387:403, 612:701], ((0, 0, 0), (95, 95, 95))) > 0.7
    ):
        return "battle_result", (660, 394)
    if count(view[9:29, 766:789]) < 22:
        return None
    if (
        count(view[394:421, 103:140], RED) > 185
        and 30 < count(view[250:262, 48:211], ((158, 158, 158), (255, 255, 255))) < 228
        and count(view[283:315, 655:690], GOLD) > 265
        and count(view[242:257, 638:706], RED) > 80
    ):
        return "deploy", (672, 298)
    if (
        fraction(view[384:403, 498:641], GOLD) > 0.74
        and count(view[309:361, 433:700], ((0, 0, 0), (85, 85, 85))) > 5400
    ):
        return "launch", (562, 393)
    return None


def hunting_party(view):
    """三枚试用标签和左侧金色倍率条同时存在，排除普通主界面和序章。"""
    badge = ((205, 93, 29), (255, 184, 149))
    return (
        sum(count(view[y - 5 : y + 5, 757:785], badge) > 55 for y in (87, 123, 159)) >= 2
        and count(view[111:124, 76:145], ((71, 144, 171), (174, 226, 255))) > 84
    )


def starting_beacon(view):
    """入场正前方的金色竖光柱，走入后消失。"""
    shaft = _in_range(view[78:242, 394:406], (13, 165, 205), (165, 255, 255))
    return np.count_nonzero((shaft > 0).sum(axis=1) >= 2) >= 16


def travel_shop(view):
    return (
        fraction(view[27:52, 284:522], PAPER) > 0.76
        and fraction(view[406:424, 571:753], BLUE) > 0.66
        and fraction(view[187:245, 42:166], WHITE) > 0.65
    )


def paint_tab(view):
    return fraction(view[57:71, 424:533], RED) > 0.57


def paint_offers(view):
    """隔日会重排商品。按颜料颜色及右下角的黑白属性标识找出格子，再由任务核价。"""
    for slot in range(6):
        x, y = 350 + 241 * (slot % 2), 116 + 97 * (slot // 2)
        if fraction(view[y + 37 : y + 49, x + 83 : x + 161], RED) < 0.61:
            continue
        badge = view[y + 12 : y + 29, x + 19 : x + 36]
        if count(badge) < 14 or count(badge, ((0, 0, 0), (70, 70, 70))) < 32:
            continue
        hsv = cv2.cvtColor(view[y - 15 : y + 15, x - 22 : x + 20], cv2.COLOR_BGR2HSV)
        for index, (low, high, minimum) in enumerate(((88, 134, 310), (36, 87, 190), (12, 34, 401), (0, 10, 315))):
            if count(hsv, ((low, 116, 95), (high, 255, 255))) > minimum:
                yield index, (x + 121, y + 43)
                break


def opening_marker(view):
    """只在活动序章标题已确认时使用。左侧任务菱标和场景中的指路菱标成对出现。"""
    mask = _in_range(cv2.cvtColor(view, cv2.COLOR_BGR2HSV), (71, 80, 68), (92, 240, 200))
    if cv2.countNonZero(mask[106:123, 14:34]) < 25:
        return None
    mask = cv2.morphologyEx(mask, cv2.MORPH_CLOSE, np.ones((3, 3), np.uint8))
    matches = []
    for x, y, w, h, area in cv2.connectedComponentsWithStats(mask)[2][1:]:
        if not (84 < x < 720 and 90 < y < 283 and 9 <= w <= 21 and abs(w - h) < 5 and 36 <= area < 235):
            continue
        icon = view[y - 4 : y + h + 3, x - 3 : x + w + 4]
        if count(icon, ((191, 191, 191), (255, 255, 255))) < 11:
            continue
        if count(view[y + h : y + h + 14, x - 4 : x + w + 5], ((170, 170, 170), (255, 255, 255))) >= 7:
            matches.append((int(x + w // 2), int(y + h // 2)))
    return min(matches, key=lambda p: abs(p[0] - 400)) if matches else None


def activity_banner(view):
    # 源千代页的红色入口、奖励预览和左侧三个快捷入口。列表选中行另按标题位置核对。
    return (
        fraction(view[345:356, 588:726], RED) > 0.62
        and count(view[262:314, 543:768], WHITE) > 2300
        and count(view[246:401, 185:236], WHITE) > 1000
        and count(view[9:29, 766:789]) > 22
    )


def final_record(view):
    return (
        count(view[9:29, 766:789]) > 20
        and fraction(view[372:385, 603:746], BLUE) > 0.65
        and all(fraction(view[y - 6 : y + 6, 450:735], WHITE) > 0.7 for y in (201, 222, 243, 263))
        and count(view[87:131, 676:725], GOLD) > 75
    )


def friends(view):
    return (
        count(view[9:29, 766:789]) > 21
        and count(view[11:27, 680:699], GOLD) > 30
        and count(view[383:429, 101:698], RED) > 4700
        and (
            (count(view[237:269, 270:302], GOLD) > 154 and count(view[309:331, 102:229], PAPER) > 1230)
            or bonus_panel(view) is not None
        )
    )


def bonus_panel(view):
    # 初始属性、初始资金、专注上限、卖艺收入、星临者及各协助益友。选择头像时画布会移动。
    for i, (x, y) in enumerate(
        (
            (419, 308),
            (458, 369),
            (608, 369),
            (532, 396),
            (557, 425),
            (698, 276),
            (698, 171),
            (698, 379),
            (304, 276),
            (392, 171),
            (392, 379),
            (256, 425),
        )
    ):
        if (
            count(view[y - 85 : y - 32, x - 91 : x + 91], PAPER) > 6200
            and count(view[y - 83 : y - 61, x + 45 : x + 90], ((50, 80, 156), (180, 199, 253))) > 180
        ):
            return i, (x, y), count(view[y - 10 : y + 10, x - 85 : x + 85], GOLD) > 2160
    return None


def _journey_arrow(view) -> Point | None:
    """定位启行的红色圆钮，避开同列下方的重置键。"""
    # 国服 pageActivityScenarioMain 中 btnStartCultivation 的 ImgDec 直径为 96，按 1/3 缩小后约 32 像素。
    # 国服圆心约在 y=289，日服约在 y=319。用红绿差分离圆钮和国服同色的卷轴底纹。
    region = view[260:342, 558:604]
    _, g, r = cv2.split(region)
    mask = _in_range(region, *RED) & _in_range(cv2.subtract(r, g), 54, 255)
    for x, y, w, h, area in cv2.connectedComponentsWithStats(mask)[2][1:]:
        if 26 <= w <= 35 and 26 <= h <= 35 and 0.55 * w * h < area < 0.88 * w * h:
            cx, cy = int(x + w // 2), int(y + h // 2)
            # 中心只有箭头的细线比红底亮。缩放后细线会混入底色，不能按题字的金色取色。
            center = g[cy - 7 : cy + 8, cx - 6 : cx + 7]
            if 8 <= np.count_nonzero(center > 145) <= 60:
                return 558 + cx, 260 + cy
    return None


def hub(view) -> Point | None:
    """同时核对两栏题字、三个快捷入口和追忆进度，返回当前帧的启行坐标。"""
    if (
        all(count(view[40:194, x : x + 50], GOLD) > 45 for x in (554, 607))
        and all(175 < count(view[409:433, x - 12 : x + 12], ((0, 0, 0), (125, 121, 125))) < 450 for x in (34, 79, 124))
        and 138 < count(view[403:430, 737:782], ((0, 0, 0), (141, 129, 138))) < 750
    ):
        return _journey_arrow(view)
    return None


ENDINGS = ((210, 148), (400, 148), (592, 148), (306, 318), (496, 318))


def ending_book(view):
    if not (
        20 < count(view[9:29, 766:789]) < 220
        and count(view[186:397, 20:92], ((0, 0, 0), (120, 120, 120))) > 160
        and count(view[46:208, 304:326], WHITE) > 2440
        and count(view[201:416, 638:782], RED) > 2400
    ):
        return None
    # 「纳刀入鞘」本身是白底插画，需同时读下方评价字母的深色底纹。
    return tuple(
        count(view[y - 32 : y + 34, x - 38 : x + 38]) < 2350 or count(view[y + 33 : y + 65, x - 26 : x + 26], DARK) > 58
        for x, y in ENDINGS
    )


DARK = ((0, 0, 0), (110, 110, 110))


def ending_rewards(view):
    return (
        count(view[37:53, 400:501], PAPER) > 1090
        and count(view[36:54, 286:381], DARK) > 1090
        # 全部领完时三张卡片都会变暗，使用底部状态栏和关闭标识定位。
        and count(view[142:165, 674:692]) > 8
        and all(count(view[299:331, x - 25 : x + 25], WHITE) > 800 for x in (478, 544, 611))
        and count(view[333:366, 298:579], WHITE) > 4100
        and count(view[324:361, 292:587]) > 6300
    )


def soul_card(view):
    return (
        count(view[9:29, 766:789], ((50, 50, 50), (169, 169, 169))) > 108
        and fraction(view[309:356, 572:741], PAPER) > 0.85
        and fraction(view[396:432, 134:642], WHITE) > 0.83
        and count(view[368:396, 738:761], ((71, 60, 65), (172, 174, 174))) > 155
        and fraction(view[106:314, 137:476], WHITE) < 0.65
    )


def obtained(view):
    return (
        count(view[133:168, 362:436]) > 85
        and count(view[197:245, 339:460]) > 1730
        and count(view[316:353, 316:506]) < 340
        and count(view[60:179, 78:266], DARK) > 17000
        and count(view[129:211, 593:736], DARK) > 8500
    )


def mission_tab(view):
    if not (
        20 < count(view[9:29, 766:789]) < 110
        and count(view[18:80, 60:210], RED) > 1650
        and count(view[116:352, 172:225], DARK) > 900
    ):
        return None
    left, right = (count(view[17:33, x : x + 90], WHITE) for x in (296, 410))
    if left > 1030 and right < 338:
        return 0
    if right > 1030 and left < 338:
        return 1
    return None


def confirm_dialog(view):
    return (
        count(view[265:284, 493:565], ((0, 0, 0), (90, 90, 90))) > 940 and count(view[206:242, 233:576], PAPER) > 8900
    )


def mission_ready(view, tab):
    """可领取的任务排最前，页签同步显示红点。排除领奖动画中已经空掉的行。"""
    x = 387 if tab == 0 else 497
    return (
        count(view[7:21, x - 7 : x + 8], RED) >= 9
        and count(view[83:119, 626:650], DARK) > 35
        and count(view[83:119, 675:727], WHITE) > 930
    )


def starting_choices(view):
    return (
        25 < count(view[9:29, 766:789]) < 125
        and count(view[305:344, 288:762], WHITE) > 9200
        and count(view[101:254, 285:748], DARK) > 14415
        and count(view[32:190, 22:126], RED) > 3600
    )


def team_panel(view):
    return (
        count(view[9:29, 766:789]) > 296
        and count(view[189:249, 710:754], PAPER) > 1470
        and count(view[30:53, 745:770], ((60, 60, 60), (169, 169, 169))) > 127
        and count(view[362:388, 518:664], PAPER) > 2160
    )


def team_add(view):
    region = _in_range(view[87:409, 659:764], *RED)
    for x, y, w, h, area in cv2.connectedComponentsWithStats(region)[2][1:]:
        if 65 < w < 94 and 9 < h < 24 and area > 540:
            return (659 + int(x + w // 2), 87 + int(y + h // 2))
    return None


def selected_start(view):
    if not (25 < count(view[9:29, 766:789]) < 145):
        return None
    # 展开的五栏交错排列，按钮高度随栏位而变。
    mask = _in_range(view[325:432], *RED)
    mask = cv2.morphologyEx(mask, cv2.MORPH_CLOSE, np.ones((4, 12), np.uint8))
    for left, top, w, h, area in cv2.connectedComponentsWithStats(mask)[2][1:]:
        if not (143 < w < 172 and 16 < h < 31 and area > 2140):
            continue
        x, y = int(left + w // 2), int(325 + top + h // 2)
        i = round((x - 268) / 99)
        if (
            0 <= i < 5
            and abs(268 + 99 * i - x) < 12
            and fraction(view[y - 185 : y - 22, x - 95 : x + 95], WHITE) > 0.66
        ):
            return i, x, y
    return None


SHOP_TAB_LEFTS = (302, 424, 548)


def shop_tab(view):
    selected = [i for i, x in enumerate(SHOP_TAB_LEFTS) if count(view[57:71, x : x + 109], RED) > 860]
    return selected[0] if len(selected) == 1 else None


def shop_tab_visible(view, tab: int) -> bool | None:
    """未选中的页签有深色图标和文字。单摊位的空栏只有纸张底色，过渡帧不作判断。"""
    x = SHOP_TAB_LEFTS[tab]
    label = view[57:71, x : x + 109]
    ink = count(label, ((0, 0, 0), (190, 190, 190)))
    if 30 < ink < 600 and fraction(label, WHITE) > 0.55:
        return True
    if ink < 4 and fraction(label, PAPER) > 0.98:
        return False
    return None


def shop_item(view, point: Point):
    """购买键上方的商品图标和品名，避开按钮高亮和价格动画。"""
    x, y = point
    return view[y - 72 : y - 52, x - 159 : x + 41]


def equipment(view, focus):
    x, y = 471 + 241 * (focus % 2), 159 + 97 * (focus // 2)
    if (
        count(view[y - 72 : y - 63, x - 172 : x - 113], GREEN) > 154
        and count(view[y - 6 : y + 6, x - 37 : x + 37], RED) > 526
    ):
        return x, y
    return None


def meals(view):
    for x, y in ((471, 182), (712, 182), (471, 279), (712, 279)):
        if (
            count(view[y - 5 : y + 6, x - 35 : x + 35], RED) > 545
            and count(view[y - 59 : y - 25, x - 102 : x + 40], ((33, 33, 33), (184, 160, 164))) > 2260
        ):
            yield x, y


BRANCHES = ((400, 58), (224, 106), (575, 106), (116, 224), (671, 224))


def choose_ending(view, direction):
    if (
        count(view[395:411, 331:467], BLUE) < 1380
        or count(view[57:146, 338:490], DARK) < 3100
        or count(view[344:357, 271:537], WHITE) < 1680
    ):
        return None
    for i, (x, y) in enumerate(BRANCHES):
        if count(view[y - 19 : y + 19, x - 19 : x + 19], RED) > 450:
            if direction and i != direction:
                # 低于 S 的方向为灰色锁。先结算本轮，下一轮仍按缺少的结局规划。
                tx, ty = BRANCHES[direction]
                target = view[ty - 15 : ty + 15, tx - 15 : tx + 15]
                if cv2.cvtColor(target, cv2.COLOR_BGR2HSV)[:, :, 1].mean() > 51:
                    return "select_ending", BRANCHES[direction]
            return "ending", (400, 402)
    return None


def oil(view, focus):
    # 器材升满后原槽位替换成对应属性的精油，右下角保留黑底的属性标志。
    x, y = 471 + 241 * (focus % 2), 159 + 97 * (focus // 2)
    badge = view[y - 32 : y - 14, x - 100 : x - 83]
    if (
        count(view[y - 5 : y + 6, x - 35 : x + 35], RED) > 540
        and count(badge) > 28
        and count(badge, DARK) > 91
        and count(view[y - 72 : y - 63, x - 172 : x - 113], GREEN) < 80
    ):
        return x, y
    return None


def trial_menu(view):
    return (
        count(view[267:285, 605:693], RED) > 938
        and count(view[346:366, 718:763], ((39, 21, 39), (143, 86, 153))) > 216
        and count(view[20:142, 119:481]) > 10830
        and count(view[210:262, 544:740]) > 6320
    )


def same_screen(previous, current):
    """判断两次有效取帧间局部界面有没有变化。"""
    return previous is not None and cv2.absdiff(previous, current).mean() < 3


def skip_available(view):
    return count(view[294:359, 711:738]) > 85


def mission_claimed(view, row=0):
    """已领项会排到末尾，物品缩略图蒙灰并出现绿色对勾。"""
    y = 101 + 58 * row
    icon = view[y - 15 : y + 16, 624:653]
    if count(icon) > 40 or int(icon.max()) < 100:
        return False
    _, g, r = cv2.split(view[y - 10 : y + 6, 630:647])
    return np.count_nonzero(cv2.subtract(g, r) > 14) >= 10


def charms(view):
    """只检查第二栏有货的商品，情谊护符的效果数字和价格需另行核对。"""
    for slot in range(6):
        x, y = 471 + 241 * (slot % 2), 159 + 97 * (slot // 2)
        if (
            fraction(view[y - 6 : y + 6, x - 38 : x + 37], RED) > 0.61
            and count(view[y - 65 : y - 14, x - 145 : x - 100], ((0, 0, 0), (90, 91, 106))) > 430
            and count(view[y - 56 : y - 22, x - 138 : x - 110], GOLD) > 55
        ):
            yield x, y


def last_route_locked(view):
    """第五栏没有人物立绘，且中下部出现白色的解锁倒计时。"""
    return count(view[125:234, 691:763], DARK) < 930 and count(view[252:278, 693:763]) > 65


def desserts(view):
    """甜品在餐单末行。只在滚到底、完整显示底边及购买键后核价。"""
    for x in (712, 471):
        if (
            count(view[356:369, x - 35 : x + 35], RED) > 542
            and count(view[297:344, x - 80 : x + 38], ((0, 0, 0), (183, 157, 165))) > 2420
            and count(view[378:388, x - 140 : x + 35], PAPER) > 1190
        ):
            yield x, 363


def trial_records(view):
    # 首张记录居中，右侧是旧记录。底部红色「应用结局」键和四项属性分数同时出现。
    return (
        count(view[397:415, 619:751], RED) > 1530
        and count(view[309:323, 322:491], DARK) > 421
        and count(view[90:328, 55:229], PAPER) > 25500
        and count(view[100:129, 474:539], RED) > 210
        and count(view[9:29, 765:790]) > 40
    )


TRAINING_X = (297, 365, 435, 503)


def selected_training(view):
    """选中项升起，费用左侧出现银币。金色场景背景有时也会覆盖相邻项。"""
    candidates = [
        i
        for i, x in enumerate(TRAINING_X)
        if count(view[421:432, x - 21 : x + 21]) > 49 and count(view[423:430, x - 20 : x - 8]) > 15
    ]
    return candidates[0] if len(candidates) == 1 else None


def starborn_support(view):
    """星临者参与时固定排在协助队首。用灰蓝色头发及面部色块区分夏儿。"""
    b, _, r = view[79:85, 46:58].mean(axis=(0, 1))
    _, g, skin = view[92:96, 46:58].mean(axis=(0, 1))
    return 183 < b < 225 and 153 < r < 185 and 23 < b - r < 49 and skin > 185 and skin >= g - 5


# 冒险者工会，按下位、中位、上位的次序排列。
HUNTS = ((203, 106), (383, 106), (120, 226), (292, 226), (461, 226), (203, 346), (383, 346))
DEPOSITS = (300, 450, 700, 1000, 1200, 1500, 2000)


def guild(view):
    return (
        count(view[10:29, 766:792]) > 45
        and count(view[16:29, 336:461], ((81, 78, 75), (188, 184, 183))) > 800
        and all(count(view[y - 48 : y + 48, x - 48 : x + 48], DARK) > 2400 for x, y in HUNTS)
        and count(view[399:426, 562:750], RED) > 2200
    )


def hunt_details(view):
    return fraction(view[25:360, 556:762], PAPER) > 0.77 and count(view[409:425, 725:762]) > 24


def available_hunts(view):
    for i in reversed(range(len(HUNTS))):
        x, y = HUNTS[i]
        # 未解锁的黑色问号下方没有标题条，完成的委托会出现紫色横条和金色花纹。
        if count(view[y + 39 : y + 56, x - 39 : x + 39], DARK) < 735:
            continue
        if count(view[y + 26 : y + 37, x - 36 : x + 36], ((73, 55, 57), (142, 110, 115))) > 450:
            continue
        yield i


def hunt_selected(view, i):
    x, y = HUNTS[i]
    ring = _in_range(view[y - 41 : y + 41, x - 41 : x + 41], (72, 154, 211), (186, 235, 255))
    ring[14:68, 14:68] = 0
    return cv2.countNonZero(ring) > 380


def hunt_marker(view):
    """有凭证时地图右下会多出一枚红色狩猎图章。"""
    if count(view[377:428, 541:588], RED) > 360 and count(view[378:406, 547:580]) > 22:
        return 564, 400
    return None


def all_hunts_complete(view):
    return all(count(view[y + 26 : y + 37, x - 36 : x + 36], ((73, 55, 57), (142, 110, 115))) > 450 for x, y in HUNTS)


def assistants(view):
    """协助头像在项目切换时重新排列，左上名册每行相隔 46 像素。"""
    for i in range(7):
        y = 90 + i * 46
        if count(view[y - 16 : y + 16, 36:68], ((121, 121, 121), (255, 255, 255))) < 230:
            return i
    return 7


def bond_training(view, index):
    """触发情谊助力时，选中项目的右下边缘带有蓝紫色光晕。"""
    x = TRAINING_X[index]
    return count(view[360:391, x + 1 : x + 34], ((174, 70, 40), (255, 209, 199))) > 205


def full_archive(view):
    """四个档位都被占用时，卡片下多出一黑一金两个处理存档的按钮。"""
    return fraction(view[360:372, 292:389], DARK) > 0.48 and fraction(view[360:372, 411:504], GOLD) > 0.45
