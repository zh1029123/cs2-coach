"""Teammate coordination evidence from saved demo events and 1 Hz positions.

只做可观测的配合行为：补枪、闪光配合、一起击杀、双人残局、进场顺序、位置配合、道具配合、
经济同步。位置每秒记录一次，用直线距离估算间距，不能证明路线、视野、背身或意图，
"离得近"不等于"配合好"；不做固定分工、指挥或语音意图评价。
"""

from bisect import bisect_right
from collections import defaultdict
from itertools import groupby
import json
from math import dist, isfinite
from pathlib import Path

from .analysis import actor_life_key, credited_assist, enemy_event, first_death_ticks
from .weapons import weapon_name

SIDECAR = "coordination_v1.json"
INPUT_VERSION = "coordination_input_v1"
POLICY = {
    "version": "coordination_v3",
    "scope": "正式回合；只统计目标队伍内部（对手位置未保存）。",
    "trade_window_seconds": 5.0,
    "trade_radius_units": 800.0,
    "follow_up_seconds": 3.0,
    "near_radius_units": 600.0,
    "group_radius_units": 600.0,
    "advance_units": 48.0,
    "focus_fire_seconds": 3.0,
    "crossfire_angle_min_degrees": 30.0,
    "crossfire_angle_max_degrees": 150.0,
    "crossfire_angle_status": "unavailable",
    "crossfire_angle_reason": "解析结果只保存目标队伍的位置，敌人位置没有保存，因此无法计算两名队友到敌人的夹角。"
                              "该阈值保留给后续保存敌人位置的解析版本，当前一律返回 null，不猜测。",
    "economy_sync_units": 1000.0,
    "sample_seconds": 1,
    "definitions": {
        "trade_mate_died_i_traded": "队友被敌人击杀时我还活着且在 800 单位内，记为一次机会；随后 5 秒内我击杀凶手，记为一次成功。",
        "trade_i_died_mate_traded": "我被敌人击杀时队友还活着且在 800 单位内，记为一次机会；随后 5 秒内该队友击杀凶手，记为一次成功。",
        "flash": "flash.i_flashed_for_mate_kill＝我丢闪、队友拿到击杀；flash.mate_flashed_for_my_kill＝队友丢闪、我拿到击杀；"
                 "flash.follow_up_kills_after_mate_flash＝队友闪到敌人后3秒内我击杀该敌人。",
        "shared_kill": "同一回合内同一个敌人先被一人打伤、后被另一人击杀；前者是我收掉残血，后者是队友收掉残血。",
        "two_v_n": "队友阵亡后场上恰好剩我们两人、敌人至少一人时的回合数与胜率。",
        "entry": "我是本回合第一个和敌人互相打出伤害的人且队友在 600 单位内：两人一起进场的次数，"
                 "以及队友 3 秒内跟进打同一个敌人的次数。",
        "space_distance": "两人同队且都活着、下包前、场上至少 3 人时，每秒记录一次的直线距离中位数。",
        "focus_fire": "两人在 3 秒内先后打中同一个敌人的次数（同一回合对同一个敌人只记一次）。",
        "crossfire": "两人到同一敌人夹角在30°~150°之间的事件数；需要敌人位置，当前解析结果不可用，返回 null。",
        "retaliation": "获队友回应的受击事件数。每次受击时队友在 600 单位内，且他随后 3 秒内也打中该敌人；同一次回应可能对应多次受击。",
        "synchronized_advances": "起点相距不超过 600 单位、同一窗口两人各移动至少 48 单位的次数，方向可以不同。",
        "utility_kill": "utility.mate_utility_then_my_kill：队友道具（闪光/HE/燃烧）生效后3秒内我击杀受影响的敌人；"
                        "utility.my_utility_then_mate_kill 反向同理。",
        "economy_sync": "同一回合两人装备价值的差值（中位数），以及差值不超过 1000 单位的回合占比。",
    },
    "limitations": "只看有伤害交换或致盲的行为，空枪和只靠走位施压看不到；位置每秒记录一次、用直线距离估算间距，离得近不等于配合好；"
                   "两人先后打中同一个敌人不等于交叉火力，夹角因缺少敌人位置无法计算；"
                   "样本不足（机会为0）时返回 null；不评价固定分工、指挥或语音意图。",
}


def preferred_pair_version(groups):
    """Use verified current samples first, with a labelled single-version legacy fallback."""
    for version in (POLICY['version'], 'coordination_v2'):
        if groups.get(version):
            return version
    return None


def _alive(row):
    return row is not None and row.get("is_alive") is True and row.get("is_connected") == 0


def _xyz(row):
    return (row["X"], row["Y"], row["Z"])


def _distance(a, b):
    return dist(_xyz(a), _xyz(b))


def _median(values):
    values = sorted(v for v in values if v is not None and isfinite(v))
    if not values:
        return None
    middle = len(values) // 2
    return values[middle] if len(values) % 2 else round((values[middle - 1] + values[middle]) / 2, 3)


class Positions:
    """按玩家维护逐秒位置，支持“某个 tick 之前最近一次的记录”。"""

    def __init__(self, rows):
        self.ticks = defaultdict(list)
        self.rows = defaultdict(list)
        for row in sorted(rows, key=lambda r: r["tick"]):
            self.ticks[row["steamid"]].append(row["tick"])
            self.rows[row["steamid"]].append(row)

    def at(self, sid, tick):
        ticks = self.ticks.get(sid)
        if not ticks:
            return None
        index = bisect_right(ticks, tick) - 1
        return self.rows[sid][index] if index >= 0 and tick - ticks[index] <= 64 else None

    def between(self, sid, start_tick, end_tick):
        ticks = self.ticks.get(sid)
        if not ticks:
            return []
        left = bisect_right(ticks, start_tick)
        right = bisect_right(ticks, end_tick)
        return self.rows[sid][left:right]


def _round_index(kills):
    by_round = defaultdict(list)
    for event in kills:
        if event.get("analysis_round") is not None:
            by_round[event["analysis_round"]].append(event)
    for events in by_round.values():
        events.sort(key=lambda e: (e["tick"], e.get("event_index", 0)))
    return by_round


def _filtered(events):
    return [e for e in events
            if e.get("analysis_round") is not None and not e.get("post_round") and not e.get("pre_live")]


def derive_coordination(positions_rows, rounds, hurts, kills, blinds, plants, features, ids, *, complete_deaths=True):
    """按“目标玩家 × 队友”输出配合数据。ids 为目标队伍 5 人。"""
    ids = set(ids)
    positions = Positions(positions_rows)
    candidate_rounds = {r["round"] for r in rounds}
    all_deaths = [e for e in _filtered(kills) if e['analysis_round'] in candidate_rounds]
    kills = [e for e in all_deaths if enemy_event(e)]
    damage = [e for e in _filtered(hurts) if enemy_event(e) and (e.get("enemy_damage") or 0) > 0]
    blinds = [e for e in _filtered(blinds) if enemy_event(e) and (e.get("blind_duration") or 0) > 0]
    kills_by_victim = defaultdict(list)
    damage_by_victim = defaultdict(list)
    for event in kills:
        kills_by_victim[(event["analysis_round"], actor_life_key(event, "user"))].append(event)
    for event in damage:
        damage_by_victim[(event["analysis_round"], actor_life_key(event, "user"))].append(event)
    damage_by_round = _round_index(damage)
    deaths_by_round = _round_index(all_deaths)
    valid_lineups = defaultdict(set)
    starts = {r["round"]: r["freeze_end_tick"] for r in rounds}
    died = first_death_ticks(all_deaths)

    def position(sid, tick, n, *, victim=False):
        row = positions.at(sid, tick)
        death = died.get((n, sid))
        if (not row or row["tick"] < starts[n]
                or death is not None and (death < tick or death == tick and not victim)):
            return None
        return row

    for player in features:
        if player.get('steamid') in ids:
            for row in player.get('kast_by_round') or []:
                if row['round'] in starts:
                    valid_lineups[row['round']].add(player['steamid'])
    plants_at = {}
    for event in _filtered(plants):
        n = event['analysis_round']
        plants_at[n] = min(event['tick'], plants_at.get(n, event['tick']))
    effects = defaultdict(list)
    for event in [*blinds, *(h for h in damage if weapon_name(h.get('weapon'))
                                      in ('hegrenade', 'inferno', 'molotov', 'incgrenade'))]:
        effects[event['analysis_round'], actor_life_key(event, 'user')].append(event)
    economy = {row["steamid"]: {item["round"]: item.get("equipment_value")
                                for item in (row.get("economy_by_round") or [])} for row in features}
    window_ticks = POLICY["trade_window_seconds"] * 64
    follow_ticks = POLICY["follow_up_seconds"] * 64

    def damage_within(actor, victim, after_tick, limit, round_number):
        return any(after_tick < e["tick"] <= after_tick + limit
                   for e in damage_by_victim.get((round_number, victim), []) if e["attacker_steamid"] == actor)

    def kill_within(actor, victim, after_tick, limit, round_number):
        return any(after_tick < e["tick"] <= after_tick + limit
                   for e in kills_by_victim.get((round_number, victim), []) if e["attacker_steamid"] == actor)

    players = {}
    for sid in sorted(ids):
        pairs = {}
        for mate in sorted(ids - {sid}):
            trade_given = trade_given_ok = trade_taken = trade_taken_ok = 0
            trade_delays = []
            flash_given = flash_taken = follow_up_kills = 0
            shared = i_finished = they_finished = 0
            two_v = two_v_wins = lineup_rounds = 0
            entry_pair = entry_follow = 0
            entry_distances = []
            retaliations = 0
            distances = []
            sync_advances = 0
            util_theirs = util_mine = 0
            economy_diffs = []
            # 同目标集火按 (回合, 敌人) 去重，避免同一场交火被多次计数。
            focus_pairs = set()

            for event in kills:
                round_number, tick = event["analysis_round"], event["tick"]
                attacker, victim = actor_life_key(event, "attacker"), actor_life_key(event, "user")
                # 补枪：队友阵亡 → 我是否补掉凶手；我阵亡 → 队友是否补掉凶手
                if victim == mate and attacker not in ids:
                    mine, theirs = position(sid, tick, round_number), position(mate, tick, round_number, victim=True)
                    if _alive(mine) and theirs is not None and _distance(mine, theirs) <= POLICY["trade_radius_units"]:
                        trade_given += 1
                        for later in kills_by_victim.get((round_number, attacker), []):
                            if later["attacker_steamid"] == sid and 0 < later["tick"] - tick <= window_ticks:
                                trade_given_ok += 1
                                trade_delays.append((later["tick"] - tick) / 64)
                                break
                if victim == sid and attacker not in ids:
                    mine, theirs = position(sid, tick, round_number, victim=True), position(mate, tick, round_number)
                    if _alive(theirs) and mine is not None and _distance(mine, theirs) <= POLICY["trade_radius_units"]:
                        trade_taken += 1
                        if kill_within(mate, attacker, tick, window_ticks, round_number):
                            trade_taken_ok += 1
                # 闪光助攻双向 + 闪后跟进击杀
                if event.get("assistedflash"):
                    if attacker == mate and credited_assist(event, sid):
                        flash_given += 1
                    if attacker == sid and credited_assist(event, mate):
                        flash_taken += 1
                # One kill can follow several flashes or damage ticks from the same teammate.
                if attacker in (sid, mate):
                    helper = mate if attacker == sid else sid
                    prior = [e for e in effects[round_number, victim] if e['attacker_steamid'] == helper
                             and 0 < tick - e['tick'] <= follow_ticks]
                    if attacker == sid:
                        util_theirs += bool(prior)
                        follow_up_kills += any(e.get('blind_duration', 0) > 0 for e in prior)
                    else:
                        util_mine += bool(prior)
                # 一起击杀：同一回合内同一敌人先被另一人打伤，后被这一人击杀
                if attacker == sid and any(h["attacker_steamid"] == mate and h["tick"] < tick
                                           for h in damage_by_victim.get((round_number, victim), [])):
                    shared += 1
                    i_finished += 1
                if attacker == mate and any(h["attacker_steamid"] == sid and h["tick"] < tick
                                            for h in damage_by_victim.get((round_number, victim), [])):
                    shared += 1
                    they_finished += 1

            for round_row in rounds:
                round_number = round_row["round"]
                # KAST coverage establishes a reconstructible 5v5 start. Resolve deaths as tick groups.
                alive_side = valid_lineups[round_number].copy()
                enemies_alive = 5
                if complete_deaths and len(alive_side) == 5 and {sid, mate} <= alive_side:
                    lineup_rounds += 1
                    for _, group in groupby(deaths_by_round[round_number], key=lambda e: e['tick']):
                        fallen = list(group)
                        own = [e for e in fallen if e['user_steamid'] in ids]
                        enemies_alive -= len(fallen) - len(own)
                        alive_side.difference_update(e['user_steamid'] for e in own)
                        if own and alive_side == {sid, mate} and enemies_alive > 0:
                            two_v += 1
                            side = own[0]['user_team_num']
                            two_v_wins += round_row['winner'] == ('T' if side == 2 else 'CT')
                            break
                # An ambiguous first-contact tick supplies no ordering between participants.
                contacts = damage_by_round[round_number]
                if contacts and all((actor_life_key(e, 'attacker'), actor_life_key(e, 'user')) ==
                                    (actor_life_key(contacts[0], 'attacker'), actor_life_key(contacts[0], 'user'))
                                    for e in contacts if e['tick'] == contacts[0]['tick']):
                    first = contacts[0]
                    attacker, victim = actor_life_key(first, "attacker"), actor_life_key(first, "user")
                    if attacker == sid or victim == sid:
                        mine, theirs = position(sid, first["tick"], round_number, victim=True), position(mate, first["tick"], round_number)
                        if _alive(mine) and _alive(theirs) and _distance(mine, theirs) <= POLICY["near_radius_units"]:
                            entry_pair += 1
                            entry_distances.append(_distance(mine, theirs))
                            enemy = victim if attacker == sid else attacker
                            if damage_within(mate, enemy, first["tick"], follow_ticks, round_number):
                                entry_follow += 1
                # 位置记录（下包前、场上≥3 人）
                start = round_row["freeze_end_tick"]
                end = min(round_row["end_tick"], plants_at.get(round_number, round_row["end_tick"] + 1) - 1)
                for sample in positions.between(sid, start, end):
                    if not _alive(position(sid, sample["tick"], round_number)):
                        continue
                    mate_sample = position(mate, sample["tick"], round_number)
                    if not _alive(mate_sample):
                        continue
                    if len([p for p in ids if _alive(position(p, sample["tick"], round_number))]) < 3:
                        continue
                    distances.append(_distance(sample, mate_sample))
                for sample in positions.between(sid, start, end)[::3]:
                    if sample["tick"] + 192 > end:
                        continue
                    later = position(sid, sample["tick"] + 192, round_number)
                    mate_now, mate_later = position(mate, sample["tick"], round_number), position(mate, sample["tick"] + 192, round_number)
                    if not (_alive(sample) and _alive(later) and _alive(mate_now) and _alive(mate_later)):
                        continue
                    if (dist(_xyz(sample), _xyz(later)) >= POLICY["advance_units"]
                            and dist(_xyz(mate_now), _xyz(mate_later)) >= POLICY["advance_units"]
                            and _distance(sample, mate_now) <= POLICY["group_radius_units"]):
                        sync_advances += 1
                # 同目标集火与回击（按回合内的伤害事件）
                for event in damage:
                    if event["analysis_round"] != round_number:
                        continue
                    enemy = actor_life_key(event, "user")
                    if event["attacker_steamid"] == sid and enemy not in ids:
                        # 先后顺序无关：谁先打都算这一次集火，同一回合同一敌人只记一次。
                        if any(other["attacker_steamid"] == mate and abs(other["tick"] - event["tick"]) <= follow_ticks
                               for other in damage_by_victim.get((round_number, enemy), [])):
                            focus_pairs.add((round_number, enemy))
                    if event["user_steamid"] == sid and event["attacker_steamid"] not in ids:
                        theirs = position(mate, event["tick"], round_number)
                        mine = position(sid, event["tick"], round_number, victim=True)
                        if _alive(theirs) and mine is not None and _distance(mine, theirs) <= POLICY["near_radius_units"]:
                            if damage_within(mate, actor_life_key(event, "attacker"), event["tick"], follow_ticks, round_number):
                                retaliations += 1
                mine_equip = (economy.get(sid) or {}).get(round_number)
                mate_equip = (economy.get(mate) or {}).get(round_number)
                if mine_equip is not None and mate_equip is not None:
                    economy_diffs.append(abs(mine_equip - mate_equip))

            same_tier = [value for value in economy_diffs if value <= POLICY["economy_sync_units"]]
            pairs[mate] = {
                "trade": {"mate_died_i_traded": {"opportunities": trade_given, "successes": trade_given_ok,
                                                 "median_delay_seconds": _median(trade_delays)},
                          "i_died_mate_traded": {"opportunities": trade_taken, "successes": trade_taken_ok}},
                "flash": {"i_flashed_for_mate_kill": flash_given, "mate_flashed_for_my_kill": flash_taken,
                          "follow_up_kills_after_mate_flash": follow_up_kills},
                "shared_kills": {"total": shared, "i_finished": i_finished, "mate_finished": they_finished},
                "two_v_n": {"entries": two_v if lineup_rounds else None, "wins": two_v_wins if lineup_rounds else None,
                            "sampled_rounds": lineup_rounds},
                "entry": {"paired_first_contacts": entry_pair, "mate_followed_up": entry_follow,
                          "median_distance_units": _median(entry_distances)},
                "space": {"median_distance_units": _median(distances), "focus_fire_events": len(focus_pairs),
                          "crossfire_angle_events": None,
                          "crossfire_angle_reason": POLICY["crossfire_angle_reason"],
                          "synchronized_advances": sync_advances, "mate_retaliations": retaliations},
                "utility": {"mate_utility_then_my_kill": util_theirs, "my_utility_then_mate_kill": util_mine},
                "economy": {"median_equip_diff": _median(economy_diffs), "sampled_rounds": len(economy_diffs), "same_tier_rounds": len(same_tier),
                            "same_tier_share": round(len(same_tier) / len(economy_diffs), 4) if economy_diffs else None},
            }
        players[sid] = {"pairs": pairs, "coverage": {"rounds": len(rounds), "positions": len(positions_rows),
                                                     "blinds": len(blinds), "damage_events": len(damage)}}
    return {"policy": POLICY, "players": players}


def attach_coordination(parsed, source, base, evidence):
    """把目标玩家 × 队友的配合证据注入 AI 输入。

    模型只看得到目标玩家自己的输入，队友的数据必须在这里显式给出；没有侧车文件或来源不匹配时
    只记录 coverage，不编造数值。
    """
    root = Path(parsed)
    context = {"version": INPUT_VERSION, "scope": POLICY["scope"], "limitations": POLICY["limitations"],
               "definitions": POLICY["definitions"], "coverage": {}, "metrics": {}}
    path = root / SIDECAR
    if not path.exists():
        context["coverage"][SIDECAR] = "missing"
        evidence["coordination"] = {"label": "与队友的配合行为", "status": "no_data",
                                    "reason": "本场没有保存配合侧车（旧解析或补算出错）",
                                    "limitation": POLICY["limitations"]}
        return context
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        context["coverage"][SIDECAR] = "unreadable"
        evidence["coordination"] = {"label": "与队友的配合行为", "status": "no_data",
                                    "reason": "配合侧车无法读取", "limitation": POLICY["limitations"]}
        return context
    if (not source.get("source_demo_sha256") or data.get("source_demo_sha256") != source["source_demo_sha256"]
            or data.get("parsed_run") != root.name):
        context["coverage"][SIDECAR] = "source_mismatch"
        evidence["coordination"] = {"label": "与队友的配合行为", "status": "no_data",
                                    "reason": "配合侧车与本次解析结果不一致，未使用",
                                    "limitation": POLICY["limitations"]}
        return context
    player = (data.get("players") or {}).get(base["steamid"])
    if player is None:
        context["coverage"][SIDECAR] = "player_missing"
        evidence["coordination"] = {"label": "与队友的配合行为", "status": "no_data",
                                    "reason": "该玩家不在本场配合侧车里（名单外或未参赛）",
                                    "limitation": POLICY["limitations"]}
        return context
    definitions = data["policy"].get("definitions")
    if isinstance(definitions, dict):
        definitions = {k: v.replace("凶手", "刚才拿到击杀的对手") if isinstance(v, str) else v
                       for k, v in definitions.items()}
    context["definitions"] = definitions
    context["policy_version"] = data["policy"].get("version")
    context["coverage"][SIDECAR] = "available"
    context["coverage"]["rounds"] = player.get("coverage", {}).get("rounds")
    names = {row["steamid"]: row.get("name") for row in source.get("base_players", [])}
    provenance = {"file": SIDECAR, "source_demo_sha256": data["source_demo_sha256"],
                  "parsed_run": data["parsed_run"], "policy_version": data["policy"]["version"]}
    for index, (mate, pair) in enumerate(sorted((player.get("pairs") or {}).items()), start=1):
        ref = f"coord_mate_{index}"
        evidence[ref] = {"label": f"与队友 {names.get(mate) or mate} 的配合",
                         "unit": "coord",
                         "mate_steamid": mate, "mate_name": names.get(mate),
                         "scope": data["policy"].get("scope"), "definitions": definitions,
                         "limitation": data["policy"].get("limitations"), "data": pair, "source": provenance}
        context["metrics"][mate] = {"evidence_id": ref, "mate_name": names.get(mate)}
    if not context["metrics"]:
        evidence["coordination"] = {"label": "与队友的配合行为", "status": "no_data",
                                    "reason": "本场没有可比较的同队队友", "limitation": POLICY["limitations"]}
    return context
