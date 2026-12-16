"""Read-only Perfect World match-list adapter; never store authentication headers."""
import math
import os
import re
from pathlib import Path
from dotenv import dotenv_values
import httpx

URL = 'https://api.wmpvp.com/api/csgo/home/match/list'


class PlatformError(ValueError):
    pass


def settings(project):
    env = {**dotenv_values(Path(project) / '.env'), **os.environ}
    return {'enabled': env.get('PERFECTWORLD_ENABLED', '0') == '1',
            'token': env.get('PERFECTWORLD_TOKEN', ''),
            'steamid': env.get('PERFECTWORLD_STEAM_ID', ''),
            'appversion': env.get('PERFECTWORLD_APP_VERSION', '3.5.4.172')}


def match_id(filename):
    match = re.fullmatch(r'(\d{19,20})(?:_\d+)?\.(?:dem|zip)', Path(filename).name, re.I)
    if not match:
        raise PlatformError('文件名没有可识别的完美比赛 ID，请保留平台原始文件名')
    return 'PVP@' + match[1]


def validate_record(record, player, expected_id, match):
    if record.get('matchId') != expected_id or str(record.get('playerId')) != player['steamid']:
        raise PlatformError('平台比赛或玩家身份不匹配')
    for external, local in [('kill', 'k'), ('death', 'd'), ('assist', 'a')]:
        if record.get(external) != player[local]:
            raise PlatformError('平台 K/D/A 与 Demo 不一致，停止导入评分')
    if sorted([record.get('score1', -1), record.get('score2', -1)]) != sorted(t['score'] for t in match['teams']):
        raise PlatformError('平台比分与 Demo 不一致，停止导入评分')
    value = record.get('pwRating')
    if isinstance(value, bool) or not isinstance(value, (int, float)) or not math.isfinite(value) or value < 0:
        raise PlatformError('平台未返回有效 pwRating，不使用普通 rating 代替')
    old = player.get('rating_pro', {})
    if old.get('source') == 'user_csv' and old.get('value') is not None and abs(old['value'] - value) > .011:
        raise PlatformError('平台 pwRating 与用户确认的 Rating Pro 不一致，需核对字段含义')
    return {'value': value, 'source': 'perfectworld_api', 'field': 'pwRating', 'status': 'imported',
            'label': '完美 Rating Pro', 'match_id': expected_id, 'reason': None}


def fetch_scores(config, filename, players, match, client=None):
    if not config['token'] or not re.fullmatch(r'\d{17}', config['steamid']):
        raise PlatformError('请在本地 .env 配置完美 Token 和对应 SteamID')
    target = match_id(filename)
    owned = client is None
    client = client or httpx.Client(timeout=30, follow_redirects=False)
    scores = {}
    try:
        for player in players:
            for page in range(1, 11):
                try:
                    response = client.post(URL, headers={'token': config['token'], 'appversion': config['appversion']},
                                           json={'csgoSeasonId': 'recent', 'dataSource': 3, 'mySteamId': int(config['steamid']),
                                                 'toSteamId': int(player['steamid']), 'page': page, 'pageSize': 50, 'pvpType': -1})
                    response.raise_for_status()
                    body = response.json()
                except (httpx.HTTPError, ValueError):
                    raise PlatformError('完美接口连接或响应异常，未重试') from None
                if not isinstance(body, dict) or body.get('statusCode') != 0:
                    raise PlatformError('完美接口拒绝查询，请核对登录授权、版本或访问权限')
                data = body.get('data')
                if not isinstance(data, dict) or data.get('dataPublic') is False:
                    raise PlatformError('平台战绩不可访问')
                records = data.get('matchList')
                if not isinstance(records, list) or any(not isinstance(r, dict) for r in records):
                    raise PlatformError('平台战绩响应格式发生变化')
                found = [r for r in records if r.get('matchId') == target]
                if len(found) > 1:
                    raise PlatformError('平台返回重复比赛记录')
                if found:
                    scores[player['steamid']] = validate_record(found[0], player, target, match)
                    break
                if len(records) < 50:
                    raise PlatformError('玩家近期战绩中未找到本场比赛')
            else:
                raise PlatformError('在最近500场记录中未找到比赛')
        return scores
    finally:
        if owned:
            client.close()
