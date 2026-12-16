"""每十场一个固定块（1~10、11~20……）的纯本地聚合，不调用 AI。

- 排序：真实比赛时间优先，缺失时回退导入时间（与页面列表一致），同一时间按比赛 ID。
- 分块：按上面的顺序每 10 场一块；最后不满 10 场的块标记为进行中。
- 展示：只有打满 10 场的块才出现在个人页；进行中的块保留数据但不展示。
- 内容：场次、胜负、指标分子/分母、MVP 与「蛆」次数，以及每场的简要明细。
- 计算方式：无样本的指标为 null，不当成 0；计算方式随块返回，见 RULE。

`data/blocks/<身份>/block-<序号>.json` 只在比赛完成时补写还没落盘的完整块，
已冻结的块不重写：块级结论在补齐第 10 场那一刻固定。页面按当前数据实时计算，
命中同一批比赛 ID 的冻结记录时标注 frozen，不因为回填而悄悄改写历史块。
"""

import hashlib
import json
from datetime import date, datetime, time, timezone
from pathlib import Path

from .presentation import SHANGHAI, order_key
from .recovered_metrics import load_recovery, recovered_players, use_features, use_player_rating
from .scores import player_totals
from .features import parse_document_matches, stored_feature_rows

BLOCK_SIZE = 10
VERSION = 'blocks_v1'
# 聚合与计算方式的版本：改这里的算法、定义或展示字段时必须一起改，否则冻结记录会被误判成仍然有效。
STATS_VERSION = 'blocks_stats_v9'
FROZEN_COMPATIBILITY = {STATS_VERSION: frozenset(f'blocks_stats_v{n}' for n in range(3, 9))}
RULE = ('十局块：按真实比赛时间（缺失回退导入时间）排序，每 10 场一块，编号从 1 开始。'
        '块内场数与胜负按已参赛比赛统计，Rating、RWS 分别只在同一版本内取各场简单平均，跨版本不求均值，ADR 为块内总伤害/总回合，'
        '爆头率为计分板爆头击杀/全部对敌击杀，K/D 为总击杀/总死亡，各比率只取分子分母均有记录的场次，胜率含平局。残局与多杀按块内各场相加。'
        'MVP 为该场获胜且本地计算的 RWS 最高（比赛记录里的既有结论），失常次数按每场冻结的判定统计；'
        '两者按本场账号计数。不足 10 场的块不展示，避免用半块数据下结论。')


def chronological(pairs):
    """把 (比赛字典, 该玩家该场的行) 按比赛时间升序排列；同一时间按比赛 ID。"""
    return sorted(pairs, key=lambda pair: order_key(pair[0]))


def _entry(match, row):
    stats = row.get('stats') or {}
    return {
        'match_id': match['id'],
        'map_name': (match.get('match') or {}).get('map_name'),
        'outcome': row.get('outcome'),
        'started_at': match.get('started_at'),
        'match_date': match.get('match_date'),
        'time_precision': match.get('time_precision'),
        'imported_at': match.get('imported_at'),
        'mvp': bool(match.get('account_steamid') and match['account_steamid'] in (match.get('mvp_steamids') or [])),
        'slump': bool(match.get('account_steamid') and (match.get('slump') or {}).get('steamid') == match['account_steamid']),
        'account_steamid': match.get('account_steamid'),
        'stats': stats,
        'features': row.get('features') or {},
    }


def _detail(entry):
    stats = entry['stats']
    kills, deaths = stats.get('k'), stats.get('d')
    return {'match_id': entry['match_id'], 'map_name': entry['map_name'], 'outcome': entry['outcome'],
            'mvp': entry['mvp'], 'slump': entry['slump'],
            'account_steamid': entry.get('account_steamid'),
            'rating': (stats.get('local_rating') or {}).get('value'),
            'rating_version': (stats.get('local_rating') or {}).get('version') or 'legacy_unspecified',
            'rws': (stats.get('rws') or {}).get('value'),
            'rws_version': (stats.get('rws') or {}).get('version') or 'legacy_unspecified',
            'adr': stats.get('adr'), 'rounds': stats.get('rounds_played'),
            'kills': kills, 'deaths': deaths, 'assists': stats.get('a'),
            'kd': round(kills / deaths, 3) if kills is not None and deaths else None}


def _time_bounds(entry):
    """Earliest and latest possible local instant at the supplied precision."""
    try:
        if entry.get('started_at'):
            stamp = datetime.fromisoformat(entry['started_at'].replace('Z', '+00:00'))
            if stamp.tzinfo is None:
                return None
            start = stamp.astimezone(SHANGHAI)
            if entry.get('time_precision') == 'minute':
                return start.replace(second=0, microsecond=0), start.replace(second=59, microsecond=999999)
            if entry.get('time_precision') == 'second':
                return start.replace(microsecond=0), start.replace(microsecond=999999)
            if entry.get('time_precision') != 'date':
                return start, start
            day = start.date()
        else:
            day = date.fromisoformat(entry['match_date'])
        return datetime.combine(day, time.min, SHANGHAI), datetime.combine(day, time.max, SHANGHAI)
    except (TypeError, KeyError, ValueError, AttributeError):
        return None


def _period(entries):
    """块的起止：优先真实比赛时间；缺时间就不写日期，不伪造。"""
    dated = [entry for entry in entries if entry.get('started_at') or entry.get('match_date')]
    bounds = [_time_bounds(entry) for entry in entries]
    ordered_phases = (len(bounds) == BLOCK_SIZE and all(bounds)
                      and max(end for _, end in bounds[:5]) < min(start for start, _ in bounds[5:]))
    if not dated:
        return {'start': None, 'end': None, 'time_status': 'missing', 'ordered_phases': False}
    first, last = dated[0], dated[-1]
    return {'start': first.get('started_at') or first.get('match_date'),
            'end': last.get('started_at') or last.get('match_date'),
            'ordered_phases': ordered_phases,
            'time_status': 'available' if all(bounds) else 'partial'}


def summarize(index, entries):
    rows = [{'match_id': entry['match_id'], 'stats': entry['stats'],
             'features': entry['features'], 'outcome': entry['outcome']} for entry in entries]
    return {
        'version': VERSION, 'stats_version': STATS_VERSION, 'index': index, 'complete': len(entries) == BLOCK_SIZE,
        'matches': len(entries), 'match_ids': [entry['match_id'] for entry in entries],
        'period': _period(entries),
        'honors': {'mvp': sum(1 for entry in entries if entry['mvp']),
                   'slump': sum(1 for entry in entries if entry['slump'])},
        'totals': player_totals(rows),
        'detail': [_detail(entry) for entry in entries],
        'rule': RULE,
    }


def _groups(pairs, size):
    # 没有解析统计的场次不计入块：块内场数必须和块内指标的分母一致。
    played = [(match, row) for match, row in chronological(pairs)
              if row.get('stats') and match.get('status') not in ('blocked', 'parsing')
              and (match.get('status') not in ('queued', 'analyzing') or match.get('statistics_eligible'))]
    for offset in range(0, len(played), size):
        yield offset // size + 1, played[offset:offset + size]


def build_blocks(pairs, size=BLOCK_SIZE):
    """pairs: [(比赛字典, 该玩家该场的行)] 任意顺序 → 按时间升序切成固定块。"""
    return [summarize(index, [_entry(match, row) for match, row in group]) for index, group in _groups(pairs, size)]


def ready_blocks(pairs, *, trigger_match_id=None, only_match_ids=None, missing_features=None, waiting_members=None):
    """Select fixed windows from validated scores first, then read their player features."""
    cache = {}
    for index, group in _groups(pairs, BLOCK_SIZE):
        if len(group) != BLOCK_SIZE:
            continue
        ids = tuple(match['id'] for match, _ in group)
        if trigger_match_id is not None and trigger_match_id not in ids:
            continue
        if only_match_ids is not None and ids not in only_match_ids:
            continue
        if any(match.get('status') in ('queued', 'analyzing') for match, _ in group):
            if waiting_members is not None:
                waiting_members.add(ids)
            continue
        members = []
        for match, row in group:
            if row['match_id'] != match['id']:
                raise ValueError('十局窗口的比赛归属不一致')
            account = row.get('account_steamid')
            try:
                features = row['features'] if 'features' in row else feature_rows(
                    row['parsed'], match['id'], cache).get(account)
            except FileNotFoundError:
                break
            if features is None:
                break  # Keep the match in this window; a later window cannot take its place.
            if not isinstance(features, dict) or (account and features.get('steamid', account) != account):
                raise ValueError('十局窗口的选手特征归属不一致')
            members.append((match, {**row, 'features': use_features(features, row.get('recovered_player'))}))
        if len(members) == BLOCK_SIZE:
            yield summarize(index, [_entry(match, row) for match, row in members]), members
        elif missing_features is not None:
            missing_features.add(ids)


def fingerprint(block, *, stats_version=None):
    """冻结指纹：计算方式版本 + 块号 + 比赛 ID。只看比赛 ID 无法证明统计方式没变过。"""
    payload = '|'.join([VERSION, stats_version or STATS_VERSION, str(block['index']), *block['match_ids']])
    return hashlib.sha256(payload.encode('utf-8')).hexdigest()


def snapshot_dir(service, identity):
    return service.data / 'blocks' / identity


def load_snapshots(service, identity):
    directory = snapshot_dir(service, identity)
    saved = {}
    for path in sorted(directory.glob('block-*.json')) if directory.exists() else []:
        try:
            record = json.loads(path.read_text(encoding='utf-8'))
            saved[record['index']] = record
        except (OSError, ValueError, KeyError):
            continue
    return saved


def annotate(service, identity, blocks):
    """命中冻结记录时用冻结值替换实时值，让页面展示的"冻结"名副其实。"""
    saved = load_snapshots(service, identity)
    for block in blocks:
        record = saved.get(block['index'])
        legacy = bool(record) and record.get('stats_version') in FROZEN_COMPATIBILITY.get(STATS_VERSION, ())
        matched = bool(record) and (legacy or record.get('stats_version') == STATS_VERSION) and (
            record.get('match_ids') == block['match_ids'] and
            record.get('fingerprint') == fingerprint(block, stats_version=record['stats_version']))
        block['frozen_legacy'] = bool(matched and legacy)
        block['frozen'] = matched
        block['frozen_at'] = record.get('frozen_at') if matched else None
        if matched:
            for key in ('totals', 'detail', 'honors', 'period', 'matches', 'stats_version', 'rule'):
                if key in record:
                    block[key] = record[key]
    return blocks


def freeze(service, identity, blocks, at=None, *, force=False):
    """补写还没落盘的完整块；已冻结的块和进行中的块都不写。"""
    at = at or datetime.now(timezone.utc).isoformat()
    directory = snapshot_dir(service, identity)
    directory.mkdir(parents=True, exist_ok=True)
    written = []
    for block in blocks:
        if not block['complete']:
            continue
        path = directory / f"block-{block['index']:03d}.json"
        if path.exists() and not force:
            continue
        record = {'version': VERSION, 'stats_version': STATS_VERSION, 'identity': identity, 'index': block['index'],
                  'match_ids': block['match_ids'], 'fingerprint': fingerprint(block), 'frozen_at': at,
                  'matches': block['matches'], 'period': block['period'], 'honors': block['honors'],
                  'totals': block['totals'], 'detail': block['detail'], 'rule': RULE}
        from .storage import atomic_text
        atomic_text(path, json.dumps(record, ensure_ascii=False, indent=2, allow_nan=False))
        written.append(block['index'])
    return written


def feature_rows(root, match_id, cache):
    """解析结果里的个人特征行，按比赛缓存；块只用到 player_totals 的字段。"""
    root = Path(root)
    key = (root, match_id)
    if key not in cache:
        data = json.loads((root / 'coaching_features.json').read_text(encoding='utf-8'))
        raw = data.get('players') if isinstance(data, dict) else None
        if (not isinstance(raw, list) or any(not isinstance(row, dict) or not isinstance(row.get('steamid'), str)
                                            for row in raw)
                or len({row['steamid'] for row in raw}) != len(raw)
                or not parse_document_matches(data, match_id, root.name)):
            raise ValueError('十局窗口的选手特征文件无效或归属不一致')
        cache[key] = {row['steamid']: row for row in stored_feature_rows(data)}
    return cache[key]


def collect_pairs(service, identity, jobs=None, *, strict=True, include_features=True):
    """按合并身份收集该玩家的 (比赛字典, 行)。

    规则与玩家页一致：名单外队友和未参赛场次不计入，同一场两个账号只算一次。
    使用 ready_blocks 生成或冻结报告时，可以推迟到窗口选定后再读特征。
    """
    from . import identities
    from .scores import tracked_outcome

    aliases = identities.load(service.data)
    cache = {}
    pairs = []
    for job in service.jobs() if jobs is None else jobs:
        if job.get('status') == 'parsing':
            continue
        if not any(identities.canonical(aliases, p['steamid']) == identity and p['status'] not in ('absent', 'teammate')
                   for p in job['players']) or not service.statistics_eligible(job, strict=strict):
            continue
        public = service.with_identities(service.public_job(job, include_reports=False), aliases)
        if not public['statistics_eligible']:
            if strict:
                raise ValueError('十局窗口的选手数据不完整')
            continue
        for player in public['players']:
            if player.get('canonical_steamid') != identity or player['status'] in ('absent', 'teammate'):
                continue
            row = {'match_id': public['id'], 'stats': player.get('stats') or {},
                   'outcome': tracked_outcome(public.get('match') or {}),
                   'match': public.get('match') or {},
                   # 跨场汇总需要回到解析结果与已有单场报告，路径随记录一起带出。
                   'parsed': job['parsed'], 'account_steamid': player['steamid'],
                   'analysis_id': player.get('analysis_id') or job.get('analysis_id')}
            if include_features:
                try:
                    row['features'] = feature_rows(job['parsed'], public['id'], cache).get(player['steamid'])
                except (FileNotFoundError, ValueError):
                    if strict:
                        raise
                    row['features'] = None
            pairs.append(({**public, 'account_steamid': player['steamid']}, row))
            break
    return pairs


def local_block_pairs(service, identity, jobs=None):
    """New local freezes use the same evidence as the career page. Keep feature loading lazy."""
    pairs = collect_pairs(service, identity, jobs, include_features=False)
    recovery = load_recovery(service.data)
    if recovery:
        for match, row in pairs:
            restored = recovered_players(recovery, match['id'], row['parsed']).get(row['account_steamid'])
            row['stats'] = use_player_rating(row['stats'], restored)
            if restored:
                row['recovered_player'] = restored
    return pairs


def freeze_for_identities(service, targets, at=None):
    """比赛完成后给相关身份补写完整块；由调用方负责兜异常，不影响分析与报告。"""
    written = {}
    for identity in sorted(set(targets)):
        pairs = local_block_pairs(service, identity)
        complete = [block for block, _ in ready_blocks(pairs)]
        created = freeze(service, identity, complete, at) if complete else []
        if created:
            written[identity] = created
    return written
