"""阵营与手枪局分项：分桶、胜率与小数样本处理（只进 AI 输入，不在页面展示）。"""

from cs2_coach.splits import derive_splits


def row(round_no, sid='a', side='CT', kills=1, deaths=1, assists=0, live=90, opening=0):
    return {'round': round_no, 'steamid': sid, 'side': side, 'live_k': kills, 'live_d': deaths, 'live_a': assists,
            'damage': live, 'live_damage': live, 'post_round_damage': 0, 'team_damage': 0, 'teamkills': 0,
            'suicides': 0, 'flash_assists': 0, 'opening_kills': opening, 'opening_deaths': 0}


def registry(last_round, switch_at=13):
    """逐回合统计：换边前 CT、换边后 T，胜方按参数给。"""
    rows, rounds = [], []
    for number in range(1, last_round + 1):
        side = 'CT' if number < switch_at else 'T'
        rows.append(row(number, side=side))
        rounds.append({'round': number, 'winner': 'CT' if number <= 12 else 'T'})
    return rows, rounds


def test_pistol_rounds_are_the_first_round_of_each_half():
    rows, rounds = registry(20)
    result = derive_splits(rows, rounds, {'a'})['a']
    assert result['pistol_rounds'] == [1, 13]
    assert result['buckets']['pistol']['rounds'] == 2
    assert result['buckets']['regular']['rounds'] == 18
    assert 'overtime' not in result['buckets']


def test_match_that_ends_before_the_side_switch_has_one_pistol_round():
    rows, rounds = registry(12)
    result = derive_splits(rows, rounds, {'a'})['a']
    assert result['pistol_rounds'] == [1]
    assert result['buckets']['t']['status'] == 'no_rounds'
    assert result['buckets']['t']['rounds'] == 0
    assert result['buckets']['t']['adr'] is None


def test_overtime_is_separated_from_regulation():
    rows, rounds = registry(30)
    result = derive_splits(rows, rounds, {'a'})['a']
    assert result['regulation_last_round'] == 24
    assert result['pistol_rounds'] == [1, 13]
    assert result['buckets']['overtime']['rounds'] == 6
    assert result['buckets']['regular']['rounds'] == 22
    assert result['buckets']['pistol']['rounds'] == 2


def test_bucket_metrics_use_rounds_of_that_bucket_only():
    rows, rounds = registry(20)
    for entry in rows:
        entry.update(k=3, d=2, live_k=2, live_d=1, live_damage=100, damage=120, opening_kills=1)
    buckets = derive_splits(rows, rounds, {'a'})['a']['buckets']
    assert buckets['ct']['rounds'] == 12 and buckets['t']['rounds'] == 8
    assert buckets['ct']['adr'] == 100 and buckets['ct']['kd'] == 2.0
    assert buckets['ct']['opening_per_round'] == 1
    assert buckets['ct']['win_rate'] == 1          # 前 12 回合胜方都是 CT
    assert buckets['t']['win_rate'] == 1           # 换边后胜方都是 T，我们换成 T 方
    assert buckets['all']['rounds'] == 20


def test_players_without_rounds_get_nulls_not_zeros():
    rows, rounds = registry(20)
    buckets = derive_splits(rows, rounds, {'a', 'b'})['b']['buckets']
    assert buckets['all'] == {'status': 'no_rounds', 'rounds': 0, 'wins': None, 'kills': None, 'deaths': None,
                              'assists': None, 'live_damage': None, 'opening_kills': None, 'win_rate': None,
                              'kd': None, 'adr': None, 'kpr': None, 'dpr': None, 'opening_per_round': None}
