"""整批联合派车求解器（纯标准库，无数据库依赖）。

输入是已经过 M3/M4/M5 管线的归一化数据：

* ``households``：每户的需求（请求键、请求时刻、重量、容积、有效楼层、作业分钟）；
* ``options``：每户的候选车次边，已按管线排位升序（``rank`` 从 1 开始），
  每条边携带车表运力/窗口、单车视角的到达/完工证据以及该车次已有的预约区间。

求解器给出满足全部硬约束的最优分配，目标层级见模块文档。搜索在小批量上做
完整的分支定界；节点预算耗尽时回退到确定性的“稀缺优先”贪心解，保证始终有
可对账的结果。
"""

from collections import defaultdict
from dataclasses import dataclass

from .contracts import CAPACITY_EPS, OUTCOME_PROMISED, OUTCOME_REASSIGNED, overlaps

NODE_LIMIT = 200_000


@dataclass(frozen=True)
class Plan:
    edition: int
    clock: int | None
    households: tuple
    options: tuple
    assignment: dict            # household index -> option dict
    windows: dict               # (route, household) -> (start, finish)
    route_stops: dict           # route key -> list[option]（按作业顺序）
    exact: bool
    nodes: int
    greedy_assignment: dict
    blockers: dict              # household index -> list[diagnostic dict]

    def assigned_count(self):
        return len(self.assignment)


def _route_record(option):
    """从任意一条边还原车次（车表记录）的静态约束。"""
    return {
        'route': option['route'],
        'truck': option.get('truck'),
        'revision': option.get('revision'),
        'label': option.get('label', ''),
        'group': option.get('group', ''),
        'edition': option.get('edition'),
        'opens': int(option['opens']),
        'closes': int(option['closes']),
        'travel_min': int(option.get('travel_min', 0)),
        'cap_kg': float(option['cap_kg']),
        'cap_l': int(option['cap_l']),
        'reservations': tuple((int(left), int(right)) for left, right in option.get('reservations', ())),
    }


def route_schedule(route, stops):
    """模拟一辆车次上多个站点的顺接作业。

    站点按单车证据中的到达时刻（其次按户序号）排序；首站沿用裁决给出的
    ``arrival``（已包含对预约的一次顺移），后续站点在前一站完工后立即开始。
    每个站点的作业区间若与既有预约（左闭右开）相交，就顺移到该预约结束；
    最终完工超过车次 ``closes`` 即末单赶不上收工。

    返回 ``(windows_by_household, last_finish, failure_code)``。
    """
    ordered = sorted(stops, key=lambda item: (int(item['arrival']), int(item['household'])))
    windows = {}
    cursor = None
    reservations = route['reservations']
    for stop in ordered:
        handling_seconds = int(stop['handling_minutes']) * 60
        start = int(stop['arrival']) if cursor is None else cursor
        for _ in range(len(reservations) + 2):
            finish = start + handling_seconds
            clash = next(((left, right) for left, right in reservations
                          if overlaps(start, finish, left, right)), None)
            if clash is None:
                break
            start = max(start, clash[1])
        finish = start + handling_seconds
        if start < route['opens'] - CAPACITY_EPS:
            return None, None, 'RECORD_NOT_OPEN'
        if finish > route['closes'] + CAPACITY_EPS:
            return None, None, 'LOADING_EXCEEDS_PICKUP_WINDOW'
        windows[int(stop['household'])] = (start, finish)
        cursor = finish
    return windows, cursor, None


def route_feasible(route, stops):
    """联合硬约束：重量/容积合计 + 顺接时刻与收工截止。"""
    total_kg = sum(float(stop['weight_kg']) for stop in stops)
    total_l = sum(int(stop['volume_l']) for stop in stops)
    if total_kg > route['cap_kg'] + CAPACITY_EPS:
        return False, 'VEHICLE_CAPACITY_EXCEEDED', {'dimension': 'weight_kg',
                                                     'total': round(total_kg, 6),
                                                     'limit': route['cap_kg']}
    if total_l > route['cap_l'] + CAPACITY_EPS:
        return False, 'VEHICLE_CAPACITY_EXCEEDED', {'dimension': 'volume_l',
                                                     'total': total_l,
                                                     'limit': route['cap_l']}
    _, _, failure = route_schedule(route, stops)
    if failure:
        return False, failure, {}
    return True, None, {}


def index_inputs(households, options):
    households = tuple(sorted(households, key=lambda h: int(h['index'])))
    edges = defaultdict(list)
    routes = {}
    for option in options:
        edges[int(option['household'])].append(option)
        routes.setdefault(option['route'], _route_record(option))
    for hi in edges:
        edges[hi].sort(key=lambda o: (int(o['rank']), int(o['household']), o['route']))
    return households, dict(edges), routes


def scarcity_greedy(households, edges, routes):
    """确定性基线：可选车次越少的户越先派；每户取第一个仍满足联合约束的排名边。

    这正是题述“先保住只有一辆车可选的邻户，有备选的户再换车”的处置顺序，
    同时作为精确搜索的初始上界候选。
    """
    assigned = {}
    stops = defaultdict(list)
    blockers = defaultdict(list)
    order = sorted(households, key=lambda h: (len(edges.get(int(h['index']), ())), int(h['index'])))
    for household in order:
        hi = int(household['index'])
        chosen = None
        for option in edges.get(hi, ()):  # 排名顺序
            route = routes[option['route']]
            ok, code, detail = route_feasible(route, stops[option['route']] + [option])
            if ok:
                chosen = option
                break
            blockers[hi].append({'route': option['route'], 'rank': int(option['rank']),
                                 'reason': code, **detail})
        if chosen is not None:
            assigned[hi] = chosen
            stops[chosen['route']].append(chosen)
    return assigned, dict(stops), dict(blockers)


def _objective(assignment, households, edges, windows):
    """返回可按字典序最大化的目标向量与确定性签名。

    1) 承诺户数最多；2) 其中只有一个可选车次的户最多（保护邻户）；
    3) 稀缺加权（备选越少权重越高）；4) 排名代价最小（尽量不换车）；
    5) 总等待秒数最小（换车也尽量少等）。
    """
    degree = {int(h['index']): len(edges.get(int(h['index']), ())) for h in households}
    max_degree = max(degree.values(), default=0) or 1
    served = len(assignment)
    single = sum(1 for hi in assignment if degree.get(hi, 0) == 1)
    scarcity = sum(max_degree - degree.get(hi, 0) + 1 for hi in assignment)
    rank_cost = sum(int(option['rank']) for option in assignment.values())
    at_by_h = {int(h['index']): int(h['at']) for h in households}
    wait = 0
    for hi, option in assignment.items():
        window = windows.get((option['route'], hi))
        finish = window[1] if window else int(option['finish'])
        wait += max(0, finish - at_by_h.get(hi, finish))
    signature = tuple(sorted((hi, option['route'], int(option['rank']))
                             for hi, option in assignment.items()))
    return (served, single, scarcity, -rank_cost, -wait), signature


def _windows_for(assignment, routes):
    stops = defaultdict(list)
    for hi, option in assignment.items():
        stops[option['route']].append(option)
    windows = {}
    for route_key, route_stops in stops.items():
        route = routes[route_key]
        route_windows, _, _ = route_schedule(route, route_stops)
        if route_windows:
            for hi, window in route_windows.items():
                windows[(route_key, hi)] = window
    return windows


def solve(households, options, *, edition=0, clock=None, node_limit=NODE_LIMIT):
    households, edges, routes = index_inputs(households, options)
    greedy_assignment, greedy_stops, greedy_blockers = scarcity_greedy(households, edges, routes)

    best = dict(greedy_assignment)
    best_windows = _windows_for(best, routes)
    best_key, best_sig = _objective(best, households, edges, best_windows)

    order = sorted((int(h['index']) for h in households),
                   key=lambda hi: (len(edges.get(hi, ())), hi))
    degree = {int(h['index']): len(edges.get(int(h['index']), ())) for h in households}
    max_degree = max(degree.values(), default=0) or 1
    min_rank = {hi: min((int(o['rank']) for o in edges.get(hi, ())), default=0)
                for hi in order}
    assignment = {}
    stops = defaultdict(list)
    nodes = 0
    exhausted = False

    def consider(candidate):
        nonlocal best, best_key, best_sig
        candidate_windows = _windows_for(candidate, routes)
        key, signature = _objective(candidate, households, edges, candidate_windows)
        if key > best_key or (key == best_key and signature < best_sig):
            best = dict(candidate)
            best_key, best_sig = key, signature

    def dfs(position):
        nonlocal nodes, exhausted
        nodes += 1
        if nodes > node_limit:
            exhausted = True
            return
        if position == len(order):
            consider(assignment)
            return
        todo = order[position:]
        # 字典序目标的分量-wise 乐观上界：任何完成方案都不可能超过它。
        served_cur = len(assignment)
        single_cur = sum(1 for hi in assignment if degree.get(hi) == 1)
        scarcity_cur = sum(max_degree - degree.get(hi, 0) + 1 for hi in assignment)
        rank_cur = sum(int(option['rank']) for option in assignment.values())
        served_ub = served_cur + sum(1 for hi in todo if edges.get(hi))
        single_ub = single_cur + sum(1 for hi in todo if degree.get(hi) == 1)
        scarcity_ub = scarcity_cur + sum(max_degree - degree.get(hi, 0) + 1 for hi in todo)
        rank_lb = rank_cur + sum(min_rank[hi] for hi in todo if edges.get(hi))
        ub_key = (served_ub, single_ub, scarcity_ub, -rank_lb, 0)
        if ub_key < best_key:
            return
        hi = order[position]
        for option in edges.get(hi, ()):
            route = routes[option['route']]
            ok, _, _ = route_feasible(route, stops[option['route']] + [option])
            if not ok:
                continue
            assignment[hi] = option
            stops[option['route']].append(option)
            dfs(position + 1)
            stops[option['route']].pop()
            del assignment[hi]
            if exhausted:
                return
        # 该户留空也是合法分支。
        dfs(position + 1)

    dfs(0)

    # 以最优分配重建车次日程与逐户受阻诊断。
    final_windows = _windows_for(best, routes)
    final_stops = defaultdict(list)
    for hi, option in best.items():
        final_stops[option['route']].append(option)

    blockers = defaultdict(list)
    for household in households:
        hi = int(household['index'])
        if hi in best:
            continue
        for option in edges.get(hi, ()):
            route = routes[option['route']]
            ok, code, detail = route_feasible(route, final_stops[option['route']] + [option])
            if not ok:
                blockers[hi].append({'route': option['route'], 'rank': int(option['rank']),
                                     'reason': code, **detail})
            else:
                # 加到最终方案上可行却仍未入选：说明全局最优在该户与其他户之间
                # 做了目标取舍（搜索已枚举），记录为排程占位冲突之外的取舍。
                blockers[hi].append({'route': option['route'], 'rank': int(option['rank']),
                                     'reason': 'DISPATCH_OPTIMIZED_OUT'})
    # 贪心诊断里的硬约束受阻同样保留，便于解释“为什么换车/留空”。
    for hi, notes in greedy_blockers.items():
        if hi not in blockers:
            blockers[hi] = notes

    return Plan(edition=int(edition or 0), clock=clock, households=households,
                options=tuple(options), assignment=best, windows=final_windows,
                route_stops=dict(final_stops), exact=not exhausted, nodes=nodes,
                greedy_assignment=greedy_assignment, blockers=dict(blockers))


def outcome_for(option):
    return OUTCOME_PROMISED if int(option['rank']) == 1 else OUTCOME_REASSIGNED
