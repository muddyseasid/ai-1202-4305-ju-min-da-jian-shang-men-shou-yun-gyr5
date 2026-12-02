"""M8 整批联合派车：稀缺户保护、换车等待、运力/收工约束、占槽与车表版号一致性。"""

import io
import json
from contextlib import redirect_stdout
from pathlib import Path

from bulkyround import __main__ as cli
from bulkyround.dispatch import plan_dispatch, solve
from bulkyround.http_api import dispatch as http_dispatch
from bulkyround.primitives import Problem, stable
from tests import Workspace


def row(key, *, label, tags=('家具', '收运'), group='north', truck='alpha-truck',
         crew=2, platform=True, radius=20.0, kg=100.0, liters=1000, stairs=4,
         travel=10, opens=None, closes=None, revision=1, audience=('reader', 'reviewer'),
         body=None):
    return {
        'key': key,
        'revision': revision,
        'label': label,
        'body': body or f'{label}，家具收运运力记录，支持批量上门。',
        'market': 'depot',
        'group': group,
        'opens': opens if opens is not None else 1796173200,
        'closes': closes if closes is not None else 1796198400,
        'audience': list(audience),
        'tags': list(tags),
        'fields': {
            'crew': crew, 'platform': platform, 'radius_km': radius,
            'remaining_kg': kg, 'remaining_l': liters, 'stairs': stairs,
            'travel_min': travel, 'truck': truck,
        },
    }


def household(request, *, floor=3, lift=False, kerb=False, kg=60.0, liters=100,
              distance=5.0, at=1796176800, query='约 拉旧家具', limit=10):
    return {'request': request, 'query': query, 'at': at, 'limit': limit,
            'facts': {'floor': floor, 'has_lift': lift, 'weight_kg': kg,
                      'volume_l': liters, 'distance_km': distance, 'kerb_ok': kerb}}


class TestBatchDispatch(Workspace):
    T = 1796176800

    def publish(self, rows, batch='dispatch-catalog', aliases=None, expected=0, at=None):
        self.desk.stage({'batch': batch, 'rows': rows})
        return self.desk.release({'batch': batch, 'expected': expected,
                                  'aliases': self.case['aliases'] if aliases is None else aliases,
                                  'at': self.T if at is None else at})

    def reservation(self, target, opens, closes, *, event=None, at=None, request='existing-booking'):
        return self.desk.update({'event': event or f'res-{target}-{opens}', 'target': target,
                                 'revision': 1, 'kind': 'reservation',
                                 'at': self.T - 120 if at is None else at,
                                 'data': {'request': request, 'opens': opens, 'closes': closes}})

    def block(self, target, *, event=None):
        return self.desk.update({'event': event or f'block-{target}', 'target': target,
                                'revision': 1, 'kind': 'block', 'at': self.T - 10, 'data': {}})

    def plan(self, queries, actor=None):
        return self.desk.lookup_many({'queries': queries}, actor or self.reader)['dispatch']

    def assignment_map(self, plan):
        return {item['request']: item for item in plan['assignments']}

    def test_switching_flexible_household_saves_single_option_neighbor(self):
        # 题述主场景：两户都首选 alpha；唯一可选 alpha 的邻户受保护，
        # 有 beta 备选的住户换车（且因既有预约更晚完工、多等），最终多接一户。
        self.publish([
            row('truck-alpha', label='家具收运主力升降车', kg=90, stairs=4, crew=2),
            row('truck-beta', label='家具收运备用路边车', group='south', truck='beta-truck',
                crew=1, stairs=0, kg=200, liters=2000),
        ])
        # beta 的早段已被既有预约占掉，单车视角下 beta 排位落到 alpha 之后。
        self.reservation('truck-beta', self.T + 300, self.T + 1800)
        plan = self.plan([
            household('h-only-alpha', kg=60, liters=100, floor=3),
            household('h-flex', kg=40, liters=100, floor=0, kerb=True),
        ])
        self.assertEqual(plan['edition'], 1)
        self.assertTrue(plan['consistency']['all_candidates_share_edition'])
        self.assertEqual(plan['summary']['committed'], 2)
        self.assertEqual(plan['summary']['unassigned'], 0)
        self.assertEqual(plan['summary']['reassigned_alternatives'], 1)
        self.assertEqual(plan['summary']['promised_top_rank'], 1)
        self.assertEqual(plan['summary']['single_option_committed'], 1)

        chosen = self.assignment_map(plan)
        only = chosen['h-only-alpha']
        flex = chosen['h-flex']
        self.assertEqual((only['route'], only['rank'], only['outcome']),
                         ('truck-alpha', 1, 'DISPATCH_PROMISED'))
        self.assertEqual(only['promised_window'], {'opens': self.T + 600, 'closes': self.T + 1380})
        self.assertEqual((flex['route'], flex['rank'], flex['outcome']),
                       ('truck-beta', 2, 'DISPATCH_REASSIGNED'))
        self.assertTrue(flex['switched'])
        # 换车后窗口被既有预约顺移到预约结束之后，且比 alpha 首选更晚（多等）。
        self.assertEqual(flex['promised_window'], {'opens': self.T + 1800, 'closes': self.T + 2220})
        self.assertGreater(flex['wait_seconds'], only['wait_seconds'])

        routes = {view['route']: view for view in plan['routes']}
        self.assertEqual(routes['truck-alpha']['load'], {'weight_kg': 60.0, 'volume_l': 100})
        self.assertEqual(routes['truck-alpha']['spare'], {'weight_kg': 30.0, 'volume_l': 900})
        self.assertEqual(routes['truck-beta']['load'], {'weight_kg': 40.0, 'volume_l': 100})
        # 预约区间原样挂在车次视图上，整批不得承诺进该时段。
        self.assertEqual(routes['truck-beta']['reservations'],
                         [{'opens': self.T + 300, 'closes': self.T + 1800}])
        self.assertEqual(routes['truck-beta']['deadline_margin_seconds'],
                         1796198400 - (self.T + 2220))
        stable(plan)  # 全部可 JSON 序列化且无 NaN

    def test_joint_weight_and_volume_overflow_leaves_household_empty(self):
        self.publish([row('cap-truck', label='家具收运容量车', kg=100, liters=1000)])
        plan = self.plan([
            household('c1', kg=60, liters=100, floor=3),
            household('c2', kg=60, liters=900, floor=3),
        ])
        # 重量合计 120 > 100；容积合计 1000 恰好等于 1000，但重量先超限。
        self.assertEqual(plan['summary']['committed'], 1)
        self.assertEqual(plan['summary']['unassigned'], 1)
        unassigned = plan['unassigned'][0]
        self.assertEqual(unassigned['reason'], 'VEHICLE_CAPACITY_EXCEEDED')
        blocker = unassigned['blockers'][0]
        self.assertEqual(blocker['route'], 'cap-truck')
        self.assertEqual(blocker['dimension'], 'weight_kg')
        self.assertEqual(blocker['total'], 120.0)
        self.assertEqual(blocker['limit'], 100.0)
        used = plan['routes'][0]
        self.assertEqual(used['load']['weight_kg'], 60.0)
        self.assertLessEqual(used['load']['volume_l'], used['capacity']['volume_l'])

    def test_joint_volume_overflow_is_also_enforced(self):
        payload = {
            'edition': 1, 'clock': self.T,
            'households': [
                {'index': 0, 'request': 'v1', 'at': self.T, 'weight_kg': 10.0,
                 'volume_l': 600, 'floor': 0, 'handling_minutes': 11},
                {'index': 1, 'request': 'v2', 'at': self.T, 'weight_kg': 10.0,
                 'volume_l': 600, 'floor': 0, 'handling_minutes': 11},
            ],
            'options': [
                {'household': 0, 'route': 'vtruck', 'rank': 1, 'truck': 'v', 'revision': 1,
                 'opens': self.T - 3600, 'closes': self.T + 21600, 'travel_min': 0,
                 'cap_kg': 1000, 'cap_l': 1000, 'weight_kg': 10.0, 'volume_l': 600,
                 'handling_minutes': 11, 'arrival': self.T, 'finish': self.T + 660,
                 'reservations': ()},
                {'household': 1, 'route': 'vtruck', 'rank': 1, 'truck': 'v', 'revision': 1,
                 'opens': self.T - 3600, 'closes': self.T + 21600, 'travel_min': 0,
                 'cap_kg': 1000, 'cap_l': 1000, 'weight_kg': 10.0, 'volume_l': 600,
                 'handling_minutes': 11, 'arrival': self.T, 'finish': self.T + 660,
                 'reservations': ()},
            ],
        }
        plan = plan_dispatch(payload)
        self.assertEqual(plan['summary']['committed'], 1)
        reason = plan['unassigned'][0]['reason']
        self.assertEqual(reason, 'VEHICLE_CAPACITY_EXCEEDED')
        self.assertEqual(plan['unassigned'][0]['blockers'][0]['dimension'], 'volume_l')

    def test_last_stop_missing_close_forces_leave_empty(self):
        # 单车窗只够一单：每户单独都能在收工前完工，两户顺接后末单超时。
        close = self.T + 1200
        self.publish([row('deadline-truck', label='大件专项末班车', tags=('大件专项',),
                          truck='deadline', crew=1, stairs=0, kg=1000, liters=10000,
                          travel=0, opens=self.T, closes=close,
                          body='大件专项收运，仅服务大件专项预约。')])
        queries = [
            household('d1', query='大件专项', floor=0, kerb=True, kg=100, liters=1000),
            household('d2', query='大件专项', floor=0, kerb=True, kg=100, liters=1000),
        ]
        plan = self.plan(queries)
        self.assertEqual(plan['summary']['committed'], 1)
        self.assertEqual(plan['summary']['unassigned'], 1)
        assigned = plan['assignments'][0]
        self.assertEqual(assigned['route'], 'deadline-truck')
        self.assertEqual(assigned['promised_window'], {'opens': self.T, 'closes': self.T + 840})
        unassigned = plan['unassigned'][0]
        self.assertEqual(unassigned['reason'], 'LOADING_EXCEEDS_PICKUP_WINDOW')
        self.assertTrue(any(note['reason'] == 'LOADING_EXCEEDS_PICKUP_WINDOW'
                            for note in unassigned['blockers']))
        route_view = plan['routes'][0]
        self.assertEqual(route_view['last_finish'], self.T + 840)
        self.assertEqual(route_view['deadline_margin_seconds'], 360)

    def test_reservation_pushing_past_close_makes_household_unranked(self):
        close = self.T + 1500
        self.publish([row('slot-truck', label='家具收运占槽车', crew=1, stairs=0,
                          kg=1000, liters=10000, travel=0, opens=self.T - 3600, closes=close)])
        # 既有预约覆盖早段，把唯一一户的作业顺移到收工之后。
        self.reservation('slot-truck', self.T + 100, self.T + 1200)
        plan = self.plan([household('slot-h', floor=0, kerb=True, kg=10, liters=1000)])
        self.assertEqual(plan['assignments'], [])
        self.assertEqual(plan['unassigned'][0]['reason'], 'NO_RANKED_TRUCK')
        dispositions = plan['unassigned'][0]['recall_dispositions']
        self.assertTrue(any(item['reason'] == 'LOADING_EXCEEDS_PICKUP_WINDOW' for item in dispositions))

    def test_blocked_truck_does_not_enter_batch_plan(self):
        self.publish([
            row('blocked-alpha', label='家具收运主力升降车', kg=90, stairs=4, crew=2),
            row('open-beta', label='家具收运备用路边车', group='south', truck='beta-truck',
                crew=1, stairs=0, kg=200, liters=2000),
        ])
        self.block('blocked-alpha')
        plan = self.plan([
            household('block-flex', kg=40, liters=100, floor=0, kerb=True),
            household('block-stairs', kg=60, liters=100, floor=3),
        ])
        # 封车车次不进入倒排与计划；有路边交付条件的户只剩 open-beta 可承诺。
        self.assertEqual(plan['summary']['candidate_routes'], 1)
        self.assertEqual({view['route'] for view in plan['routes']}, {'open-beta'})
        self.assertEqual([item['route'] for item in plan['assignments']], ['open-beta'])
        self.assertNotIn('blocked-alpha', json.dumps(plan, ensure_ascii=False))
        stairs_house = next(item for item in plan['unassigned'] if item['request'] == 'block-stairs')
        self.assertEqual(stairs_house['reason'], 'NO_RANKED_TRUCK')
        # alpha 被封车后不进入倒排；beta 因楼层/人手规则被裁决排除并留痕。
        self.assertTrue(any(item['route'] == 'open-beta' and
                            item['reason'] == 'STAIRS_REQUIRE_TWO_HANDLERS'
                            for item in stairs_house['recall_dispositions']))

    def test_publish_and_rollback_each_batch_uses_one_effective_table(self):
        self.publish([
            row('ed-a', label='家具收运甲车次'),
            row('ed-b', label='家具收运乙车次', group='south', truck='beta-truck',
                crew=1, stairs=0),
        ], batch='cat-v1')
        hq = [household('ed-req-1', floor=0, kerb=True, kg=10, liters=10)]
        first = self.desk.lookup_many({'queries': hq}, self.reader)
        plan1 = first['dispatch']
        self.assertEqual(first['edition'], 1)
        self.assertEqual(plan1['edition'], 1)
        self.assertEqual({d['edition'] for d in first['decisions']}, {1})
        self.assertEqual({view['route'] for view in plan1['routes']}, {'ed-a', 'ed-b'})

        # 车表切换：新增 ed-c 并发布版号 2。
        self.desk.stage({'batch': 'cat-v2', 'rows': [row('ed-c', label='家具收运丙车次',
                                                         group='east', truck='gamma-truck')]})
        self.desk.release({'batch': 'cat-v2', 'expected': 1, 'aliases': self.case['aliases'],
                           'at': self.T + 100})
        second = self.desk.lookup_many(
            {'queries': [household('ed-req-2', floor=0, kerb=True,
                                   kg=10, liters=10, at=self.T + 100)]}, self.reader)
        plan2 = second['dispatch']
        self.assertEqual(second['edition'], 2)
        self.assertEqual(plan2['edition'], 2)
        self.assertTrue(plan2['consistency']['all_candidates_share_edition'])
        self.assertEqual(plan2['consistency']['candidate_editions'], [2])
        self.assertIn('ed-c', {view['route'] for view in plan2['routes']})

        # 回滚到版号 1：新加入的 ed-c 随快照回退消失，整批只认同回滚后的生效车表。
        restored = self.desk.restore({'expected': 2, 'target': 1, 'at': self.T + 200})
        self.assertEqual(restored['edition'], 3)
        third = self.desk.lookup_many(
            {'queries': [household('ed-req-3', floor=0, kerb=True,
                                   kg=10, liters=10, at=self.T + 200)]}, self.reader)
        plan3 = third['dispatch']
        self.assertEqual(third['edition'], 3)
        self.assertEqual(plan3['edition'], 3)
        self.assertEqual(plan3['consistency']['candidate_editions'], [3])
        self.assertEqual({view['route'] for view in plan3['routes']}, {'ed-a', 'ed-b'})
        self.assertEqual(self.desk.inspect()['edition'], 3)

    def test_pure_solver_is_optimal_and_deterministic(self):
        households = [
            {'index': 0, 'request': 'single', 'at': 1000, 'weight_kg': 60.0,
             'volume_l': 100, 'floor': 3, 'handling_minutes': 13},
            {'index': 1, 'request': 'flex', 'at': 1000, 'weight_kg': 40.0,
             'volume_l': 100, 'floor': 0, 'handling_minutes': 7},
        ]
        options = [
            {'household': 0, 'route': 'A', 'rank': 1, 'truck': 'tA', 'revision': 1,
             'opens': 0, 'closes': 10 ** 9, 'travel_min': 10, 'cap_kg': 90, 'cap_l': 1000,
             'weight_kg': 60.0, 'volume_l': 100, 'handling_minutes': 13,
             'arrival': 1600, 'finish': 2380, 'reservations': ()},
            {'household': 1, 'route': 'A', 'rank': 1, 'truck': 'tA', 'revision': 1,
             'opens': 0, 'closes': 10 ** 9, 'travel_min': 10, 'cap_kg': 90, 'cap_l': 1000,
             'weight_kg': 40.0, 'volume_l': 100, 'handling_minutes': 7,
             'arrival': 1600, 'finish': 2020, 'reservations': ()},
            {'household': 1, 'route': 'B', 'rank': 2, 'truck': 'tB', 'revision': 1,
             'opens': 0, 'closes': 10 ** 9, 'travel_min': 10, 'cap_kg': 200, 'cap_l': 2000,
             'weight_kg': 40.0, 'volume_l': 100, 'handling_minutes': 7,
             'arrival': 2800, 'finish': 3220, 'reservations': ((1300, 2800),)},
        ]
        first = solve(households, options, edition=9)
        second = solve(households, options, edition=9)
        self.assertEqual(first.assignment.keys(), second.assignment.keys())
        self.assertEqual({hi: opt['route'] for hi, opt in first.assignment.items()},
                         {0: 'A', 1: 'B'})
        self.assertTrue(first.exact)
        rendered = plan_dispatch({'edition': 9, 'households': households, 'options': options})
        self.assertEqual(rendered['edition'], 9)
        json.dumps(rendered, allow_nan=False)
        self.assertEqual({item['request']: item['route'] for item in rendered['assignments']},
                         {'single': 'A', 'flex': 'B'})

    def test_http_dispatch_route_and_batch_carry_plan(self):
        self.publish([row('http-alpha', label='家具收运主力升降车', kg=90, stairs=4, crew=2),
                      row('http-beta', label='家具收运备用路边车', group='south',
                          truck='beta-truck', crew=1, stairs=0, kg=200, liters=2000)])
        queries = [household('http-h1'), household('http-h2', kg=40, liters=100, floor=0, kerb=True)]
        status, batch = http_dispatch(self.desk, 'POST', '/api/find-pickup/batch',
                                      {'queries': queries})
        self.assertEqual(status, 200)
        self.assertIn('dispatch', batch)
        self.assertEqual(batch['dispatch']['summary']['households'], 2)
        status, direct = http_dispatch(self.desk, 'POST', '/api/dispatch', {'queries': queries},
                                       authorization=None)
        self.assertEqual(status, 200)
        self.assertEqual(direct['dispatch']['edition'], 1)
        self.assertEqual(len(direct['decisions']), 2)

    def test_cli_dispatch_command_reads_json_file(self):
        self.publish([row('cli-alpha', label='家具收运主力升降车', kg=200, stairs=4, crew=2)])
        payload = {'queries': [household('cli-h1')]}
        input_path = self.path.parent / 'dispatch-batch.json'
        input_path.write_text(json.dumps(payload, ensure_ascii=False), encoding='utf-8')
        stdout = io.StringIO()
        with redirect_stdout(stdout):
            code = cli.main(['--db', str(self.path), 'dispatch', '--input', str(input_path)])
        self.assertEqual(code, 0)
        report = json.loads(stdout.getvalue())
        self.assertEqual(report['dispatch']['edition'], 1)
        self.assertEqual(report['dispatch']['assignments'][0]['route'], 'cli-alpha')

    def test_batch_over_limit_is_rejected(self):
        self.install_catalog()
        with self.assertRaisesRegex(Problem, 'LIST_REQUIRED_OR_TOO_LARGE'):
            self.desk.lookup_many({'queries': [household(f'x{i}') for i in range(25)]},
                                  self.reader)
