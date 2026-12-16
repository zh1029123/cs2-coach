"""队友配合证据：补枪、闪光跟进、双人残局、同目标集火与注入 AI 输入。"""

import json

from cs2_coach.coordination import POLICY, SIDECAR, attach_coordination, derive_coordination

OURS = ('a', 'b', 'c', 'd', 'e')          # 目标队伍 5 人
OUR_TEAM, ENEMY_TEAM = 3, 2               # 我们开局是 CT，回合胜方也是 CT


def event(kind, tick, **fields):
    row = {'analysis_round': 1, 'tick': tick, 'event_index': 0, 'pre_live': False, 'post_round': False}
    row.update(fields)
    return row


def death(tick, attacker, victim, attacker_team, victim_team):
    return event('player_death', tick, attacker_steamid=attacker, user_steamid=victim,
                 attacker_team_num=attacker_team, user_team_num=victim_team, weapon='ak47')


def hurt(tick, attacker, victim, damage):
    return event('player_hurt', tick, attacker_steamid=attacker, user_steamid=victim,
                 attacker_team_num=OUR_TEAM if attacker in OURS else ENEMY_TEAM,
                 user_team_num=OUR_TEAM if victim in OURS else ENEMY_TEAM,
                 enemy_damage=damage, health=50, weapon='ak47')


def fixture():
    rounds = [{'round': 1, 'freeze_end_tick': 0, 'end_tick': 640, 'winner': 'CT'}]
    positions = [{'steamid': sid, 'tick': tick, 'X': 0.0, 'Y': 0.0, 'Z': 0.0,
                  'game_time': tick / 64, 'is_alive': True, 'is_connected': 0, 'team_num': OUR_TEAM}
                 for tick in range(0, 641, 64) for sid in OURS]
    kills = [
        death(100, 'x', 'c', ENEMY_TEAM, OUR_TEAM),          # 剩下 a b d e
        death(110, 'y', 'd', ENEMY_TEAM, OUR_TEAM),          # 剩下 a b e
        death(120, 'x', 'e', ENEMY_TEAM, OUR_TEAM),          # 目标队只剩 a、b
        death(200, 'x', 'a', ENEMY_TEAM, OUR_TEAM),          # b 在附近，有机会补枪
        death(230, 'b', 'y', OUR_TEAM, ENEMY_TEAM),          # a 的闪光之后跟进击杀
        death(264, 'b', 'x', OUR_TEAM, ENEMY_TEAM),          # 1 秒后补掉凶手
    ]
    hurts = [
        hurt(130, 'a', 'y', 20),                             # a 先打到 y
        hurt(140, 'b', 'y', 20),                             # b 随后打同一个敌人
        hurt(150, 'x', 'b', 25),                             # b 被 x 打
        hurt(170, 'a', 'x', 30),                             # a 仍存活并在附近反打 x
        hurt(210, 'b', 'y', 30),                             # 闪光生效后 b 继续打 y
    ]
    blinds = [event('player_blind', 180, attacker_steamid='a', user_steamid='y', blind_duration=2.5,
                    attacker_team_num=OUR_TEAM, user_team_num=ENEMY_TEAM)]
    features = [{'steamid': sid, 'kast_by_round': [{'round': 1}],
                 'economy_by_round': [{'round': 1, 'equipment_value': 4000}]} for sid in OURS]
    return positions, rounds, hurts, kills, blinds, features


def derive():
    positions, rounds, hurts, kills, blinds, features = fixture()
    return derive_coordination(positions, rounds, hurts, kills, blinds, [], features, set(OURS))


def test_trade_opportunities_and_successes_are_mutual_views_of_one_event():
    data = derive()
    assert data['players']['b']['pairs']['a']['trade']['mate_died_i_traded'] == {'opportunities': 1, 'successes': 1,
                                                                                 'median_delay_seconds': 1.0}
    assert data['players']['a']['pairs']['b']['trade']['i_died_mate_traded'] == {'opportunities': 1, 'successes': 1}


def test_two_v_n_is_counted_once_when_exactly_two_teammates_remain():
    data = derive()
    assert data['players']['a']['pairs']['b']['two_v_n'] == {'entries': 1, 'wins': 1, 'sampled_rounds': 1}
    assert data['players']['c']['pairs']['d']['two_v_n']['entries'] == 0


def test_focus_fire_is_symmetric_and_crossfire_angle_is_unavailable():
    data = derive()
    space = data['players']['a']['pairs']['b']['space']
    assert space['focus_fire_events'] == 1
    assert data['players']['b']['pairs']['a']['space']['focus_fire_events'] == 1
    assert space['crossfire_angle_events'] is None
    assert space['crossfire_angle_reason'] == POLICY['crossfire_angle_reason']
    assert space['median_distance_units'] == 0


def test_flash_follow_up_retaliation_and_economy_sync():
    data = derive()
    pair = data['players']['b']['pairs']['a']
    assert pair['flash']['follow_up_kills_after_mate_flash'] == 1
    assert pair['utility']['mate_utility_then_my_kill'] == 1
    assert pair['space']['mate_retaliations'] == 1
    assert pair['economy'] == {'median_equip_diff': 0.0, 'sampled_rounds': 1,
                               'same_tier_rounds': 1, 'same_tier_share': 1.0}


def test_blinds_from_the_enemy_side_are_not_credited():
    positions, rounds, hurts, kills, blinds, features = fixture()
    blinds[0].update(attacker_steamid='x', user_steamid='b')
    data = derive_coordination(positions, rounds, hurts, kills, blinds, [], features, set(OURS))
    assert data['players']['b']['pairs']['a']['flash']['follow_up_kills_after_mate_flash'] == 0
    assert data['players']['a']['pairs']['b']['utility']['my_utility_then_mate_kill'] == 0


def test_policy_travels_with_the_sidecar():
    data = derive()
    assert data['policy']['version'] == 'coordination_v3'
    assert data['policy']['definitions']['trade_mate_died_i_traded']
    assert data['policy']['definitions']['trade_i_died_mate_traded']
    assert data['players']['a']['coverage']['rounds'] == 1


def write_sidecar(tmp_path, payload, run_name=None):
    run = tmp_path / (run_name or 'run')
    run.mkdir()
    (run / SIDECAR).write_text(json.dumps(payload, ensure_ascii=False), encoding='utf-8')
    return run


def test_attach_coordination_adds_one_evidence_entry_per_teammate(tmp_path):
    payload = derive()
    payload.update(source_demo_sha256='demo', parsed_run='run')
    run = write_sidecar(tmp_path, payload)
    source = {'source_demo_sha256': 'demo',
              'base_players': [{'steamid': sid, 'name': f'player-{sid}'} for sid in OURS]}
    evidence = {}
    context = attach_coordination(run, source, {'steamid': 'a'}, evidence)
    assert context['coverage'][SIDECAR] == 'available'
    assert sorted(k for k in evidence if k.startswith('coord_mate_')) == ['coord_mate_1', 'coord_mate_2', 'coord_mate_3', 'coord_mate_4']
    first = evidence['coord_mate_1']
    assert first['mate_name'] == 'player-b' and first['data']['trade']['i_died_mate_traded']['successes'] == 1
    assert 'coordination' not in evidence                      # 有队友数据时不写 no_data 占位


def test_attach_coordination_reports_missing_and_mismatched_sidecars(tmp_path):
    evidence = {}
    context = attach_coordination(tmp_path, {'source_demo_sha256': 'demo'}, {'steamid': 'a'}, evidence)
    assert context['coverage'][SIDECAR] == 'missing'
    assert evidence['coordination']['status'] == 'no_data'
    payload = derive()
    payload.update(source_demo_sha256='other-demo', parsed_run='run')
    run = write_sidecar(tmp_path, payload)
    evidence = {}
    context = attach_coordination(run, {'source_demo_sha256': 'demo'}, {'steamid': 'a'}, evidence)
    assert context['coverage'][SIDECAR] == 'source_mismatch'
    assert evidence['coordination']['reason'].startswith('配合侧车与本次解析结果不一致')
