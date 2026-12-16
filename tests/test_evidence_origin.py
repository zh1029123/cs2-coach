import pytest

from cs2_coach.coach import BASIC_LABELS, FEATURE_LABELS, evidence_input
from cs2_coach.engagement_roles import POLICY, SIDECAR
from cs2_coach.storage import atomic_json


@pytest.mark.parametrize('origin', ['legacy', 'selected', 'older run', 'other demo'])
def test_single_match_evidence_checks_run_while_retaining_archived_rating(tmp_path, origin):
    match_id, sid = 'a' * 64, '76561198000000001'
    parsed = tmp_path / match_id / 'selected'
    path = parsed / 'ai_input.json'
    empty = {'value': None, 'numerator': 0, 'denominator': 0}
    base = {**dict.fromkeys(BASIC_LABELS, 0), 'steamid': sid, 'name': 'Fixture', 'rounds_played': 1,
            'local_rating': {'value': 1.22, 'version': 'local_linear_v1', 'definition': '以前的计算方式'}}
    feature = {**dict.fromkeys(FEATURE_LABELS, empty), 'steamid': sid, 'evidence': {}, 'utility': {},
               'rifle_first_shot_movement': {'moving_start_low_speed_rate': empty}}
    source = {'source_demo_sha256': 'b' * 64 if origin == 'other demo' else match_id,
              'base_players': [base], 'features': {'players': [feature], 'policy': {}, 'coverage': {}},
              'player_rounds': [], 'match': {'round_count': 1}}
    if origin != 'legacy':
        source['parsed_run'] = 'older' if origin == 'older run' else parsed.name
    atomic_json(path, source)
    atomic_json(parsed / SIDECAR, {'source_demo_sha256': match_id, 'parsed_run': 'older', 'policy': POLICY,
                                   'players': {sid: {'front_attempts': {'numerator': 1, 'denominator': 2, 'value': .5}}}})
    before = path.read_bytes()

    if origin == 'older run':
        with pytest.raises(ValueError, match='解析运行'):
            evidence_input(parsed, sid)
    elif origin == 'other demo':
        with pytest.raises(ValueError, match='Demo'):
            evidence_input(parsed, sid)
    else:
        payload = evidence_input(parsed, sid)
        rating = payload['evidence']['local_rating']
        assert (rating['value'], rating['version'], rating['definition']) == (1.22, 'local_linear_v1', '以前的计算方式')
        assert payload['features']['playstyle']['coverage'][SIDECAR] == 'source_mismatch'
        assert 'playstyle_front_attempts' not in payload['allowed_evidence_ids']
    assert path.read_bytes() == before
