from pathlib import Path

from .primitives import decode


ROOT = Path(__file__).resolve().parents[2]
CONFIG = decode((ROOT / 'configs' / 'catalog.json').read_bytes())
MARKET = CONFIG['market']
TITLE = CONFIG['title']
COMMAND = 'find-pickup'
FIELD_RULES = CONFIG['fields']
SAMPLE = ROOT / 'sample_data' / 'truck-feed.json'
ROUTE = '/api/' + COMMAND

def sample_document():
    return decode(SAMPLE.read_bytes())


def replay(desk):
    from .desk import principal

    plan = sample_document()
    role = principal('reader','replay')
    staged = desk.stage(plan['feed'])
    first = desk.release({'batch':staged['batch'],'expected':0,'aliases':plan['aliases'],'at':plan['at']})
    initial_events = [desk.update(event) for event in plan['before']]
    live = desk.lookup(plan['normal'],role)
    # M8 整批联合派车演示：在封车事件生效前，用同一份版号 1 的车表排一批户。
    # 第一户只有 desk-a 可接；第二户（路边交付条件）首选也是 desk-a，
    # 但其备选 desk-b 的早段已有预约，排位靠后、完工更晚——换车可让两户都承诺。
    dispatch_at = plan['at']
    desk.update({'event':'demo-booking-desk-b','target':'desk-b','revision':1,
                 'kind':'reservation','at':dispatch_at-120,
                 'data':{'request':'demo-existing-booking','opens':dispatch_at+300,
                         'closes':dispatch_at+1800}})
    dispatch = desk.dispatch_batch({'queries': [
        {'request':'demo-dispatch-only-a','query':'约 拉旧家具','at':dispatch_at,'limit':10,
         'facts':dict(plan['normal']['facts'])},
        {'request':'demo-dispatch-flex','query':'约 拉旧家具','at':dispatch_at,'limit':10,
         'facts':{'floor':0,'has_lift':False,'weight_kg':40.0,'volume_l':300,
                  'distance_km':3.0,'kerb_ok':True}},
    ]},role)
    for event in plan['after']:
        desk.update(event)
    degraded = desk.lookup({**plan['normal'],'request':'replay-degraded','at':plan['at']+90},role)
    revision = desk.stage(plan['delta'])
    next_edition = desk.release({'batch':revision['batch'],'expected':first['edition'],
                                 'aliases':plan['aliases_next'],'at':plan['at']+150})
    current = desk.lookup({**plan['normal'],'request':'replay-published','at':plan['at']+150},role)
    recovery = desk.restore({'expected':next_edition['edition'],'target':first['edition'],'at':plan['at']+220})
    restored = desk.lookup({**plan['normal'],'request':'replay-restored','at':plan['at']+220},role)
    return {'health':desk.health(),'initial_import':staged,'initial_release':first,'normal_signals':initial_events,
            'normal':live,'dispatch':dispatch,'degraded':degraded,'delta_import':revision,'next_release':next_edition,
            'updated':current,'rollback':recovery,'restored':restored}

