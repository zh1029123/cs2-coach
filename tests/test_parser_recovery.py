"""Evidence-based BOT recovery, never score guessing or Demo-specific exceptions."""
from copy import deepcopy

import pytest

from cs2_coach.analysis import (annotate, calculate, credited_assist, index_snapshots,
    reconcile_bot_takeovers, reconcile_bot_scoreboard, reconcile_takeover_presence)
from cs2_coach.inputs import ValidationError
from tests.test_analysis import IDS, takeover_sample, death


def test_prior_human_damage_can_be_assisted_when_same_controller_bot_gets_final_blow():
    events, rounds, snapshots, roster, states = takeover_sample()
    roster['players'].append({'steamid':IDS[5],'name':'合成玩家'})
    kill = death(45,5,0,assister_steamid=IDS[5],assister_team_num=2,analysis_round=1,post_round=False)
    events['player_death'].append(kill)
    reconcile_bot_takeovers(events,states,roster)
    assert credited_assist(kill,IDS[5]) is False
    counters=[{'tick':t,'steamid':IDS[5],'kills_total':0,'assists_total':a,'deaths_total':1}
              for t,a in [(44,0),(45,1),(49,1),(50,1)]]
    reconcile_bot_scoreboard(events,counters,roster)
    assert kill['bot_score_credit']['attacker'] is False
    assert kill['bot_score_credit']['assister'] is True
    assert credited_assist(kill,IDS[5]) is True
    players,_,_=calculate(rounds,events,snapshots,roster)
    assert next(p for p in players if p['steamid']==IDS[5])['a']==1


def test_same_controller_assist_needs_verified_life_and_exact_counter():
    events,_,_,roster,states=takeover_sample()
    roster['players'].append({'steamid':IDS[5]})
    kill=death(45,5,0,assister_steamid=IDS[5],assister_team_num=2,analysis_round=1,post_round=False)
    assert credited_assist(kill,IDS[5]) is False
    events['player_death'].append(kill);reconcile_bot_takeovers(events,states,roster)
    assert credited_assist(kill,IDS[5]) is False
    counters=[{'tick':t,'steamid':IDS[5],'kills_total':0,'assists_total':0,'deaths_total':1} for t in (44,45,49,50)]
    reconcile_bot_scoreboard(events,counters,roster)
    assert credited_assist(kill,IDS[5]) is False


def inactive_sample():
    events,rounds,snapshots,roster,states=takeover_sample()
    events['player_death'].pop(0);events['player_hurt'].pop(0)
    for state in states:
        state.update(team_num=0,health=100)
        state['CCSPlayerController.m_iTeamNum']=2
    events['bot_takeover'][0]['user_team_num']=0
    for rows in events.values():
        for e in rows:
            if e.get('user_steamid')==IDS[5]: e['user_team_num']=0
    snapshots[10].pop(IDS[5])
    return events,rounds,snapshots,roster,states


def test_inactive_original_pawn_uses_controller_life_and_team_without_prior_death():
    events,rounds,snapshots,roster,states=inactive_sample()
    reconcile_bot_takeovers(events,states,roster)
    event=events['bot_takeover'][0]
    assert event['health_check']['prior_life']=='inactive_original_pawn'
    assert event['user_reported_team_num']==0 and event['user_team_num']==2
    assert events['player_hurt'][0]['user_reported_team_num']==0
    players,_,_=calculate(rounds,events,snapshots,roster)
    assert players[0]['damage']==70


@pytest.mark.parametrize('fault',['missing_controller_team','conflicting_controller_team','living_before','ambiguous_damage'])
def test_inactive_original_still_blocks_without_complete_transition_proof(fault):
    events,_,_,roster,states=inactive_sample()
    if fault=='missing_controller_team':states[0].pop('CCSPlayerController.m_iTeamNum')
    if fault=='conflicting_controller_team':states[0]['CCSPlayerController.m_iTeamNum']=3
    if fault=='living_before':states[0]['CCSPlayerController.m_iPawnHealth']=100
    if fault=='ambiguous_damage':events['player_hurt'][0]['tick']=30
    with pytest.raises(ValidationError,match='BOT'):
        reconcile_bot_takeovers(events,states,roster)


def test_presence_requires_round_start_controller_proof_and_preserves_raw_values():
    events,rounds,snapshots,roster,states=inactive_sample()
    reconcile_bot_takeovers(events,states,roster)
    raw=[{'tick':10,'steamid':IDS[5],'name':'合成玩家','health':None,'team_num':None,
          'CCSPlayerController.m_iTeamNum':2,'CCSPlayerController.m_iPawnHealth':0,'is_controlling_bot':False}]
    before=deepcopy(raw)
    reconcile_takeover_presence(rounds,events,raw,snapshots)
    row=snapshots[10][IDS[5]]
    assert row['health']==0 and row['team_num']==2
    assert row['controller_presence']['reported_health']==before[0]['health']
    assert row['controller_presence']['reported_team_num']==before[0]['team_num']
    raw[0]['CCSPlayerController.m_iPawnHealth']=100;snapshots[10].pop(IDS[5])
    with pytest.raises(ValidationError,match='回合开始'):
        reconcile_takeover_presence(rounds,events,raw,snapshots)


def native_sample():
    from tests.test_analysis import sample,hurt
    events,rounds,snapshots,roster=sample()
    entity,serial=297,801;handle=serial*16384+entity
    raw=dict(user_steamid='0',user_team_num=2,user_entity_id=entity,user_entity_serial=serial,
             userid=13,userid_pawn=entity+(1000<<14))
    events['player_hurt']=[hurt(20,0,5,153,0,**raw)]
    events['player_death']=[death(20,0,5,**raw)]
    events=annotate(events,rounds,{})
    states=[{'steamid':'0','entity_id':entity,'entity_serial':serial,'tick':t,
             'health':hp,'team_num':2,'CCSPlayerController.m_hPlayerPawn':handle} for t,hp in ((19,100),(20,0))]
    return events,rounds,snapshots,roster,states


def test_anonymous_bot_damage_uses_real_entity_health_and_never_invents_account():
    from cs2_coach.analysis import reconcile_native_bot_entities
    events,rounds,snapshots,roster,states=native_sample()
    reconcile_native_bot_entities(events,states)
    players,_,_=calculate(rounds,events,snapshots,roster)
    assert players[0]['damage']==100 and players[0]['k']==1
    hurt=events['player_hurt'][0]
    assert hurt['overkill_damage']==53 and hurt['user_steamid']=='0'
    assert hurt['user_bot_entity']['health_before']==100
    assert all(p['steamid']!='0' for p in players)


@pytest.mark.parametrize('fault',['no_before','serial_change','pawn_change','no_hp','wrong_team','raw_pawn_mismatch','duplicate_entity'])
def test_anonymous_bot_requires_unique_same_life_snapshots(fault):
    from cs2_coach.analysis import reconcile_native_bot_entities
    events,_,_,_,states=native_sample()
    if fault=='no_before':states.pop(0)
    if fault=='serial_change':states[0]['entity_serial']+=1
    if fault=='pawn_change':states[0]['CCSPlayerController.m_hPlayerPawn']+=16384
    if fault=='no_hp':states[0]['health']=None
    if fault=='wrong_team':states[0]['team_num']=3
    if fault=='raw_pawn_mismatch':events['player_hurt'][0]['userid_pawn']+=1
    if fault=='duplicate_entity':states.append(dict(states[0]))
    with pytest.raises(ValidationError,match='匿名 BOT'):
        reconcile_native_bot_entities(events,states)


def test_two_anonymous_bots_never_share_health_chain():
    from cs2_coach.analysis import reconcile_native_bot_entities
    events,rounds,snapshots,roster,states=native_sample()
    event=deepcopy(events['player_hurt'][0]);event.update(tick=30,event_index=30,user_entity_id=298,
        user_entity_serial=802,userid=14,userid_pawn=298+(1001<<14),dmg_health=60,health=0)
    events['player_hurt'].append(event)
    states.extend({'steamid':'0','entity_id':298,'entity_serial':802,'tick':t,'health':hp,'team_num':2,
                   'CCSPlayerController.m_hPlayerPawn':802*16384+298} for t,hp in ((29,40),(30,0)))
    reconcile_native_bot_entities(events,states)
    players,_,_=calculate(rounds,events,snapshots,roster)
    assert players[0]['damage']==140


def test_failure_classification_records_boundary_and_never_orders_blind_retry():
    from cs2_coach.parser_diagnostics import failure_diagnostics,compatibility_summary
    data=failure_diagnostics(ValidationError('匿名 BOT 缺少血量'),stage='anonymous_bot')
    assert data['code']=='anonymous_bot_evidence' and data['retry_without_new_evidence'] is False
    events,_,_,roster,states=inactive_sample();reconcile_bot_takeovers(events,states,roster)
    summary=compatibility_summary(events)
    assert summary['applied_rules']['inactive_controller_takeover']==1
    assert summary['scoreboard_required'] is True


def test_nullable_event_entity_columns_remain_exact_integers_without_touching_steamids():
    import pandas as pd
    from cs2_coach.parser import records
    frame=pd.DataFrame({'assister_entity_id':[297,None],'assister_entity_serial':[801,None],
                        'attacker_steamid':[IDS[0],IDS[1]]})
    rows=records(frame)
    assert rows[0]['assister_entity_id']==297 and isinstance(rows[0]['assister_entity_id'],int)
    assert rows[0]['assister_entity_serial']==801 and isinstance(rows[0]['assister_entity_serial'],int)
    assert rows[1]['assister_entity_id'] is None
    assert rows[0]['attacker_steamid']==IDS[0]


def test_service_records_actionable_parse_failure_without_calling_ai(tmp_path,monkeypatch):
    from unittest.mock import Mock
    from cs2_coach.service import Service,read
    from cs2_coach.inputs import sha256
    service=Service(tmp_path,caller=Mock(side_effect=AssertionError('No AI for parse failure')))
    demo=tmp_path/'synthetic.dem';demo.write_bytes(b'synthetic demo placeholder')
    job={'id':sha256(demo),'status':'queued','parsed':None,'players':[],
         'demo_path':str(demo),'source_path':str(demo)}
    parser=Mock(side_effect=ValidationError('匿名 BOT 缺少唯一生命证据'))
    monkeypatch.setattr('cs2_coach.service.run',parser)
    service.process_job(job)
    saved=read(service.job_path(job['id']))
    assert saved['status']=='failed' and saved['parse_failure']['code']=='anonymous_bot_evidence'
    assert saved['parse_failure']['retry_without_new_evidence'] is False
    assert parser.call_count==1 and not service.caller.called


def test_anonymous_bot_snapshot_conflicts_with_death_even_when_raw_damage_looks_valid():
    from cs2_coach.analysis import reconcile_native_bot_entities
    events,_,_,_,states=native_sample();states[1]['health']=25
    with pytest.raises(ValidationError,match='实体血量冲突'):
        reconcile_native_bot_entities(events,states)


def test_multiple_same_tick_hurts_compare_final_snapshot_not_intermediate_hp():
    from cs2_coach.analysis import reconcile_native_bot_entities
    events,rounds,snapshots,roster,states=native_sample()
    first=events['player_hurt'][0];first.update(dmg_health=30,health=70,event_index=1)
    second={**first,'dmg_health':80,'health':0,'event_index':2};events['player_hurt'].append(second)
    reconcile_native_bot_entities(events,states)
    players,_,_=calculate(rounds,events,snapshots,roster)
    assert players[0]['damage']==100


def test_first_round_controller_is_restored_before_roster_and_scoreboard_selection():
    from cs2_coach.analysis import reconcile_roster,validate_roster
    events,rounds,snapshots,_,states=inactive_sample()
    # This is the only known account, and its original pawn is absent at the first freeze.
    raw=[{'tick':10,'steamid':IDS[5],'name':'合成玩家','health':None,'team_num':None,
          'CCSPlayerController.m_iTeamNum':2,'CCSPlayerController.m_iPawnHealth':0,'is_controlling_bot':False}]
    roster=reconcile_roster([IDS[5]],rounds,raw,snapshots,events,states,'synthetic-match')
    assert IDS[5] in validate_roster(roster)
    assert roster['analyzed_steamids']==[IDS[5]]
    assert next(p for p in roster['players'] if p['steamid']==IDS[5])['tracked'] is True


def test_anonymous_bot_lethal_hit_cannot_hide_a_missing_prior_health_change():
    from cs2_coach.analysis import reconcile_native_bot_entities
    events,rounds,snapshots,roster,states=native_sample()
    events['player_death']=[];events['player_hurt'][0].update(dmg_health=30,health=70)
    states[1]['health']=70
    second={**events['player_hurt'][0],'tick':30,'event_index':30,'dmg_health':100,'health':0}
    events['player_hurt'].append(second)
    states.extend([{**states[0],'tick':29,'health':50},{**states[1],'tick':30,'health':0}])
    reconcile_native_bot_entities(events,states)
    with pytest.raises(ValidationError,match='跨事件血量不连续'):
        calculate(rounds,events,snapshots,roster)
