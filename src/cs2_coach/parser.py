"""Thin demoparser2 adapter; analysis rules live outside the decoder."""

import json
from demoparser2 import DemoParser

from .inputs import ValidationError

CONTEXT = ["is_warmup_period", "total_rounds_played", "game_phase"]
EVENTS = [
    "round_start", "round_end", "round_freeze_end", "round_announce_match_start",
    "round_officially_ended", "cs_win_panel_match", "player_death", "player_hurt",
    "player_spawn", "player_disconnect", "bot_takeover", "weapon_fire", "bomb_planted", "bomb_defused", "bomb_exploded",
    "flashbang_detonate", "player_blind", "hegrenade_detonate", "smokegrenade_detonate",
    "smokegrenade_expired", "inferno_startburn", "inferno_expire", "decoy_detonate",
]


def records(frame):
    # Convert integer SteamIDs before JSON serialization, never through floats.
    if isinstance(frame, list):
        return frame
    for column in frame.columns:
        if column == "steamid" or column.endswith("_steamid"):
            frame[column] = frame[column].map(lambda v: str(v) if v is not None and str(v) != "nan" else None)
    rows = json.loads(frame.to_json(orient="records", force_ascii=False))
    # Nullable pandas event columns promote small entity integers to floats.
    # These are <=32-bit entity fields, never SteamIDs; preserve their exact integer type.
    for row in rows:
        for key, value in row.items():
            if (key in ("entity_id", "entity_serial") or key.endswith(("_entity_id", "_entity_serial"))):
                if isinstance(value, float) and value.is_integer():
                    row[key] = int(value)
    return rows


class Decoder:
    def __init__(self, path):
        self.parser = DemoParser(str(path))

    def events(self):
        available = set(self.parser.list_game_events()) | {"round_start", "round_end"}
        self.available_events = available
        names = [name for name in EVENTS if name in available]
        parsed = self.parser.parse_events(names, player=["team_num", "entity_id", "entity_serial"], other=CONTEXT)
        result = {name: records(frame) for name, frame in parsed}
        for name in EVENTS:
            result.setdefault(name, [])
        for name, rows in result.items():
            for index, row in enumerate(rows):
                row["event"] = name
                row["event_index"] = index
        if not result["player_death"] or not result["player_hurt"]:
            raise ValidationError("缺少核心击杀或伤害事件，无法校验")
        return result

    def death_active_weapons(self, deaths, ids):
        """Read the pre-death active item in the event's victim snapshot.

        This is deliberately a separate read: do not archive extra item fields for opponents
        or guess from the weapon that killed the victim, freeze inventory or a stale shot.
        """
        from .weapon_usage import death_key, match_death_states

        if not any(event.get("user_steamid") in ids and death_key(event) for event in deaths):
            return {}
        properties = ["active_weapon_name", "health", "is_alive", "is_controlling_bot",
                      "entity_id", "entity_serial"]
        try:
            rows = records(self.parser.parse_event("player_death", player=properties))
        except (ValueError, RuntimeError, KeyError):
            return {}  # Evidence unavailable: the weapon metric abstains; score remains usable.
        return match_death_states(deaths, rows, ids)

    def snapshots(self, ticks):
        properties = CONTEXT + ["team_num", "health", "is_connected", "game_time",
                                "kills_total", "deaths_total", "assists_total",
                                "damage_total", "team_rounds_total", "is_alive", "balance",
                                "current_equip_value", "round_start_equip_value", "armor_value",
                                "has_helmet", "has_defuser", "inventory", "is_controlling_bot",
                                "CCSPlayerController.m_iTeamNum", "CCSPlayerController.m_iPawnHealth"]
        return records(self.parser.parse_ticks(properties, ticks=sorted(set(ticks))))

    def takeover_states(self, takeovers):
        # health follows m_hPlayerPawn (the dead human body), not the controlled BOT.
        # The controller's replicated pawn health establishes the new life's baseline.
        if not takeovers:
            return []
        properties = ["health", "team_num", "is_controlling_bot", "CCSPlayerController.m_iTeamNum",
                      "CCSPlayerController.m_iPawnHealth", "CCSPlayerController.m_hPawn",
                      "CCSPlayerController.m_hPlayerPawn"]
        return records(self.parser.parse_ticks(properties,
            ticks=sorted({t for e in takeovers for t in (e["tick"] - 1, e["tick"]) if t >= 0}),
            players=sorted({int(e["user_steamid"]) for e in takeovers if e.get("user_steamid")})))

    def native_bot_states(self, events):
        requests = [e for rows in events.values() for e in rows
                    if e.get("analysis_round") is not None and any(
                        e.get(role + "_steamid") in (None, "0") and e.get(role + "_entity_id") is not None
                        for role in ("user", "attacker", "assister"))]
        if not requests:
            return []
        properties = ["entity_id", "entity_serial", "health", "team_num", "CCSPlayerController.m_hPlayerPawn"]
        return records(self.parser.parse_ticks(properties, players=[0],
            ticks=sorted({tick for e in requests for tick in (e["tick"] - 1, e["tick"]) if tick >= 0})))

    def times(self, ticks):
        rows = records(self.parser.parse_ticks(["game_time"], ticks=sorted(set(ticks))))
        return {row["tick"]: row["game_time"] for row in rows}

    def bot_score_states(self, events, ids):
        requests = [(e['tick'], e[role + '_steamid']) for e in events.get('player_death', [])
                    for role in ('user', 'attacker', 'assister')
                    if e.get(role + '_steamid') in ids and e.get(role + '_bot_takeover')]
        if not requests:
            return []
        return records(self.parser.parse_ticks(['kills_total', 'deaths_total', 'assists_total'],
            ticks=sorted({t for tick, _ in requests for t in (tick - 1, tick)}),
            players=sorted({int(sid) for _, sid in requests})))

    def spotted_masks(self, requests):
        """读取“谁看到了这名玩家”的 spotted 掩码（掩码里是看到该玩家的 SteamID 列表）。

        requests: {steamid: {tick, …}}；返回逐 tick 的掩码行，携带 game_time 便于按秒换算。
        """
        from .weapons import SPOTTED_PROP

        ticks = sorted({tick for values in requests.values() for tick in values})
        if not ticks:
            return []
        players = [int(steamid) for steamid in sorted(requests)]
        return records(self.parser.parse_ticks([SPOTTED_PROP, "game_time"], players=players, ticks=ticks))

    def positions(self, requests):
        """读取指定 tick 上这些玩家的世界坐标与站位名（地图热点用）。

        requests: {steamid: {tick, …}}；只读击杀/死亡那几帧，成本极低。
        """
        from .heatmap import PLACE_PROP

        ticks = sorted({tick for values in requests.values() for tick in values})
        if not ticks:
            return []
        players = [int(steamid) for steamid in sorted(requests)]
        return records(self.parser.parse_ticks(["X", "Y", "Z", PLACE_PROP], players=players, ticks=ticks))

    def movement(self, players, ticks):
        """按给定 tick 读这些玩家的位置与朝向（道具影响判定用，含对手，只用于当时的计算）。"""
        if not ticks:
            return []
        return records(self.parser.parse_ticks(["X", "Y", "Z", "yaw", "is_alive", "team_num"],
                                               players=[int(sid) for sid in sorted(players)], ticks=sorted(set(ticks))))

    def grenades(self, steamids):
        """名单内玩家投出的道具逐 tick 位置；手持雷与烟雾散开后的烟体行先剔掉。"""
        frame = self.parser.parse_grenades()
        frame = frame[frame["grenade_type"].str.endswith("Projectile")]
        frame = frame[frame["steamid"].isin([int(sid) for sid in sorted(set(steamids))])]
        return records(frame)

    def shooting_states(self, shot_ticks, ids):
        """Read contiguous local windows; derive speed from positions and actual time."""
        from math import ceil
        from statistics import median

        if not shot_ticks:
            return [], {"status": "no_shots", "tick_interval_seconds": None}
        probes = sorted(set(shot_ticks))[:64]
        times = self.times({t + offset for t in probes for offset in (-1, 0) if t + offset >= 0})
        intervals = [times[t] - times[t - 1] for t in probes if times.get(t) is not None and times.get(t - 1) is not None
                     and 0 < times[t] - times[t - 1] <= 0.1]
        if not intervals:
            return [], {"status": "missing_timebase", "tick_interval_seconds": None}
        interval = median(intervals)
        lookback = ceil(0.25 / interval) + 2
        ticks = {t - offset for t in shot_ticks for offset in range(lookback + 1) if t - offset >= 0}
        props = ["X", "Y", "Z", "game_time", "is_airborne", "duck_amount", "is_scoped", "pitch", "yaw"]
        rows = records(self.parser.parse_ticks(props, players=[int(sid) for sid in sorted(ids)], ticks=sorted(ticks)))
        return rows, {"status": "available", "tick_interval_seconds": interval,
                      "speed_source": "Adjacent tick XY displacement / game_time difference; tick-resolution proxy."}
