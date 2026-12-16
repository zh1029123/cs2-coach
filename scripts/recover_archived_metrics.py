from collections import Counter,defaultdict
from hashlib import sha256
from pathlib import Path
import argparse,json,sys
import pyarrow.parquet as pq

PROJECT = Path(__file__).resolve().parents[1]
sys.path[:0] = [str(PROJECT / 'src'), str(PROJECT)]

from cs2_coach.analysis import (enemy_event, score_credit, credited_assist, scoreboard_index,
                                validate_roster, validated_manifest)
from cs2_coach.inputs import steamid
from cs2_coach.rating_recovery import recover_ratings
from cs2_coach.recovered_metrics import event_counts
from cs2_coach.scores import local_rating
from cs2_coach.features import build_shots, parse_document_matches
from cs2_coach.storage import atomic_text
from cs2_coach.weapons import live, normalize, weapon_damage_source, has_enemy_damage
from cs2_coach.weapon_usage import collect_usage, for_weapon
from scripts._selected_runs import selected_run

def load(p): return json.loads(p.read_bytes())
def rows(path,name,manifest):
 q=path/'events'/f'{name}.parquet'
 saved=manifest['event_counts'].get(name,{}).get('saved')
 if type(saved) is not int:return None
 v=pq.read_table(q).to_pylist() if q.exists() else []
 return v if len(v)==saved else None

def archive(path,m):
 players=load(path/'players.json')
 doc=load(path/'coaching_features.json')
 if not parse_document_matches(doc, path.parent.name, path.name):
  raise ValueError('档案选手特征与所选解析归属不一致')
 feats={f['steamid']:f for f in doc['players']}
 ds,fs,hs=(rows(path,n,m) for n in ('player_death','weapon_fire','player_hurt'))
 if ds is None:return {}
 ids={a['steamid'] for a in players if a['steamid'] in feats and a['status']=='present'}
 if not ids:return {}
 pr=defaultdict(list)
 for a in pq.read_table(path/'player_rounds.parquet').to_pylist():
  if a['steamid'] in ids:pr[a['steamid']].append(a)
 if any('pre_live' not in a or 'post_round' not in a for a in ds+list(fs or [])+list(hs or [])):return {}
 cov=doc.get('coverage') or {}
 if (cov.get('bot_takeover_rounds') or (m.get('feature_coverage') or {}).get('bot_takeover_rounds')
     or any(any(a.get(role+'_bot_takeover') for role in ('attacker','user','assister')) or
            (a.get('analysis_round') is not None and a.get('user_steamid') in (None,'0')) for a in ds)):
  return {}
 allstats=defaultdict(Counter); livestats=defaultdict(Counter)
 firearm_counts=defaultdict(Counter)
 for e in ds:
  if e.get('analysis_round') is None:continue
  a,v,s=(e.get(k) for k in ('attacker_steamid','user_steamid','assister_steamid'))
  n=e['analysis_round']; islive=live(e)
  for fld,sid,qual in [('d',v,score_credit(e,'user')),('k',a,enemy_event(e) and score_credit(e,'attacker')),('a',s,credited_assist(e,s))]:
   if sid in ids and qual:
    allstats[sid,n][fld]+=1
    if islive:livestats[sid,n][fld]+=1
    if islive and fld=='k' and (key:=normalize(e.get('weapon'))):
     firearm_counts[sid,key]['kills']+=1
     firearm_counts[sid,key]['headshot_kills']+=bool(e.get('headshot'))
 match_rounds=load(path/'match.json').get('rounds') if (path/'match.json').is_file() else None
 out={}
 for p in players:
  sid=p['steamid']
  if sid not in ids:continue
  led=pr[sid]; by_number={a['round']:a for a in led}
  if not led or len(by_number)!=len(led) or len(led)!=p.get('rounds_played'):continue
  if any(any(allstats[sid,a['round']][k]!=a.get(k) for k in 'kda') for a in led):continue
  if any(s==sid and n not in by_number for s,n in allstats):continue
  evid=feats[sid].get('kast_by_round') or []
  if not (len(evid)==len(led) and set(e['round'] for e in evid)==set(by_number)
          and all(type(e.get('kast')) is bool
                  and e.get('kill') is bool(livestats[sid,e['round']]['k'])
                  and e.get('assist') is bool(livestats[sid,e['round']]['a'])
                  and e['kast']==(e.get('kill') or e.get('assist') or e.get('survived') or e.get('traded'))
                  for e in evid)):
   out[sid]={};continue
  kas=sum(e['kast'] for e in evid)
  adjusted=[{**a,**{'live_'+k:livestats[sid,a['round']][k] for k in 'kda'}} for a in led]
  inputs={**feats[sid],'kast':{'numerator':kas,'denominator':len(evid),'value':kas/len(evid)},'kast_by_round':evid}
  rating=local_rating(p,inputs,round_rows=adjusted,match_rounds=match_rounds)
  out[sid]={'rating':rating} if rating.get('value') is not None else {}
 # No held-weapon deaths can be inferred from the scoreboard. Recover only
 # credited totals for accounts whose full K/D/A ledger matched the events.
 if all(type(e.get('headshot')) is bool for e in ds if live(e) and normalize(e.get('weapon'))):
  for (sid,key),counts in firearm_counts.items():
   if sid in out:
    out[sid].setdefault('weapons',{})[key]={'event_counts':event_counts(counts)}
 if fs is None or hs is None or cov.get('weapon_fire_event_available') is not True:return out
 shots,unmatched=build_shots({'weapon_fire':fs,'player_hurt':hs},ids)
 matchshot=defaultdict(list)
 for a in shots:
  if (k:=normalize(a['weapon'])):matchshot[a['steamid'],k].append(a)
 excluded={(x.get('steamid'),normalize(x.get('weapon'))) for x in unmatched}
 # Only accept archived enemy damage if those credited hits retained a valid value.
 missing_damage={s for a in hs if (s:=weapon_damage_source(a,ids)) is not None and not has_enemy_damage(a)}
 usage=collect_usage(ds,hs,shots,ids,None,True)
 for sid in ids:
  weapons=out.get(sid,{}).get('weapons',{})
  for old in feats[sid].get('weapons') or []:
   k=old['key']; u=for_weapon(usage[sid],k); fired=matchshot[sid,k]
   candidate={}
   if u['adr']['value'] is not None and (sid,k) not in missing_damage:
    candidate['adr']=u['adr']
   if fired and (sid,k) not in excluded and all(type(a.get('matched_enemy_hit')) is bool for a in fired):
    candidate['accuracy']={'numerator':sum(a['matched_enemy_hit'] for a in fired),'denominator':len(fired)}
   if candidate:weapons.setdefault(k,{}).update(candidate)
  if weapons:out.setdefault(sid,{})['weapons']=weapons
 return out

def raw(path):
 out={}
 for p in load(path/'players.json'):
  rate=p.get('local_rating') or {}
  if rate.get('value') is not None:out.setdefault(p['steamid'],{})['rating']=rate
 for f in load(path/'coaching_features.json')['players']:
  weapons={}
  for a in f.get('weapons',[]):
   k=a['key']; u=a.get('usage') or {}; q={}
   if counts:=event_counts(a):q['event_counts']=counts
   if (u.get('adr') or {}).get('value') is not None:q['adr']=u['adr']
   if u.get('kd_complete') is True and type((u.get('kd') or {}).get('deaths')) is int:q['kd']=u['kd']
   acc=a.get('accuracy') or {}
   if a.get('matching_reliable') is True and (acc.get('denominator') or 0)>0:q['accuracy']=acc
   ttk=a.get('ttk_ms') or {}
   if (ttk.get('samples') or 0)>0 and type(ttk.get('sum_ms')) in (int,float):q['ttk_ms']=ttk
   if q:weapons[k]=q
  if weapons:out.setdefault(f['steamid'],{})['weapons']=weapons
 return out

def compare(new,old):
 result=Counter()
 for sid,p in new.items():
  q=old.get(sid,{})
  if 'rating' in p and 'rating' in q:
   delta=abs(p['rating']['value']-q['rating']['value'])
   result['rating_overlap']+=1
   result['rating_different']+=int(delta>0.002)
  for key,x in p.get('weapons',{}).items():
   y=q.get('weapons',{}).get(key,{})
   for f in ('adr','accuracy'):
    if f in x and f in y:
     k=('damage','rounds') if f=='adr' else ('numerator','denominator')
     result[f+'_overlap']+=1
     result[f+'_different']+=int(any(x[f].get(z)!=y[f].get(z) for z in k))
 return result


def recovery_roster(path, manifest, match_id, *, current=False):
    body = (path / 'roster.json').read_bytes()
    roster = json.loads(body)
    if ((current or 'source_demo_sha256' in roster) and roster.get('source_demo_sha256') != match_id
            or (current or 'roster_sha256' in manifest) and manifest.get('roster_sha256') != sha256(body).hexdigest()):
        raise ValueError('恢复名单与解析来源或清单摘要不一致')
    accounts = validate_roster(roster)
    if 'analyzed_steamids' in roster:
        analyzed_list = roster['analyzed_steamids']
        if not isinstance(analyzed_list, list) or len(set(analyzed_list)) != len(analyzed_list):
            raise ValueError('分析名单无效或有重复账号')
        analyzed = set(analyzed_list)
    elif not current and roster.get('schema_version') == 1 and roster.get('seed_steamid') in accounts:
        analyzed = accounts  # The original seed-based parser analyzed the whole target team.
    else:
        raise ValueError('解析缺少可核验的分析名单')
    known = roster.get('known_steamids', sorted(analyzed))
    if (not isinstance(known, list) or not all(isinstance(sid, str) and steamid(sid) == sid for sid in known)
            or len(set(known)) != len(known) or not analyzed or set(known) & accounts != analyzed):
        raise ValueError('重解析名单无法核实')
    for row in roster['players']:
        sid = row['steamid']
        if sid not in accounts or ((current or 'tracked' in row) and row.get('tracked') is not (sid in analyzed)):
            raise ValueError('名单内的分析标记与实际账号不一致')
    return accounts, analyzed, known


def match_signature(path, manifest, match_id, *, current=False):
    match = load(path / 'match.json')
    teams = match['teams']
    scores = {team['initial_side']: team['score'] for team in teams}
    rounds = match['round_count']
    if (len(teams) != 2 or scores.keys() != {'T', 'CT'}
            or any(type(score) is not int or score < 0 for score in scores.values())
            or type(rounds) is not int or rounds <= 0 or sum(scores.values()) != rounds):
        raise ValueError('重解析正式回合与终场比分无法核实')
    accounts, analyzed, _ = recovery_roster(path, manifest, match_id, current=current)
    players = scoreboard_index(load(path / 'players.json'), ())
    if players.keys() != accounts:
        raise ValueError('选手统计的账号与解析名单不一致')
    participants = set()
    for sid, player in players.items():
        status = player.get('status')
        if status not in ('present', 'absent') or ((current or 'tracked' in player)
                                                   and player.get('tracked') is not (sid in analyzed)):
            raise ValueError('选手统计的参赛状态或分析标记与解析不一致')
        if status == 'present':
            participants.add(sid)
    if not participants:
        raise ValueError('选手统计缺少参赛账号')
    return (match['map_name'], rounds, scores), accounts, analyzed, participants


def verify_reparse(path, selected, match_id, workspace):
    if path.parent != workspace / 'data/parsed' / match_id or path.resolve() != path:
        raise ValueError('重解析结果不在该比赛的独立工作目录')
    manifest = load(path / 'manifest.json')
    if (not validated_manifest(manifest, match_id)
            or (manifest.get('source') or {}).get('demo_sha256') != match_id
            or manifest.get('run_id') != path.name):
        raise ValueError('重解析未通过校验或运行归属不一致')
    selected_manifest = load(selected / 'manifest.json')
    if (not validated_manifest(selected_manifest, match_id)
            or (selected_manifest.get('source') or {}).get('demo_sha256') != match_id
            or selected_manifest.get('run_id', selected.name) != selected.name):
        raise ValueError('当前选用解析的校验状态或运行来源不一致')
    signature = match_signature(selected, selected_manifest, match_id)
    if match_signature(path, manifest, match_id, current=True) != signature:
        raise ValueError('重解析地图、回合、比分、名单或参赛成员与当前选用解析不一致')
    features = load(path / 'coaching_features.json')
    if (not parse_document_matches(features, match_id, path.name)
            or scoreboard_index(features['players'], ()).keys() != signature[1]):
        raise ValueError('重解析的选手特征与参赛名单或比赛不一致')
    return signature[3]


def read_reparse(path, selected, match_id, workspace):
    participants = verify_reparse(path, selected, match_id, workspace)
    result = raw(path)
    if result.keys() - participants:
        raise ValueError('重解析指标含有未参赛账号')
    return result


def main():
    cli = argparse.ArgumentParser()
    cli.add_argument('--project', type=Path, required=True)
    cli.add_argument('--workspace', type=Path, required=True)
    args = cli.parse_args()
    project, workspace = args.project.resolve(), args.workspace.resolve()
    if project == workspace or project in workspace.parents:
        cli.error('恢复工作目录须与线上项目分离')
    ready = {}
    try:
        for line in (workspace / 'reparse.jsonl').read_text().splitlines():
            try:
                record = json.loads(line)
                if (isinstance(record, dict) and record.get('valid') is True
                        and isinstance(record.get('key'), str) and isinstance(record.get('out'), str)):
                    ready[record['key']] = Path(record['out'])
            except ValueError:
                continue
    except FileNotFoundError:
        pass

    out, counts, compared = {}, Counter(), Counter()
    data = project / 'data'
    for job_path in sorted((data / 'service/matches').glob('*.json')):
        match_id = job_path.stem
        selected = selected_run(data, job_path)
        if selected is None:
            continue
        path, manifest = selected
        if (manifest.get('source') or {}).get('demo_sha256') != match_id:
            continue
        old, exact = {}, {}
        try:
            old = archive(path, manifest)
        except (OSError, ValueError, KeyError, TypeError, AttributeError) as exc:
            counts['invalid_archive'] += 1
            print(type(exc).__name__, str(exc)[:180], file=sys.stderr)
        if match_id in ready:
            try:
                candidate = read_reparse(ready[match_id], path, match_id, workspace)
                compared.update(compare(candidate, old))
                exact = candidate
            except (OSError, ValueError, KeyError, TypeError, AttributeError) as exc:
                counts['invalid_reparse'] += 1
                print(type(exc).__name__, str(exc)[:180], file=sys.stderr)
        result = {sid: metrics for sid, metrics in (exact or old).items() if metrics}
        try:
            demo = Path(manifest.get('demo_path') or '')
            ratings = recover_ratings(path, manifest, demo=demo if demo.is_file() else None)
            for sid, rating in ratings.items():
                if 'rating' not in result.setdefault(sid, {}):
                    result[sid]['rating'] = rating
                    counts['personal_rating'] += 1
        except (OSError, ValueError, KeyError, TypeError, AttributeError) as exc:
            counts['invalid_personal_evidence'] += 1
            print(type(exc).__name__, str(exc)[:180], file=sys.stderr)
        if result:
            source = 'demo' if exact else 'archive'
            out[match_id] = {'run': path.name, 'source': source, 'players': result}
            counts[source] += 1
    print(counts, compared)
    atomic_text(workspace / 'assembled.json', json.dumps({'version': 1, 'matches': out},
                                                        separators=(',', ':'), ensure_ascii=False, allow_nan=False))
if __name__=='__main__':main()
