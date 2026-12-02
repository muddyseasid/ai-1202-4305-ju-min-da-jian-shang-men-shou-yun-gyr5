"""把既有 M1–M7 管线的一批裁决结果适配为整批派车计划，并渲染为 JSON 安全结构。"""

from collections import Counter, defaultdict
import math

from ..lift_constraints.contracts import StairRequest
from ..primitives import Problem, record
from .contracts import (ENGINE, MAX_BATCH, REASON_CAPACITY, REASON_DEADLINE,
                        REASON_NO_FEASIBLE, REASON_NO_RANKED_TRUCK,
                        handling_minutes)
from .planner import _route_record, index_inputs, outcome_for, route_schedule, solve


def _scalar_evidence(details):
    return {key: value for key, value in dict(details).items()
            if isinstance(value, (str, int, float, bool)) or value is None}


def plan_from_bundles(edition, bundles, clock=None):
    """``bundles`` 是同一 ``QuerySession`` 顺序产出的 AnswerBundle 列表。

    所有 bundle 的词典/索引/裁决版号都来自会话启动时锁定的同一份生效车表
    （``edition``），因此整批召回与排位天然只认一份车表。
    """
    households = []
    options = []
    withheld = {}
    versions = None
    for index, bundle in enumerate(bundles):
        frame = bundle.request
        terms = bundle.terms
        retrieval = bundle.retrieval
        policy = bundle.policy
        live = bundle.snapshot
        if versions is None:
            versions = {'terms': terms.edition, 'index': retrieval.edition,
                        'policy': policy.edition, 'dispatch': edition.number}
        needs = StairRequest.read(terms.facts)
        effective_floor = 0 if needs.has_lift or needs.kerb_ok else needs.floor
        minutes = handling_minutes(effective_floor, needs.volume_l)
        households.append({
            'index': index,
            'request': frame.request,
            'at': frame.at,
            'weight_kg': needs.weight_kg,
            'volume_l': needs.volume_l,
            'floor': effective_floor,
            'handling_minutes': minutes,
        })
        withheld[index] = [
            {'route': decision.hit.row['key'], 'reason': decision.reason,
             **_scalar_evidence(decision.details)}
            for decision in policy.withheld
        ]
        for rank, decision in enumerate(policy.allowed, 1):
            row = decision.hit.row
            fields = row['fields']
            route_key = row['key']
            signal = live.states.get(route_key)
            reservations = ()
            if signal is not None:
                reservations = tuple(sorted(
                    (int(claim['opens']), int(claim['closes']))
                    for claim in signal.reservations
                    if 'opens' in claim and 'closes' in claim
                ))
            details = decision.details
            options.append({
                'household': index,
                'route': route_key,
                'edition': decision.hit.edition,
                'rank': rank,
                'truck': fields['truck'],
                'revision': row['revision'],
                'label': row.get('label', ''),
                'group': row.get('group', ''),
                'opens': row['opens'],
                'closes': row['closes'],
                'travel_min': fields['travel_min'],
                'cap_kg': fields['remaining_kg'],
                'cap_l': fields['remaining_l'],
                'weight_kg': needs.weight_kg,
                'volume_l': needs.volume_l,
                'handling_minutes': details.get('handling_minutes', minutes),
                'arrival': details.get('arrival', frame.at + fields['travel_min'] * 60),
                'finish': details.get('finish', frame.at + fields['travel_min'] * 60
                                      + minutes * 60),
                'score': decision.value,
                'reason': decision.reason,
                'reservations': reservations,
            })
    if clock is None and bundles:
        clock = bundles[0].request.at
    plan = solve(households, options, edition=edition.number, clock=clock)
    return render_plan(plan, edition_stamp=edition.stamp, withheld=withheld,
                       versions=versions)


def plan_dispatch(document):
    """不依赖数据库的纯字典入口，便于直接构造调度请求/单测。

    文档形状：``{'edition': int?, 'clock': int?, 'households': [...], 'options': [...]}``，
    字段与 ``planner.solve`` 的归一化输入一致。
    """
    payload = record(document, 'dispatch')
    households = payload.get('households')
    options = payload.get('options')
    if type(households) is not list or type(options) is not list:
        raise Problem('DISPATCH_INPUT_REQUIRED', 'households/options')
    if len(households) > MAX_BATCH:
        raise Problem('BATCH_TOO_LARGE', 'queries')
    plan = solve(households, options, edition=payload.get('edition', 0),
                 clock=payload.get('clock'))
    return render_plan(plan)


def _primary_unassigned_reason(notes, edge_count):
    if edge_count == 0:
        return REASON_NO_RANKED_TRUCK
    ranked_one = next((note for note in notes if note.get('rank') == 1), None)
    code = (ranked_one or {}).get('reason')
    if code == REASON_CAPACITY:
        return REASON_CAPACITY
    if code == REASON_DEADLINE:
        return REASON_DEADLINE
    concrete = {note.get('reason') for note in notes if note.get('reason') in
                (REASON_CAPACITY, REASON_DEADLINE)}
    if concrete == {REASON_CAPACITY}:
        return REASON_CAPACITY
    if concrete == {REASON_DEADLINE}:
        return REASON_DEADLINE
    return REASON_NO_FEASIBLE


def render_plan(plan, *, edition_stamp=None, withheld=None, versions=None):
    households = {int(h['index']): h for h in plan.households}
    _, edges, routes = index_inputs(plan.households, plan.options)
    withheld = withheld or {}

    assignments = []
    for hi in sorted(households):
        option = plan.assignment.get(hi)
        if option is None:
            continue
        household = households[hi]
        start, finish = plan.windows[(option['route'], hi)]
        degree = len(edges.get(hi, ()))
        assignments.append({
            'index': hi,
            'request': household['request'],
            'outcome': outcome_for(option),
            'route': option['route'],
            'truck': option['truck'],
            'group': option.get('group', ''),
            'label': option.get('label', ''),
            'record_revision': option['revision'],
            'edition': option.get('edition', plan.edition),
            'rank': int(option['rank']),
            'ranked_option_count': degree,
            'switched': int(option['rank']) > 1,
            'business_reason': option.get('reason', 'WINDOW_PROMISABLE'),
            'promised_window': {'opens': start, 'closes': finish},
            'arrival': start,
            'finish': finish,
            'handling_minutes': int(household['handling_minutes']),
            'wait_seconds': max(0, finish - int(household['at'])),
            'demand': {'weight_kg': household['weight_kg'], 'volume_l': household['volume_l']},
        })

    unassigned = []
    for hi in sorted(households):
        if hi in plan.assignment:
            continue
        household = households[hi]
        notes = plan.blockers.get(hi, [])
        degree = len(edges.get(hi, ()))
        reason = _primary_unassigned_reason(notes, degree)
        entry = {
            'index': hi,
            'request': household['request'],
            'outcome': 'DISPATCH_UNASSIGNED',
            'reason': reason,
            'candidate_count': degree,
            'demand': {'weight_kg': household['weight_kg'], 'volume_l': household['volume_l']},
            'blockers': [dict(note) for note in notes],
        }
        if withheld.get(hi):
            entry['recall_dispositions'] = withheld[hi]
        unassigned.append(entry)

    route_views = []
    for route_key in sorted(routes):
        route = routes[route_key]
        stops = plan.route_stops.get(route_key, [])
        windows, last_finish, _ = route_schedule(route, stops) if stops else (None, None, None)
        total_kg = round(sum(float(o['weight_kg']) for o in stops), 6)
        total_l = sum(int(o['volume_l']) for o in stops)
        ordered_stops = sorted(stops, key=lambda o: (int(o['arrival']), int(o['household'])))
        stop_views = []
        for option in ordered_stops:
            hi = int(option['household'])
            window = (windows or {}).get(hi) or plan.windows.get((route_key, hi))
            stop_views.append({
                'index': hi,
                'request': households[hi]['request'] if hi in households else None,
                'route_rank': int(option['rank']),
                'promised_window': {'opens': window[0], 'closes': window[1]} if window else None,
                'handling_minutes': int(option['handling_minutes']),
            })
        route_views.append({
            'route': route_key,
            'truck': route['truck'],
            'group': route['group'],
            'label': route['label'],
            'record_revision': route['revision'],
            'edition': route['edition'] if route['edition'] is not None else plan.edition,
            'window': {'opens': route['opens'], 'closes': route['closes']},
            'capacity': {'weight_kg': route['cap_kg'], 'volume_l': route['cap_l']},
            'load': {'weight_kg': total_kg, 'volume_l': total_l},
            'spare': {'weight_kg': round(route['cap_kg'] - total_kg, 6),
                      'volume_l': int(route['cap_l'] - total_l)},
            'assigned_count': len(stops),
            'first_start': stop_views[0]['promised_window']['opens'] if stop_views and stop_views[
                0]['promised_window'] else None,
            'last_finish': last_finish,
            'closes': route['closes'],
            'deadline_margin_seconds': (route['closes'] - last_finish) if last_finish is not None else None,
            'reservations': [{'opens': left, 'closes': right} for left, right in route['reservations']],
            'stops': stop_views,
        })

    outcome_counts = Counter(item['outcome'] for item in assignments)
    reason_counts = Counter(item['reason'] for item in unassigned)
    degree_by_h = {hi: len(edges.get(hi, ())) for hi in households}
    single_total = sum(1 for hi, degree in degree_by_h.items() if degree == 1)
    single_committed = sum(1 for item in assignments if item['ranked_option_count'] == 1)
    candidate_editions = sorted({int(o.get('edition') or plan.edition) for o in plan.options})

    summary = {
        'households': len(households),
        'committed': len(assignments),
        'unassigned': len(unassigned),
        'promised_top_rank': outcome_counts.get('DISPATCH_PROMISED', 0),
        'reassigned_alternatives': outcome_counts.get('DISPATCH_REASSIGNED', 0),
        'single_option_households': single_total,
        'single_option_committed': single_committed,
        'candidate_routes': len(routes),
        'routes_used': sum(1 for view in route_views if view['assigned_count']),
        'total_load_kg': round(sum(item['demand']['weight_kg'] for item in assignments), 6),
        'total_load_l': sum(item['demand']['volume_l'] for item in assignments),
        'rank_cost': sum(item['rank'] for item in assignments),
        'total_wait_seconds': sum(item['wait_seconds'] for item in assignments),
        'exact_optimization': plan.exact,
        'search_nodes': plan.nodes,
        'outcomes': dict(outcome_counts),
        'unassigned_reasons': dict(reason_counts),
    }
    return {
        'engine': ENGINE,
        'operation': 'batch-dispatch',
        'edition': plan.edition,
        'settings_stamp': edition_stamp,
        'clock': plan.clock,
        'consistency': {
            'single_effective_edition': True,
            'effective_edition': plan.edition,
            'candidate_editions': candidate_editions,
            'all_candidates_share_edition': candidate_editions == [plan.edition]
            or not candidate_editions,
        },
        'versions': versions or {'terms': plan.edition, 'index': plan.edition,
                                  'policy': plan.edition, 'dispatch': plan.edition},
        'households': [
            {'index': hi, 'request': households[hi]['request'], 'at': households[hi]['at'],
             'demand': {'weight_kg': households[hi]['weight_kg'],
                        'volume_l': households[hi]['volume_l'],
                        'effective_floor': households[hi]['floor']},
             'option_count': degree_by_h[hi]}
            for hi in sorted(households)
        ],
        'assignments': assignments,
        'unassigned': unassigned,
        'routes': route_views,
        'summary': summary,
    }
