"""Read-only catalogue of current, complete ten-match reports."""
import hashlib
import json

from . import crossmatch
from .analysis_review import READABLE_CROSS_INPUTS
from .service import read


def member_window_id(members):
    return hashlib.sha256(json.dumps(members, separators=(',', ':')).encode()).hexdigest()


def catalog(data, identity, blocks):
    windows = {tuple(b['match_ids']): b for b in blocks if b.get('complete')}
    chosen = {}
    for path in sorted((data / 'reports' / identity / 'cross').glob('*/result.json')):
        saved = read(path)
        members = tuple(saved.get('match_ids') or [])
        block = windows.get(members)
        if (not block or saved.get('status') != 'complete' or not saved.get('report')
                or saved.get('input_version') not in READABLE_CROSS_INPUTS):
            continue
        historical = saved.get('input_version') != crossmatch.INPUT_VERSION
        order = (not historical, saved.get('completed_at') or '', path.parent.name)
        if members in chosen and chosen[members][0] >= order:
            continue
        window_id = member_window_id(members)
        value = {'window_id': window_id, 'match_ids': list(members), 'block_index': block['index'],
                 'report': saved['report'], 'historical': historical, 'completed_at': saved.get('completed_at'),
                 'prompt_version': saved.get('prompt_version'), 'totals': block.get('totals'),
                 'report_totals': ((saved.get('evidence') or {}).get('cross_window') or {}).get('data', {}).get('totals'),
                 'period': block.get('period'), 'evidence': saved.get('evidence')}
        value['revision'] = hashlib.sha256(json.dumps({k: v for k, v in value.items() if k != 'completed_at'},
            sort_keys=True, ensure_ascii=False).encode()).hexdigest()
        chosen[members] = (order, value)
    return sorted((pair[1] for pair in chosen.values()), key=lambda row: (row['block_index'], row['window_id']))
