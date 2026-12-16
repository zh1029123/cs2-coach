import json
import os
from importlib.metadata import version
from pathlib import Path

import pytest

from cs2_coach.analysis import build_rounds
from cs2_coach.inputs import prepare_demo, sha256
from cs2_coach.parser import Decoder


def test_vendored_parser_version_and_checksum():
    vendor = Path(__file__).resolve().parents[1] / "vendor/demoparser2"
    metadata = json.loads((vendor / "provenance.json").read_text())
    assert version("demoparser2") == metadata["version"]
    assert sha256(vendor / metadata["wheel"]) == metadata["sha256"]


def test_large_player_entity_ids_keep_ten_distinct_players(request, tmp_path):
    source = request.config.getoption("--compat-demo")
    if not source:
        pytest.skip("Supply --compat-demo with a private high-entity-ID regression fixture")
    demo, _ = prepare_demo(source, tmp_path)
    decoder = Decoder(demo)
    rounds = build_rounds(decoder.events())
    frame = decoder.parser.parse_ticks(
        ["entity_id", "health", "team_num", "CCSPlayerController.m_hPlayerPawn", "CCSPlayerController.m_iTeamNum"],
        ticks=[rounds[0]["freeze_end_tick"]])
    assert len(frame) == frame.steamid.nunique() == frame.entity_id.nunique() == 10
    assert (frame.entity_id > 2047).any(), "Fixture must exercise the old truncation bug"
    assert frame.health.notna().all()
    assert (frame.team_num == frame["CCSPlayerController.m_iTeamNum"]).all()
    assert (frame.entity_id == (frame["CCSPlayerController.m_hPlayerPawn"].astype(int) % 16384)).all()


def test_anonymous_bot_events_and_opt_in_snapshots(tmp_path):
    source = os.environ.get("CS2_COACH_BOT_COMPAT_DEMO")
    if not source:
        pytest.skip("Supply CS2_COACH_BOT_COMPAT_DEMO with a private anonymous-BOT fixture")
    demo, _ = prepare_demo(source, tmp_path)
    parser = Decoder(demo).parser
    props = ["entity_id", "entity_serial", "health", "team_num", "CCSPlayerController.m_hPlayerPawn"]
    deaths = parser.parse_event("player_death", player=props)
    anonymous = deaths[(deaths.user_steamid.astype(str) == "0") & deaths.user_entity_id.notna()]
    assert not anonymous.empty, "Fixture must include an anonymous BOT death"
    assert {"userid", "userid_pawn"} <= set(deaths.columns)
    hurt = parser.parse_event("player_hurt", player=props)
    verified = 0
    for death in anonymous.itertuples():
        entity_id = int(death.user_entity_id)
        assert entity_id == (int(death.userid_pawn) & 0x3FFF)
        states = parser.parse_ticks(props, players=[0], ticks=[death.tick - 1, death.tick])
        assert (states.steamid.astype(str) == "0").all()
        assert not states.duplicated(["tick", "entity_id"]).any()
        victim = states[states.entity_id == entity_id].set_index("tick")
        if death.tick - 1 not in victim.index or death.tick not in victim.index:
            continue
        before, after = victim.loc[death.tick - 1], victim.loc[death.tick]
        assert int(before.entity_serial) == int(after.entity_serial) == int(death.user_entity_serial)
        assert int(before["CCSPlayerController.m_hPlayerPawn"]) == int(after["CCSPlayerController.m_hPlayerPawn"])
        assert int(before["CCSPlayerController.m_hPlayerPawn"]) & 0x3FFF == entity_id
        assert before.team_num in (2, 3)
        assert after.team_num == before.team_num
        matching_hurt = hurt[(hurt.tick == death.tick) & (hurt.user_entity_id == entity_id)]
        if len(matching_hurt) == 1 and before.health > 0 and after.health == 0:
            assert matching_hurt.iloc[0].health == after.health
            assert min(matching_hurt.iloc[0].dmg_health, before.health) > 0
            ordinary = parser.parse_ticks(props, ticks=[death.tick - 1])
            assert (ordinary.steamid.astype(str) != "0").all()
            verified += 1
    assert verified, "Fixture must verify an anonymous BOT's pre-hit HP and death"
