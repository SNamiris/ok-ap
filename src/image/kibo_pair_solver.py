"""奇波好伙伴（连连看式）求解器。

规则：两张图案相同的牌，可以用不超过两处折弯的横竖折线连通，
折线不穿过任何未消除的牌；允许绕到棋盘最外圈一格。

纯逻辑（只依赖标准库），不碰视觉与任务框架，便于单独单测：
    uv run python -m unittest tests.test_kibo_pair_solver
"""

from collections import deque

# 上、下、左、右。顺序固定，用于 BFS 的方向编码。
DIRECTIONS = ((0, -1), (0, 1), (-1, 0), (1, 0))


def _passable(cells, point, target):
    """该格能否通行：空格可以，终点牌可以，其它牌不行。"""
    return point == target or point not in cells


def connect_turns(cells, start, end, outer, limit=2):
    """返回 start→end 的最少折弯数（0/1/2），不通返回 None。

    分层搜索：先只允许 0 折，再 1 折，再 2 折，
    这样第一次成功时拿到的就是最少折弯数。
    """
    if start == end or start not in cells or end not in cells:
        return None
    a, b = cells.get(start), cells.get(end)
    # 认不出来的牌（label < 0）只能当障碍，不能当配对端点：两个未知格
    # 的 label 都是 -1，直接比相等会让「??」通过连通判定，复核又把
    # 这种计划当成合法，于是按两张根本没认出来的牌去点。
    if a is None or b is None or a < 0 or b < 0:
        return None
    if a != b:
        return None

    for allowed in range(limit + 1):
        result = _search(cells, start, end, outer, allowed)
        if result is not None:
            return result
    return None


def _search(cells, start, end, outer, allowed):
    lo_x, lo_y, hi_x, hi_y = outer
    best = {}
    queue = deque()
    for direction, (dx, dy) in enumerate(DIRECTIONS):
        nxt = (start[0] + dx, start[1] + dy)
        if not (lo_x <= nxt[0] <= hi_x and lo_y <= nxt[1] <= hi_y):
            continue
        if not _passable(cells, nxt, end):
            continue
        best[(nxt[0], nxt[1], direction)] = 0
        queue.append((nxt[0], nxt[1], direction, 0))

    while queue:
        x, y, direction, turns = queue.popleft()
        if (x, y) == end:
            return turns
        for nd, (dx, dy) in enumerate(DIRECTIONS):
            nt = turns + (0 if nd == direction else 1)
            if nt > allowed:
                continue
            nxt = (x + dx, y + dy)
            if not (lo_x <= nxt[0] <= hi_x and lo_y <= nxt[1] <= hi_y):
                continue
            if not _passable(cells, nxt, end):
                continue
            state = (nxt[0], nxt[1], nd)
            if best.get(state, 9) <= nt:
                continue
            best[state] = nt
            queue.append((nxt[0], nxt[1], nd, nt))
    return None


def _openness(cells, point):
    """该牌周围有几个空位：空位越多说明它在边上，优先消掉能打开局面。"""
    return sum(1 for dx, dy in DIRECTIONS if (point[0] + dx, point[1] + dy) not in cells)


def outer_bounds(cells, padding=1):
    """按「有牌的格子」推一个坐标范围；棋盘可能有空边，正式调用应传 grid_bounds。"""
    if not cells:
        return (0, 0, 0, 0)
    xs = [pos[0] for pos in cells]
    ys = [pos[1] for pos in cells]
    return (
        min(xs) - padding,
        min(ys) - padding,
        max(xs) + padding,
        max(ys) + padding,
    )


def grid_bounds(cols, rows, padding=1):
    """按棋盘尺寸给坐标范围：padding=1 表示允许绕到棋盘外一圈。

    空列/空行也是通路，所以范围必须来自棋盘尺寸，而不是「有牌格子」的极值。
    """
    return (-padding, -padding, max(cols - 1, 0) + padding, max(rows - 1, 0) + padding)


def find_moves(cells, bounds=None, padding=1):
    """枚举所有可连的对，按（折弯数、局面开放度）排序。

    cells: {(col, row): label}，label 为负数表示识别不确定：永不参与配对，
    但仍占格挡路（传进来的就是盘面全量，别先滤掉）。
    bounds: (lo_x, lo_y, hi_x, hi_y)；不传则按有牌格子的极值外扩 padding。
    返回 [(a, b, turns)]。
    """
    if bounds is None:
        bounds = outer_bounds(cells, padding)
    grouped = {}
    for pos, label in cells.items():
        if label is None or label < 0:
            continue
        grouped.setdefault(label, []).append(pos)

    moves = []
    for positions in grouped.values():
        if len(positions) < 2:
            continue
        positions.sort()
        for i in range(len(positions)):
            for j in range(i + 1, len(positions)):
                a, b = positions[i], positions[j]
                turns = connect_turns(cells, a, b, bounds)
                if turns is None:
                    continue
                moves.append((a, b, turns))

    moves.sort(key=lambda move: (move[2], -(_openness(cells, move[0]) + _openness(cells, move[1]))))
    return moves


def best_move(cells, blocked=frozenset(), bounds=None, padding=1):
    """取第一个没被拉黑的可行对。"""
    for a, b, turns in find_moves(cells, bounds, padding):
        if (a, b) in blocked or (b, a) in blocked:
            continue
        return a, b, turns
    return None


def plan_all(cells, bounds=None, blocked=frozenset(), padding=1, limit=0):
    """一次性排出整局的消除顺序。

    做法是「边算边模拟移除」：每步在当前剩余牌里挑一对能连的，
    假定它被消掉、从盘面拿掉，再挑下一对。因为消牌只会让通路变多，
    按「先 0 折、再边角」的贪心几乎总能一路消到底；真卡住时就把
    已经排好的部分交出去，由任务层重读画面再排一次。

    Args:
        cells: {(col, row): label}
        bounds: (lo_x, lo_y, hi_x, hi_y)，一般传 grid_bounds(cols, rows, padding)
        blocked: 复核失败过的「对」，跳过
        limit: 最多排多少对（0 表示不限）

    Returns:
        (plan, remaining)：plan 为 [(a, b, turns), ...] 按执行顺序，
        remaining 为排不完时剩下的牌（含未知牌——它永远排不进计划）。
    """
    if bounds is None:
        bounds = outer_bounds(cells, padding)
    # 全部牌都留在盘上当障碍：未知牌（label<0）只是不参与配对（find_moves
    # 里跳过），但仍然是占格的真牌。以前在这里把它过滤掉，未知牌就「消失」
    # 成空格，0 折路径直接从它身上穿过去 → 游戏不认，复核报「N 对没消」。
    remaining = dict(cells)
    plan = []
    while limit <= 0 or len(plan) < limit:
        pick = None
        for a, b, turns in find_moves(remaining, bounds):
            if (a, b) in blocked or (b, a) in blocked:
                continue
            pick = (a, b, turns)
            break
        if pick is None:
            break
        remaining.pop(pick[0], None)
        remaining.pop(pick[1], None)
        plan.append(pick)
    return plan, remaining


def replay_check(cells, plan, bounds=None, padding=1):
    """校验一份计划：按顺序逐步模拟移除，每一步都必须真的连得上。

    与 plan_all 同一套语义：未知牌留在盘上当障碍，只从盘上拿掉被消的对。
    返回第一个失败的下标；全部通过返回 -1。
    """
    if bounds is None:
        bounds = outer_bounds(cells, padding)
    remaining = dict(cells)
    for index, (a, b, _) in enumerate(plan):
        if a not in remaining or b not in remaining:
            return index
        if connect_turns(remaining, a, b, bounds) is None:
            return index
        remaining.pop(a, None)
        remaining.pop(b, None)
    return -1


def type_counts(cells):
    """每种图案还剩几张（丢弃识别不确定的牌）。"""
    counts = {}
    for label in cells.values():
        if label is None or label < 0:
            continue
        counts[label] = counts.get(label, 0) + 1
    return counts


def pairable_types(cells):
    """至少有 2 张相同图案的种类数；为 0 说明识别已经失效。"""
    return sum(1 for value in type_counts(cells).values() if value >= 2)
