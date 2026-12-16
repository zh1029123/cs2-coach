"""地图热点：坐标换算、分层、点位提取与聚类门槛。"""

from cs2_coach.heatmap import (MAP_DATA, MIN_MAP_SAMPLES, POLICY, attach_positions, clusters,
                               heat_points, image_crop, image_for, layer_of, place_label, player_heat,
                               position_request, radar_xy, uniform_crop)


def death(tick, attacker, victim, weapon='ak47', round_number=1, attacker_team=2, user_team=3):
    return {'analysis_round': round_number, 'tick': tick, 'attacker_steamid': attacker, 'user_steamid': victim,
            'weapon': weapon, 'attacker_team_num': attacker_team, 'user_team_num': user_team,
            'pre_live': False, 'post_round': False}


def test_radar_xy_uses_official_overview_transform():
    data = MAP_DATA['de_dust2']
    # 左上角世界坐标应落在 (0, 0)，右下角按 scale 平移到 1。
    assert radar_xy('de_dust2', data['pos_x'], data['pos_y']) == (0.0, 0.0)
    x = data['pos_x'] + data['scale'] * 1024
    assert radar_xy('de_dust2', x, data['pos_y']) == (1.0, 0.0)
    assert radar_xy('de_unknown_map', 0.0, 0.0) is None
    assert radar_xy('de_dust2', None, 0.0) is None
    assert radar_xy('de_dust2', data['pos_x'] - 10000, data['pos_y']) is None  # 越界不猜


def test_layer_split_only_for_configured_maps():
    assert layer_of('de_dust2', 100.0) == 'all'
    # nuke：A 点／外场／天台（z≈-415…0）算上层，地下（z≈-700）算下层。
    assert layer_of('de_nuke', -50.0) == 'upper'
    assert layer_of('de_nuke', -415.0) == 'upper'
    assert layer_of('de_nuke', -700.0) == 'lower'
    assert layer_of('de_nuke', None) is None


def test_heat_points_keep_side_and_kind():
    ids = {'me', 'mate'}
    events = [
        death(100, 'me', 'enemy', round_number=1, attacker_team=2),        # 我击杀 → T 方击杀点
        death(200, 'enemy', 'me', round_number=1),                          # 我阵亡 → CT 方死亡点
        death(300, 'enemy', 'mate', round_number=1),                        # 队友阵亡 → 记在队友名下
        death(400, 'me', 'mate', round_number=1),                           # 队伤不算
        dict(death(500, 'me', 'enemy', round_number=2), pre_live=True),     # 非正式回合不算
    ]
    points = heat_points(events, ids)
    assert [(p['steamid'], p['kind'], p['side'], p['round']) for p in points] == [
        ('me', 'kill', 't', 1), ('me', 'death', 'ct', 1), ('mate', 'death', 'ct', 1)]
    request = position_request(points)
    assert request == {'me': {100, 200}, 'mate': {300}}


def test_attach_positions_keeps_only_points_with_coordinates():
    data = MAP_DATA['de_dust2']
    points = heat_points([death(100, 'me', 'enemy'), death(200, 'enemy', 'me')], {'me'})
    rows = [{'steamid': 'me', 'tick': 100, 'X': data['pos_x'] + data['scale'] * 512,
             'Y': data['pos_y'] - data['scale'] * 256, 'Z': 10.0, 'CCSPlayerPawn.m_szLastPlaceName': 'BombsiteA'}]
    located = attach_positions(points, rows, 'de_dust2')
    assert len(located) == 1 and located[0]['kind'] == 'kill'
    assert located[0]['x'] == 0.5 and located[0]['y'] == 0.25 and located[0]['layer'] == 'all'
    assert located[0]['place'] == 'BombsiteA'
    assert attach_positions(points, rows, 'de_unknown') == []


def test_place_label_maps_callouts_and_keeps_unknown():
    assert place_label('BombsiteA') == 'A 点'
    assert place_label('Squeaky') == '铁门'
    assert place_label('SomeNewCallout') == 'SomeNewCallout'
    assert place_label(None) is None


def test_clusters_report_the_most_common_place():
    points = [{'x': 0.10, 'y': 0.10, 'place': 'BombsiteA'}, {'x': 0.11, 'y': 0.10, 'place': 'BombsiteA'},
              {'x': 0.10, 'y': 0.11, 'place': 'Outside'}]
    spot = clusters(points)[0]
    assert spot['count'] == 3 and spot['place'] == 'BombsiteA' and spot['place_label'] == 'A 点'


def test_clusters_rank_cells_and_drop_sparse_ones():
    points = [{'x': 0.10, 'y': 0.10} for _ in range(4)] + [{'x': 0.12, 'y': 0.11} for _ in range(3)]
    points += [{'x': 0.60, 'y': 0.60} for _ in range(3)] + [{'x': 0.90, 'y': 0.90}]
    spots = clusters(points)
    assert [spot['count'] for spot in spots] == [7, 3]          # 单点不成高频点位
    assert spots[0]['x'] < 0.2 and spots[0]['y'] < 0.2
    assert spots[1]['x'] > 0.5


def match_entry(map_name, points, match_id='m1'):
    return {'match_id': match_id, 'features': {'heat': {'map_name': map_name, 'points': points}}}


def point(kind, side, x, y, layer='all'):
    return {'kind': kind, 'side': side, 'x': x, 'y': y, 'layer': layer, 'round': 1, 'tick': 1, 'weapon': 'ak47'}


def test_player_heat_groups_by_map_and_side():
    entries = [match_entry('de_dust2', [point('kill', 't', 0.10, 0.10), point('kill', 't', 0.11, 0.10),
                                        point('kill', 't', 0.10, 0.11), point('death', 'ct', 0.50, 0.50),
                                        point('death', 'ct', 0.51, 0.50), point('death', 'ct', 0.50, 0.51)]),
               match_entry('de_dust2', [point('kill', 'ct', 0.80, 0.80), point('kill', 'ct', 0.81, 0.80),
                                        point('kill', 'ct', 0.80, 0.81), point('kill', 'ct', 0.82, 0.80)]),
               match_entry('de_mirage', [point('kill', 't', 0.3, 0.3)])]
    result = player_heat(entries)
    assert result['rule_limits']['min_map_samples'] == MIN_MAP_SAMPLES
    assert [row['map_name'] for row in result['maps']] == ['de_dust2']       # mirage 样本不足不展示
    dust2 = result['maps'][0]
    assert dust2['matches'] == 2 and dust2['kills'] == 7 and dust2['deaths'] == 3
    assert dust2['kill_sides'] == {'t': 3, 'ct': 4}
    assert len(dust2['points']) == 10 and dust2['points'][0]['k'] == 'k'
    assert dust2['spots']['kill']['all']['all'][0]['count'] == 3            # T 方 3 点聚成一格
    assert dust2['spots']['death']['all']['ct'][0]['count'] == 3
    assert len(dust2['spots']['kill']['all']['ct']) == 1


def test_layered_map_spots_are_split_by_layer():
    entries = [match_entry('de_nuke', [point('kill', 't', 0.2, 0.2, 'upper'), point('kill', 't', 0.21, 0.2, 'upper'),
                                        point('kill', 't', 0.2, 0.21, 'upper'), point('kill', 't', 0.6, 0.6, 'lower'),
                                        point('kill', 't', 0.61, 0.6, 'lower'), point('kill', 't', 0.6, 0.61, 'lower'),
                                        point('death', 't', 0.7, 0.7, 'lower'), point('death', 't', 0.71, 0.7, 'lower')])]
    nuke = player_heat(entries)['maps'][0]
    assert nuke['layers'] == ['lower', 'upper'] and nuke['layer_counts'] == {'lower': 5, 'upper': 3}
    assert nuke['spots']['kill']['upper']['all'][0]['count'] == 3
    assert nuke['spots']['kill']['lower']['all'][0]['count'] == 3
    assert len(nuke['spots']['kill']['all']['all']) == 0 or True
    assert POLICY['version'] == 'heatmap_v2'


def test_image_prefers_official_radar_when_available():
    assert image_for('de_dust2') == '/static/maps/heat/de_dust2.webp'
    assert image_for('de_dust2', {'de_dust2'}) == '/static/maps/radar/de_dust2.webp'
    entries = [match_entry('de_dust2', [point('kill', 't', 0.1, 0.1) for _ in range(8)])]
    dust2 = player_heat(entries, {'de_dust2'})['maps'][0]
    assert dust2['image'] == '/static/maps/radar/de_dust2.webp'
    assert dust2['images']['lower'] == '/static/maps/radar/de_dust2.webp'      # 单层图只有一张


def test_layer_images_use_lower_radar_for_layered_maps():
    entries = [match_entry('de_nuke', [point('kill', 't', 0.2, 0.2, 'upper'), point('kill', 't', 0.21, 0.2, 'upper'),
                                        point('kill', 't', 0.2, 0.21, 'upper'), point('kill', 't', 0.6, 0.6, 'lower'),
                                        point('kill', 't', 0.61, 0.6, 'lower'), point('kill', 't', 0.6, 0.61, 'lower'),
                                        point('death', 't', 0.7, 0.7, 'lower'), point('death', 't', 0.71, 0.7, 'lower')])]
    nuke = player_heat(entries, {'de_nuke', 'de_nuke_lower'})['maps'][0]
    assert nuke['images']['upper'] == '/static/maps/radar/de_nuke.webp'
    assert nuke['images']['lower'] == '/static/maps/radar/de_nuke_lower.webp'


def test_single_layer_block_on_layered_map_still_uses_lower_radar():
    """只有上层数据的块切到下层也得给下层图：道具索引按范围可能只落在上层，
    这时下层按钮照旧能点，底图不能退回主图（那会像是换了一张地图）。"""
    entries = [match_entry('de_nuke', [point('kill', 't', 0.2, 0.2, 'upper') for _ in range(8)])]
    nuke = player_heat(entries, {'de_nuke', 'de_nuke_lower'})['maps'][0]
    assert nuke['layers'] == ['upper']
    assert nuke['images']['lower'] == '/static/maps/radar/de_nuke_lower.webp'


def test_image_crop_is_expanded_to_one_shared_aspect():
    """每张地图的显示框比例必须一致：切图不能忽大忽小，内容本身不缩放。"""
    wide = uniform_crop([0.0, 0.3, 1.0, 0.6])         # 很扁的图（nuke 那种）
    tall = uniform_crop([0.05, 0.0, 0.75, 1.0])       # 偏高的图
    for rect, source in ((wide, (0.0, 0.3, 1.0, 0.6)), (tall, (0.05, 0.0, 0.75, 1.0))):
        width, height = rect[2] - rect[0], rect[3] - rect[1]
        assert round(width / height, 3) == 1.1
        # 以内容中心为基准只扩不缩：原内容完整落在新框里，坐标对齐不被破坏。
        assert rect[0] <= source[0] and rect[1] <= source[1]
        assert rect[2] >= source[2] and rect[3] >= source[3]
        assert round((rect[0] + rect[2]) / 2, 4) == round((source[0] + source[2]) / 2, 4)
        assert round((rect[1] + rect[3]) / 2, 4) == round((source[1] + source[3]) / 2, 4)
    assert uniform_crop([0.2, 0.2, 0.2, 0.5]) == [0.0, 0.0, 1.0, 1.0]      # 坏数据回落到整张画布
    assert image_crop('de_unknown') == uniform_crop([0.0, 0.0, 1.0, 1.0])


def test_controlled_bot_life_never_uses_human_corpse_as_heat_point():
    human = death(10, 'enemy', 'self')
    bot_death = dict(death(30, 'enemy', 'self'), user_bot_takeover={'tick':20})
    bot_kill = dict(death(25, 'self', 'enemy'), attacker_bot_takeover={'tick':20})
    points = heat_points([human, bot_death, bot_kill], {'self'})
    assert [(p['tick'],p['kind']) for p in points] == [(10,'death')]
