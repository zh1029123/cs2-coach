"""Merge one person's several Steam accounts into a single identity for display.

The mapping lives in the local, git-ignored ``data/reference/identities.json``::

    {"aliases": {"<被合并的SteamID>": "<作为本人的SteamID>"},
     "display_names": {"<作为本人的SteamID>": "<固定展示名>"}}

Raw demo data, parsed runs and AI reports keep their original SteamID; the mapping is
applied when reading, so merging never rewrites history.
"""

import json
from pathlib import Path
import re

from .storage import atomic_json, file_lock

STEAM_ID = re.compile(r'\d{17}')
MAX_HOPS = 5


def _read_config(data):
    path = Path(data) / 'reference' / 'identities.json'
    try:
        raw = json.loads(path.read_text(encoding='utf-8'))
    except (OSError, json.JSONDecodeError):
        return {}
    return raw if isinstance(raw, dict) else {}


def load(data):
    """Return {alias_steamid: canonical_steamid}; invalid or self-referencing entries are ignored."""
    return _aliases(_read_config(data))


def _aliases(config):
    aliases = config.get('aliases')
    if not isinstance(aliases, dict):
        return {}
    result = {}
    for alias, canonical in aliases.items():
        alias, canonical = str(alias), str(canonical)
        if alias != canonical and STEAM_ID.fullmatch(alias) and STEAM_ID.fullmatch(canonical):
            result[alias] = canonical
    return result


def display_names(data):
    names = _read_config(data).get('display_names')
    if not isinstance(names, dict):
        return {}
    return {sid: name.strip() for sid, name in names.items() if STEAM_ID.fullmatch(sid)
            and isinstance(name, str) and name.strip()}


def canonical(aliases, sid):
    """Follow the chain to the account that represents this person."""
    seen = set()
    current = sid
    for _ in range(MAX_HOPS):
        nxt = aliases.get(current)
        if not nxt or nxt in seen:
            break
        seen.add(current)
        current = nxt
    return current


def merge(data, source, target, target_name):
    """Move a displayed player and their aliases to another main account."""
    path = Path(data) / 'reference' / 'identities.json'
    with file_lock(Path(data) / 'service' / 'identities.lock'):
        try:
            config = json.loads(path.read_text(encoding='utf-8'))
        except FileNotFoundError:
            config = {}
        except (UnicodeError, json.JSONDecodeError) as exc:
            raise ValueError('身份配置无法读取') from exc
        if not isinstance(config, dict) or any(
            not isinstance(config.get(key, {}), dict) for key in ('aliases', 'display_names')
        ):
            raise ValueError('身份配置格式无效')
        aliases = _aliases(config)
        if source == target:
            raise ValueError('请选择另一个玩家作为主账号')
        source_identity = canonical(aliases, source)
        if source_identity == target and target not in aliases:
            return False
        if source in aliases or target in aliases:
            raise ValueError('账号已合并，请刷新后重新选择')
        mapping = config.setdefault('aliases', {})
        for alias in aliases:
            if canonical(aliases, alias) == source:
                mapping[alias] = target
        mapping[source] = target
        names = config.setdefault('display_names', {})
        if not isinstance(names.get(target), str) or not names[target].strip():
            names[target] = target_name
        atomic_json(path, config)
        return True


def account_display_names(data, steamids):
    """Look up fixed display names for the accounts in one match."""
    names = display_names(data)
    if not names:
        return {}
    aliases = load(data)
    return {sid: names[identity] for sid in steamids
            if (identity := canonical(aliases, sid)) in names}


def names_by_identity(matches, aliases):
    """Display name per identity: prefer the canonical account, else the newest alias match."""
    chosen = {}
    for match in matches:  # 已按时间从新到旧排序
        for player in match.get('players', []):
            if not player.get('name'):
                continue
            identity = canonical(aliases, player['steamid'])
            exact = player['steamid'] == identity
            current = chosen.get(identity)
            if current is None or (exact and not current['exact']):
                chosen[identity] = {'name': player['name'], 'exact': exact}
    return {identity: value['name'] for identity, value in chosen.items()}
