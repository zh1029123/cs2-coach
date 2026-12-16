"""Explicit round, identity and scoring rules, independent of the parser."""

from bisect import bisect_right
from collections import Counter, defaultdict
import math

from .inputs import ValidationError, steamid

POLICY_VERSION = "1.3.0"
HURT_EVIDENCE_FIELDS = ("health_before", "health_delta", "effective_damage", "overkill_damage", "enemy_damage")
POLICY = {
    "version": POLICY_VERSION,
    "rounds": "Completed non-warmup rounds; one match-start and one match-end required; ambiguous restarts rejected.",
    "kills": "Enemy kills from player_death; teamkills and suicides separate; deaths include all causes. Freeze-time suicides require start/freeze scoreboard confirmation; reconnect-restored deaths are retained as evidence but not counted. Freeze-time deaths are excluded from live combat metrics.",
    "assists": "Demo-reported assister against an enemy victim, including flash assists and friendly-fire/world finishes. Same-controller BOT finish may retain a prior-human-life assist only with verified BOT life and exact assist counter increase; not HLTV's assist formula.",
    "damage": "Enemy player_hurt.dmg_health capped by verified pre-hit health, including anonymous BOT pawn+entity-serial snapshots. Unknown HP is never assumed full. Team/self/world damage excluded. Preserve HP delta separately (integer fields may differ by one).",
    "bot_takeover": "Separate life chains verified by explicit takeover events, prior deaths and controller pawn transitions/health. Original SteamIDs stay unchanged. Target-team BOT-life K/D/A credit is verified against controller scoreboard changes at each death tick. Damage includes attributable controlled-BOT actions, capped by victim HP. Inactive original pawns require stable controller team and explicit zero prior pawn HP; anonymous BOTs use raw event pawn, stable entity serial and full pawn handle at tick-1/tick without invented SteamIDs. Controlled-pawn movement/positions are unavailable, not inferred. Final personal K/D/A must still match the scoreboard.",
    "post_round": "Count through next round_start (exclusive), or match-end tick (inclusive); also record separate live-only K/D/A and damage from freeze_end through round_end (inclusive).",
    "adr": "Unrounded damage / rounds present at freeze end. Integer floor comparison is a hypothesis, not a confirmed platform formula.",
    "time": "Raw demo tick and parser game_time; round elapsed time measured from freeze end, including pauses.",
    "ordering": "event_index preserves order within each event type. No cross-type subtick order is inferred.",
    "rating": "User-confirmed Perfect World Rating Pro imported from reference CSV; no local approximation.",
}


def scoreboard_index(rows, participants):
    """A saved scoreboard must account for everyone the match says actually played."""
    if not isinstance(rows, list) or not rows:
        raise ValueError("本场选手数据为空")
    index = {}
    for row in rows:
        sid = row.get("steamid") if isinstance(row, dict) else None
        if not isinstance(sid, str) or not sid or sid in index:
            raise ValueError("本场选手数据含有无效或重复账号")
        index[sid] = row
    for player in participants:
        row = index.get(player["steamid"])
        if player.get("status") != "absent" and (row is None or row.get("status") == "absent"):
            raise ValueError("本场选手数据缺少参赛账号")
    return index


def validated_manifest(manifest, match_id):
    """Accept legacy manifests without a source section. A present section must identify the match."""
    if not isinstance(manifest, dict) or manifest.get("status") != "complete":
        raise ValueError("解析清单无效或尚未完成")
    if "source" in manifest:
        source = manifest["source"]
        if not isinstance(source, dict) or not match_id or source.get("demo_sha256") != match_id:
            raise ValueError("解析来源与比赛不一致")
    status = manifest.get("validation_status")
    if status not in ("differences", "no_unexplained_differences"):
        raise ValueError("解析校验状态无效")
    return status == "no_unexplained_differences"


def assist_candidate(event, sid):
    """A controlled BOT may finish damage dealt by the controller's earlier human life."""
    same_controller = sid == event.get("attacker_steamid")
    return (event.get("assister_steamid") == sid
            and sid not in (None, "0", event.get("user_steamid"))
            and (not same_controller or bool(event.get("assister_bot_takeover")))
            and event.get("assister_team_num") in (2, 3)
            and event.get("user_team_num") in (2, 3)
            and event["assister_team_num"] != event["user_team_num"])


def credited_assist(event, sid):
    if not assist_candidate(event, sid) or not score_credit(event, "assister"):
        return False
    if sid == event.get("attacker_steamid"):
        # The candidate alone is insufficient: require the actual assist counter increase.
        return (event.get("bot_score_credit") or {}).get("assister") is True
    return True


def score_credit(event, role):
    """A verified controller counter decides BOT-life credit; ordinary events retain their semantics."""
    value = (event.get("bot_score_credit") or {}).get(role)
    return value if isinstance(value, bool) else True


def enemy_event(event):
    """Identify opponents by event sides and actors, including verified anonymous pawns."""
    return (event.get("attacker_team_num") in (2, 3)
            and event.get("user_team_num") == 5 - event["attacker_team_num"]
            and all(event.get(role + "_steamid") not in (None, "0") or event.get(role + "_bot_entity")
                    for role in ("attacker", "user"))
            and actor_life_key(event, "attacker") != actor_life_key(event, "user"))


def build_rounds(events):
    announcements = events["round_announce_match_start"]
    panels = events["cs_win_panel_match"]
    if len(announcements) != 1 or len(panels) != 1:
        raise ValidationError("需要完整且唯一的正式比赛起止标记；截断或多次重开暂需人工确认")
    first_live, match_end = announcements[0]["tick"], panels[0]["tick"]
    starts = sorted(events["round_start"], key=lambda r: r["tick"])
    ends = [r for r in events["round_end"] if first_live <= r["tick"] <= match_end and r.get("is_warmup_period") is False]
    result = []
    for end in sorted(ends, key=lambda r: r["tick"]):
        previous = [s for s in starts if s["tick"] <= end["tick"]]
        if not previous:
            raise ValidationError("回合缺少起点")
        start = previous[-1]
        freezes = [e for e in events["round_freeze_end"] if max(start["tick"], first_live) <= e["tick"] <= end["tick"]]
        if len(freezes) != 1 or start.get("is_warmup_period") is not False:
            raise ValidationError("回合冻结时间或热身状态不明确")
        number = len(result) + 1
        if start.get("total_rounds_played") != number - 1 or end.get("total_rounds_played") != number:
            raise ValidationError("正式回合计数不连续，可能有重开、回滚或截断；不自动猜测")
        if end["winner"] not in ("T", "CT"):
            raise ValidationError("回合胜方不明确")
        following = [s["tick"] for s in starts if s["tick"] > end["tick"]]
        stop = min(following[0] if following else match_end + 1, match_end + 1)
        result.append({"round": number, "start_tick": start["tick"], "freeze_end_tick": freezes[0]["tick"],
                       "end_tick": end["tick"], "stop_tick_exclusive": stop,
                       "winner": end["winner"], "reason": end["reason"]})
    if not result or result[0]["freeze_end_tick"] != first_live:
        raise ValidationError("无法确认比赛首回合")
    return result


def index_snapshots(snapshots):
    by_tick = {}
    for row in snapshots:
        sid = row.get("steamid")
        if sid is None or sid == "0" or row.get("team_num") not in (2, 3):
            continue
        sid = steamid(sid)
        if sid in by_tick.setdefault(row["tick"], {}):
            raise ValidationError("快照中有重复 SteamID")
        by_tick[row["tick"]][sid] = row
    return by_tick


def discover_roster(known, rounds, snapshots, demo_hash):
    """本场名单 = 分析名单命中的队伍全部成员；名单外队友照常提取，但不做 AI 分析。"""
    known = [steamid(sid) for sid in known]
    if not known:
        raise ValidationError("需要提供分析名单 SteamID")
    first = snapshots.get(rounds[0]["freeze_end_tick"], {})
    present = [sid for sid in known if sid in first]
    if not present:
        raise ValidationError("本场没有分析名单内的玩家，无法提取")
    counts = {}
    for sid in present:
        team = first[sid]["team_num"]
        counts[team] = counts.get(team, 0) + 1
    # 名单玩家分属两边时取命中更多的一边，保证本场只有一个目标队伍。
    side = max(sorted(counts), key=lambda team: counts[team])
    selected = sorted(sid for sid, row in first.items() if row["team_num"] == side)
    if not selected:
        raise ValidationError("目标队伍没有可提取的玩家")
    return {"schema_version": 3, "known_steamids": known, "source_demo_sha256": demo_hash,
            "team_num": side, "analyzed_steamids": [sid for sid in selected if sid in known],
            "players": [{"steamid": sid, "name": first[sid]["name"].strip(), "demo_name": first[sid]["name"],
                         "tracked": sid in known} for sid in selected]}


def validate_roster(roster, known=None):
    try:
        ids = [steamid(p["steamid"]) for p in roster["players"]]
    except (KeyError, TypeError) as exc:
        raise ValidationError("本场名单结构无效") from exc
    if not ids or len(set(ids)) != len(ids):
        raise ValidationError("本场名单为空或存在重复 SteamID")
    if known is not None:
        analyzed = {p["steamid"] for p in roster["players"] if p.get("tracked")}
        if not analyzed:
            raise ValidationError("本场名单没有分析名单内的玩家")
        if not analyzed <= set(known):
            raise ValidationError("分析名单标记与名单 CSV 不一致")
    return set(ids)


def annotate(events, rounds, times):
    starts = [r["start_tick"] for r in rounds]
    result = {}
    for name, rows in events.items():
        output = []
        for source in rows:
            e = dict(source)
            index = bisect_right(starts, e["tick"]) - 1
            r = rounds[index] if index >= 0 else None
            valid = r is not None and r["freeze_end_tick"] <= e["tick"] < r["stop_tick_exclusive"] and e.get("is_warmup_period") is False
            # Disconnects can cause scored suicides before freeze_end, including round 1.
            freeze_death = (name == "player_death" and r is not None
                            and r["start_tick"] <= e["tick"] < r["freeze_end_tick"]
                            and e.get("is_warmup_period") is False)
            valid = valid or freeze_death
            e["pre_live"] = freeze_death
            e["analysis_round"] = r["round"] if valid else None
            e["post_round"] = bool(valid and e["tick"] > r["end_tick"])
            e["game_time_seconds"] = times.get(e["tick"])
            base = times.get(r["freeze_end_tick"]) if valid else None
            e["round_elapsed_seconds"] = (e["game_time_seconds"] - base) if base is not None and e["game_time_seconds"] is not None else None
            output.append(e)
        result[name] = output
    return result


def reconcile_freeze_deaths(rounds, events, snapshots, roster):
    """Reconnects can restore pre-disconnect scores during freeze; retain both facts."""
    ids = validate_roster(roster)
    grouped = {}
    for event in events["player_death"]:
        sid = event.get("user_steamid")
        if event.get("pre_live") and sid in ids:
            grouped.setdefault((event["analysis_round"], sid), []).append(event)
    by_round = {r["round"]: r for r in rounds}
    for (number, sid), deaths in grouped.items():
        r = by_round[number]
        before = snapshots.get(r["start_tick"], {}).get(sid, {}).get("deaths_total")
        after = snapshots.get(r["freeze_end_tick"], {}).get(sid, {}).get("deaths_total")
        if (before is None or after is None or after - before not in (0, len(deaths))
                or any(e.get("attacker_steamid") != sid for e in deaths)):
            raise ValidationError(f"回合 {number} 冻结阶段死亡计分无法唯一核实")
        retained = after - before == len(deaths)
        for event in deaths:
            event["freeze_death_check"] = {"start_tick": r["start_tick"], "start_deaths": before,
                                           "freeze_end_tick": r["freeze_end_tick"], "freeze_end_deaths": after,
                                           "status": "counted" if retained else "not_retained_on_scoreboard"}
            if not retained:
                event["analysis_round"] = None


def reconcile_bot_takeovers(events, states, roster):
    """Verify life transitions; never infer a respawn from increasing HP."""
    validate_roster(roster)
    indexed = {(s["tick"], s["steamid"]): s for s in states}
    seen = {}
    for rows in events.values():
        for row in rows:
            for role in ("user", "attacker", "assister"):
                row.setdefault(role + "_bot_takeover", None)
            row.setdefault("bot_score_credit", None)
            row.setdefault("bot_score_evidence", None)
    for event in sorted(events.get("bot_takeover", []), key=lambda e: e['tick']):
        n, tick, sid = event["analysis_round"], event["tick"], event.get("user_steamid")
        if n is None:
            continue
        before, after = (indexed.get((t, sid), {}) for t in (tick - 1, tick))
        hp = after.get("CCSPlayerController.m_iPawnHealth")
        pawn, original = (after.get("CCSPlayerController." + key) for key in ("m_hPawn", "m_hPlayerPawn"))
        prior_death = any(e["analysis_round"] == n and e.get("user_steamid") == sid
                          and seen.get((n, sid), -1) < e["tick"] < tick
                          for e in events["player_death"])
        ambiguous = any(e["analysis_round"] == n and e["tick"] == tick
                        and sid in (e.get("user_steamid"), e.get("attacker_steamid"))
                        for name in ("player_hurt", "player_death") for e in events[name])
        team = after.get("CCSPlayerController.m_iTeamNum", after.get("team_num"))
        inactive_original = (before.get("team_num") not in (2, 3)
            and after.get("team_num") not in (2, 3)
            and before.get("CCSPlayerController.m_iPawnHealth") == 0
            and before.get("CCSPlayerController.m_iTeamNum") == team and team in (2, 3))
        ordinary_original = before.get("health") == after.get("health") == 0
        valid = (sid and (prior_death or inactive_original) and not ambiguous
                 and (before.get("is_controlling_bot") is False
                      or ((n, sid) in seen and before.get("is_controlling_bot") is True
                          and before.get("CCSPlayerController.m_iPawnHealth") == 0))
                 and after.get("is_controlling_bot") is True
                 and (ordinary_original or inactive_original)
                 and before.get("CCSPlayerController.m_hPlayerPawn") == original
                 and before.get("CCSPlayerController.m_hPawn") is not None
                 and before.get("CCSPlayerController.m_hPawn") != pawn
                 and isinstance(pawn, int) and isinstance(original, int)
                 and (pawn & 0x3FFF) != 0x3FFF and pawn != original
                 and isinstance(hp, (int, float)) and 0 < hp <= 100 and hp == int(hp)
                 and ((ordinary_original and after.get("team_num") == before.get("team_num")
                       == event.get("user_team_num") and event.get("user_team_num") in (2, 3))
                      or (inactive_original and event.get("user_team_num") not in (2, 3))))
        if not valid:
            raise ValidationError(f"回合 {n} tick {tick} BOT 接管证据不完整或时序不明确，拒绝猜测血量")
        seen[n, sid] = tick
        evidence = {"tick": tick, "botid": event.get("botid"), "health": int(hp),
                    "pawn_handle": pawn, "original_pawn_handle": original, "team_num": team,
                    "prior_life": "inactive_original_pawn" if inactive_original else "verified_death",
                    "source": "bot_takeover + controller snapshots at tick-1/tick"}
        event["health_check"] = evidence
        if inactive_original:
            event["user_reported_team_num"] = event.get("user_team_num")
            event["user_team_num"] = team
        # Life markers prevent a later BOT kill from being matched to the human's earlier life.
        # Attach evidence to interacting events so it survives the target-team retention filter.
        for rows in events.values():
            for row in rows:
                if row["analysis_round"] != n or row["tick"] <= tick:
                    continue
                for role in ("user", "attacker", "assister"):
                    if row.get(role + "_steamid") == sid:
                        row[role + "_bot_takeover"] = evidence
                        if row.get(role + "_team_num") not in (2, 3):
                            row[role + "_reported_team_num"] = row.get(role + "_team_num")
                            row[role + "_team_num"] = team
                        elif row[role + "_team_num"] != team:
                            raise ValidationError(f"回合 {n} BOT 控制器与事件阵营冲突")


def reconcile_takeover_presence(rounds, events, snapshot_rows, snapshots):
    """A verified later takeover can prove a connected controller's otherwise missing round row."""
    freezes = {r["round"]: r["freeze_end_tick"] for r in rounds}
    for row in snapshot_rows:
        row.setdefault("controller_presence", None)
    raw = {(row["tick"], row.get("steamid")): row for row in snapshot_rows}
    for event in events.get("bot_takeover", []):
        proof = event.get("health_check") or {}
        if proof.get("prior_life") != "inactive_original_pawn":
            continue
        n, sid = event["analysis_round"], event["user_steamid"]
        tick = freezes[n]
        if sid in snapshots.get(tick, {}):
            continue
        row = raw.get((tick, sid), {})
        if not (row.get("CCSPlayerController.m_iTeamNum") == proof["team_num"]
                and row.get("CCSPlayerController.m_iPawnHealth") == 0
                and row.get("is_controlling_bot") is False and row.get("team_num") not in (2, 3)):
            raise ValidationError(f"回合 {n} BOT 接管者缺少回合开始的控制器证据")
        row["controller_presence"] = {"source": "freeze controller + verified later bot_takeover",
            "reported_team_num": row.get("team_num"), "reported_health": row.get("health"),
            "controller_health": 0, "team_num": proof["team_num"], "takeover_tick": event["tick"]}
        row.update(team_num=proof["team_num"], health=0, is_alive=False)
        snapshots.setdefault(tick, {})[sid] = row


def reconcile_bot_scoreboard(events, states, roster):
    """Verify personal K/D/A credit for each controlled-life event, including simultaneous groups."""
    ids = validate_roster(roster)
    indexed = {(s['tick'], s['steamid']): s for s in states}
    groups = defaultdict(list)
    for event in events.get('player_death', []):
        for role, field in (('user', 'deaths_total'), ('attacker', 'kills_total'), ('assister', 'assists_total')):
            sid = event.get(role + '_steamid')
            if sid not in ids or not event.get(role + '_bot_takeover'):
                continue
            enemy = (event.get('attacker_team_num') in (2, 3) and event.get('user_team_num') in (2, 3)
                     and event['attacker_team_num'] != event['user_team_num'] and sid != event.get('user_steamid'))
            eligible = role == 'user' or (enemy if role == 'attacker' else assist_candidate(event, sid))
            event['bot_score_credit'] = event.get('bot_score_credit') or dict.fromkeys(('user', 'attacker', 'assister'))
            if eligible:
                groups[event['tick'], sid, field, role].append(event)
            else:
                event['bot_score_credit'][role] = False
    for (tick, sid, field, role), group in groups.items():
        before, after = (indexed.get((t, sid), {}).get(field) for t in (tick - 1, tick))
        if (not isinstance(before, int) or not isinstance(after, int) or before < 0
                or after - before not in (0, len(group))):
            raise ValidationError(f'tick {tick} BOT 个人计分归属证据不完整或冲突，拒绝猜测')
        for event in group:
            event['bot_score_credit'][role] = after > before
            event['bot_score_evidence'] = event.get('bot_score_evidence') or dict.fromkeys(('user', 'attacker', 'assister'))
            event['bot_score_evidence'][role] = {'field':field, 'before':before, 'after':after,
                                                'group_events':len(group), 'tick':tick,
                                                'source':'controller scoreboard at tick-1/tick'}


def reconcile_roster(known, rounds, snapshot_rows, snapshots, events, takeover_states, demo_hash):
    """Resolve verified first-round controller presence before freezing who belongs to the team."""
    if any(e.get("analysis_round") is not None for e in events.get("bot_takeover", [])):
        # Life verification only needs a valid seed, not a prematurely selected team.
        reconcile_bot_takeovers(events, takeover_states, {"players": [{"steamid": sid} for sid in known]})
        reconcile_takeover_presence(rounds, events, snapshot_rows, snapshots)
    roster = discover_roster(known, rounds, snapshots, demo_hash)
    validate_roster(roster, known)
    reconcile_freeze_deaths(rounds, events, snapshots, roster)
    return roster


def actor_life_key(event, role):
    """Keep anonymous BOTs and distinct pawn lives apart without inventing SteamIDs."""
    sid = event.get(role + "_steamid")
    native = event.get(role + "_bot_entity")
    if native:
        return ("native_bot", native["entity_id"], native["entity_serial"], native["pawn_handle"])
    controlled = event.get(role + "_bot_takeover")
    if controlled:
        return (sid, controlled.get("pawn_handle"), controlled.get("tick"))
    return sid


def first_death_ticks(deaths):
    """First observed death of each life in each live round."""
    result = {}
    for event in deaths:
        n = event.get("analysis_round")
        if n is not None and not event.get("pre_live") and not event.get("post_round"):
            key = n, actor_life_key(event, "user")
            result[key] = min(event["tick"], result.get(key, event["tick"]))
    return result


def reconcile_native_bot_entities(events, states):
    """Verify anonymous actors using original pawn references and two actual entity snapshots."""
    indexed = {}
    for state in states:
        key = (state["tick"], state.get("entity_id"))
        if key in indexed:
            raise ValidationError("匿名 BOT 实体快照重复，拒绝合并不同生命")
        indexed[key] = state
    for rows in events.values():
        for event in rows:
            for role in ("user", "attacker", "assister"):
                event.setdefault(role + "_bot_entity", None)
                sid = event.get(role + "_steamid")
                entity = event.get(role + "_entity_id")
                if event.get("analysis_round") is None or sid not in (None, "0") or entity is None:
                    continue
                tick = event["tick"]
                before, after = (indexed.get((t, entity), {}) for t in (tick - 1, tick))
                serial = event.get(role + "_entity_serial")
                pawn = after.get("CCSPlayerController.m_hPlayerPawn")
                raw_key = "userid" if role == "user" else role
                raw_pawn = event.get(raw_key + "_pawn")
                hp0, hp1 = before.get("health"), after.get("health")
                team = after.get("team_num")
                valid = (isinstance(entity, int) and entity >= 0 and isinstance(serial, int)
                    and before.get("steamid") == after.get("steamid") == "0"
                    and before.get("entity_serial") == after.get("entity_serial") == serial
                    and isinstance(pawn, int) and pawn == before.get("CCSPlayerController.m_hPlayerPawn")
                    and pawn & 0x3FFF == entity and entity != 0x3FFF
                    and isinstance(raw_pawn, int) and raw_pawn & 0x3FFF == entity
                    and before.get("team_num") == team and team in (2, 3)
                    and all(isinstance(hp, (int, float)) and not isinstance(hp, bool)
                            and math.isfinite(hp) and 0 <= hp <= 100 and hp == int(hp) for hp in (hp0, hp1)))
                if not valid:
                    raise ValidationError(f"回合 {event['analysis_round']} tick {tick} 匿名 BOT 缺少唯一实体/生命/血量证据")
                reported = event.get(role + "_team_num")
                if reported in (2, 3) and reported != team:
                    raise ValidationError("匿名 BOT 事件与实体阵营冲突")
                event[role + "_bot_entity"] = {"entity_id": entity, "entity_serial": serial,
                    "pawn_handle": pawn, "raw_userid": event.get(raw_key), "raw_pawn": raw_pawn,
                    "tick": tick, "before_tick": tick - 1, "health_before": int(hp0), "health_after": int(hp1),
                    "team_num": team, "source": "raw event pawn + BOT entity snapshots at tick-1/tick"}
                if reported != team:
                    event[role + "_reported_team_num"] = reported
                    event[role + "_team_num"] = team


    groups = defaultdict(list)
    for name in ("player_hurt", "player_death"):
        for event in events.get(name, []):
            if event.get("user_bot_entity"):
                groups[event["tick"], actor_life_key(event, "user")].append((name, event))
    for group in groups.values():
        hurts = [event for name, event in group if name == "player_hurt"]
        deaths = any(name == "player_death" for name, event in group)
        expected = 0 if deaths else max(hurts, key=lambda e: e["event_index"])["health"]
        if group[0][1]["user_bot_entity"]["health_after"] != expected:
            raise ValidationError("匿名 BOT 同一记录时刻的伤害/死亡与实体血量冲突")


def calculate(rounds, events, snapshots, roster):
    ids = validate_roster(roster)
    rows = {}
    for r in rounds:
        for sid, state in snapshots.get(r["freeze_end_tick"], {}).items():
            # 全场每名玩家都建行：RWS 的"胜方 100 分按有效敌伤分配"依赖全队伤害分母，
            # 名单只命中部分队友时也必须算上其他人；输出只保留名单玩家的统计。
            rows[r["round"], sid] = {"round": r["round"], "steamid": sid, "name": state["name"].strip(),
                "side": "T" if state["team_num"] == 2 else "CT", "k": 0, "d": 0, "a": 0,
                "live_k": 0, "live_d": 0, "live_a": 0,
                "damage": 0, "live_damage": 0, "post_round_damage": 0, "team_damage": 0,
                "teamkills": 0, "unclassified_kills": 0, "suicides": 0, "flash_assists": 0, "live_flash_assists": 0, "opening_kills": 0, "opening_deaths": 0}
    warnings = []
    for name in ("player_death", "player_hurt"):
        for e in events[name]:
            if e["analysis_round"] is not None:
                for key in ("attacker_steamid", "user_steamid", "assister_steamid"):
                    if e.get(key) in ids and (e["analysis_round"], e[key]) not in rows:
                        raise ValidationError("名单玩家在回合中途加入，当前分母算法不支持；需人工核对")

    health = {(r["round"], sid): state["health"] for r in rounds
              for sid, state in snapshots.get(r["freeze_end_tick"], {}).items()}
    takeovers = [e for e in events.get("bot_takeover", []) if e["analysis_round"] is not None]
    health_events = [(0, e) for e in takeovers] + [(1, e) for e in events['player_hurt']]
    health_events += [(2, e) for e in events['player_death'] if not e.get('pre_live')]
    # A death explicitly ends the life even when there is no hurt event (world/disconnect).
    # Apply same-tick hurts before closing that life; takeover/death ambiguity is rejected above.
    native_ticks = {}
    for kind, e in sorted(health_events, key=lambda pair: (pair[1]['tick'], pair[0], pair[1]['event_index'])):
        n = e["analysis_round"]
        if n is None:
            continue
        victim, attacker = e.get("user_steamid"), e.get("attacker_steamid")
        native = e.get("user_bot_entity")
        key = (n, actor_life_key(e, "user") if native else victim)
        if native and native_ticks.get(key) != e["tick"]:
            if key in health and health[key] != native["health_before"]:
                raise ValidationError(f"回合 {n} 匿名 BOT 跨事件血量不连续")
            health[key] = native["health_before"]
            native_ticks[key] = e["tick"]
        if kind == 2:
            health[key] = 0
            continue
        if e.get("event") == "bot_takeover":
            checked = e.get("health_check") or {}
            inactive = checked.get("prior_life") == "inactive_original_pawn"
            if not checked or (health.get(key) != 0 and not (inactive and health.get(key) is None)):
                raise ValidationError("BOT 接管缺少已核实的死亡与新生命血量")
            health[key] = e["health_check"]["health"]
            warnings.append(f"回合 {n} 存在 BOT 接管，血量按独立生命核对；个人击杀、死亡、助攻按计分板核实归属，存活与残局不推断")
            continue
        if key not in health or health[key] is None:
            raise ValidationError("伤害事件缺少受害者初始血量，拒绝猜测有效伤害")
        before, after, raw = health[key], e["health"], e["dmg_health"]
        if after < 0 or after > before or raw < 0 or (after > 0 and before - after - raw not in (0, 1)) or (after == 0 and raw < before - 1):
            raise ValidationError(f"回合 {n} tick {e['tick']} 血量不连续，需排查重生、缺失事件或治疗")
        effective = min(raw, before)
        health[key] = after
        e["health_before"] = before
        e["health_delta"] = before - after
        e["effective_damage"] = effective
        e["overkill_damage"] = raw - effective
        enemy = enemy_event(e)
        e["enemy_damage"] = effective if enemy else 0
        row = rows.get((n, attacker))
        if row is None:
            continue
        if enemy:
            row["damage"] += effective
            row["post_round_damage" if e["post_round"] else "live_damage"] += effective
        elif attacker != victim and e.get("attacker_team_num") in (2, 3) and e["attacker_team_num"] == e.get("user_team_num"):
            row["team_damage"] += effective

    opening = {}
    for e in sorted(events["player_death"], key=lambda x: (x["tick"], x["event_index"])):
        n = e["analysis_round"]
        if n is None:
            continue
        attacker, victim, assister = (e.get(k) for k in ("attacker_steamid", "user_steamid", "assister_steamid"))
        a, v, assist = (rows.get((n, sid)) for sid in (attacker, victim, assister))
        live = not e["post_round"] and not e.get("pre_live")
        if v is not None and score_credit(e, 'user'):
            v["d"] += 1
            v["live_d"] += int(live)
        if assist is not None and credited_assist(e, assister):
            assist["a"] += 1
            assist["live_a"] += int(live)
            if e.get("assistedflash"):
                assist["flash_assists"] += 1
                assist["live_flash_assists"] += int(live)
        enemy = enemy_event(e)
        if enemy:
            if a is not None and score_credit(e, 'attacker'):
                a["k"] += 1
                a["live_k"] += int(live)
            if live:
                opening.setdefault(n, []).append(e)
        elif a is not None:
            if attacker == victim:
                a["suicides"] += 1
            elif e.get("attacker_team_num") in (2, 3) and e["attacker_team_num"] == e.get("user_team_num"):
                a["teamkills"] += 1
            else:
                a["unclassified_kills"] += 1
    for n, deaths in opening.items():
        first = deaths[0]
        if sum(d["tick"] == first["tick"] for d in deaths) > 1:
            warnings.append(f"回合 {n} 首杀候选同 tick，未推断 subtick 顺序，首杀首死不计入")
            continue
        for key, metric in (("attacker_steamid", "opening_kills"), ("user_steamid", "opening_deaths")):
            row = rows.get((n, first[key]))
            if row is not None and score_credit(first, key.removesuffix('_steamid')):
                row[metric] += 1
    output = []
    metrics = ("k", "d", "a", "live_k", "live_d", "live_a", "live_flash_assists", "unclassified_kills", "damage", "live_damage", "post_round_damage", "team_damage", "teamkills", "suicides", "flash_assists", "opening_kills", "opening_deaths")
    for player in roster["players"]:
        personal = [r for (_, sid), r in rows.items() if sid == player["steamid"]]
        item = {"steamid": player["steamid"], "name": personal[-1]["name"] if personal else player["name"],
                "demo_names": sorted({r["name"] for r in personal}), "status": "present" if personal else "absent",
                "tracked": bool(player.get("tracked", True)),
                "rounds_played": len(personal), **{k: sum(r[k] for r in personal) for k in metrics}}
        item["adr"] = item["damage"] / len(personal) if personal else None
        item["live_adr"] = item["live_damage"] / len(personal) if personal else None
        output.append(item)
    return output, list(rows.values()), warnings


def compare(players, reference):
    output, matched = [], set()
    for ref in reference:
        candidates = [p for p in players if p["status"] == "present" and
                      (p["steamid"] == ref["steamid"] if "steamid" in ref else ref["name"] in p["demo_names"])]
        if len(candidates) != 1:
            raise ValidationError(f"参考昵称 {ref['name']!r} 无法唯一对应名单玩家，请补充 CSV 的 steamid 列")
        player = candidates[0]
        if player["steamid"] in matched:
            raise ValidationError("同一玩家匹配了多行参考战绩")
        matched.add(player["steamid"])
        checks = {}
        for metric in ("k", "d", "a", "adr"):
            actual, expected = player[metric], ref[metric]
            status = "exact" if actual == expected else "mismatch"
            if metric == "adr" and status != "exact" and float(expected).is_integer() and math.floor(actual) == expected:
                status = "integer_floor_consistent"
            checks[metric] = {"actual": actual, "reference": expected, "difference": actual - expected, "status": status}
        checks["rating"] = {"actual": None, "reference": ref["rating"], "status": "reference_only"}
        output.append({"steamid": player["steamid"], "name": player["name"], "metrics": checks})
    return {"players": output, "unreferenced_players": [p["steamid"] for p in players if p["status"] == "present" and p["steamid"] not in matched],
            "status_counts": dict(Counter(c["status"] for p in output for c in p["metrics"].values()))}
