from datetime import datetime

import pytest

from services.duels.lazer import judge
from services.duels.verifier import Expected


def test_lazer_requires_both_official_scores_and_matching_mods():
    expected = Expected(42, frozenset({101, 102}), frozenset({"NF", "HD"}), False, datetime(2026, 1, 1))
    item = {"id": 9, "room_id": 4, "beatmap_id": 42, "ruleset_id": 0,
            "details": {"started_at": "2026-01-02T00:00:00Z"}, "scores": []}
    score = {"user_id": 101, "room_id": 4, "playlist_item_id": 9, "ruleset_id": 0,
             "beatmap_id": 42, "mods": [{"acronym": "NF"}, {"acronym": "HD"}], "total_score": 900}
    item["scores"] = [score]
    assert judge(item, expected, 4).state == "incomplete"
    item["scores"].append({**score, "user_id": 102, "total_score": 800})
    result = judge(item, expected, 4)
    assert result.state == "valid" and result.winner == 101
    item["scores"][1]["mods"] = [{"acronym": "NF"}]
    assert judge(item, expected, 4).state == "invalid"
    item["scores"][1]["mods"] = [{"acronym": "NF"}, {"acronym": "HD"}]
    item["scores"][1]["playlist_item_id"] = 10
    assert judge(item, expected, 4).state == "invalid"


from sqlalchemy import select
from db.models.duel import Duel, DuelAttempt, DuelEvidence, DuelPool, DuelPoolEntry, DuelRoom, DuelRound
from services.duels import lazer, series, service, states
from services.duels.generator import SLOT_MODS
from tests.unit.test_duels_series import Clock, _ban_all, _player, _pool, _view, factory


class FakeOsu:
    def __init__(self):
        self.data = {"room": {"id": 4}, "events": [], "playlist_items": []}

    async def get_lazer_events(self, room_id, after=None, limit=100):
        assert room_id == 4
        return self.data


@pytest.mark.parametrize("in_room", [True, False])
async def test_manual_lazer_room_and_official_round(factory, in_room):
    clock = Clock()
    invited = await service.invite(factory, 1, 2, clock.op(), now=clock.now, client="lazer")
    duel_id = invited["id"]
    await service.accept(factory, duel_id, 2, clock.op(), now=clock.tick())
    pool = _pool()
    await series.pool_built(factory, duel_id, pool, "c", "f", clock.tick())
    assert "external_room" in (await _view(factory, duel_id, 1))["actions"]
    async with factory() as session:
        session.add(Duel(id="other-stable", mode="direct", state="WAITING_ROOM", rules_version="duels-v1", seed="s"))
        session.add(DuelRoom(duel_id="other-stable", room_name="stable", match_id=4, origin="bot", status="open"))
        await session.commit()
    for player in (1, 2):
        await series.external_room(factory, duel_id, player, "https://osu.ppy.sh/multiplayer/rooms/4", clock.op(), now=clock.tick())
    assert (await _view(factory, duel_id, 1))["state"] == states.WAITING_PLAYERS
    osu = FakeOsu()
    osu.data["events"] = [{"event_type": "player_joined", "user_id": 101}]
    await lazer.poll(factory, osu)
    assert (await _view(factory, duel_id, 1))["state"] == states.WAITING_PLAYERS
    osu.data["events"].append({"event_type": "player_joined", "user_id": 102})
    await lazer.poll(factory, osu)
    assert (await _view(factory, duel_id, 1))["state"] == states.PREPARING
    for player in (1, 2):
        await series.pool_ack(factory, duel_id, player, pool.manifest_hash, clock.op(), now=clock.tick())
    await _ban_all(factory, clock, duel_id)
    duel = await _view(factory, duel_id, 1)
    _, side = series.turn_side(len(duel["draft"]))
    free = [e for e in duel["pool"]["entries"] if e["slot"] != "TB" and not e["banned_by"] and not e["used"]]
    slot = free[0]["slot"]
    await series.draft(factory, duel_id, _player(duel, side), slot, clock.op(), now=clock.tick())
    async with factory() as session:
        current = await session.scalar(select(DuelRound).where(DuelRound.duel_id == duel_id))
        latest = await session.scalar(select(DuelAttempt).where(DuelAttempt.round_id == current.id))
        payload = {"duel": duel_id, "round": current.id, "attempt": latest.id}
    await lazer.handle(factory, osu, "setup_round", {"payload": payload})
    if not in_room:
        for player in (1, 2):
            await series.ready(factory, duel_id, player, clock.op(), now=clock.tick())
        await lazer.handle(factory, osu, "start_round", {"payload": {"duel": duel_id}})
        assert (await _view(factory, duel_id, 1))["state"] == states.STARTING
    async with factory() as session:
        current = await session.scalar(select(DuelRound).where(DuelRound.duel_id == duel_id))
        attempt = await session.scalar(select(DuelAttempt).where(DuelAttempt.round_id == current.id))
        entry = await session.scalar(select(DuelPoolEntry).join(DuelPool).where(DuelPool.duel_id == duel_id, DuelPoolEntry.slot == slot))
        beatmap = int(entry.beatmap_id)
        started = attempt.commanded_at.isoformat() + "Z"
    score = {"room_id": 4, "playlist_item_id": 9, "ruleset_id": 0, "beatmap_id": beatmap,
             "mods": [{"acronym": mod} for mod in SLOT_MODS[slot]], "total_score": 900}
    item = {"id": 9, "room_id": 4, "beatmap_id": beatmap, "ruleset_id": 0,
            "details": {"started_at": started}, "scores": [{**score, "user_id": 101}]}
    if in_room:
        osu.data["playlist_items"] = [{**item, "beatmap_id": beatmap + 1}]
        osu.data["events"].append({"event_type": "game_started", "playlist_item_id": 9, "created_at": started})
        await lazer.poll(factory, osu)
        assert (await _view(factory, duel_id, 1))["state"] == states.WAITING_READY
        osu.data["events"].pop()
        item["details"] = {}
    osu.data["playlist_items"] = [item]
    osu.data["events"].extend([{"event_type": "game_started", "playlist_item_id": 9, "created_at": started if in_room else None},
                               {"event_type": "game_completed", "playlist_item_id": 9}])
    await lazer.poll(factory, osu)
    assert (await _view(factory, duel_id, 1))["state"] == states.PLAYING
    item["scores"].append({**score, "user_id": 102, "total_score": 800})
    await lazer.poll(factory, osu)
    after = await _view(factory, duel_id, 1)
    assert after["state"] == states.SELECTING
    assert sum(after["wins"].values()) == 1
    async with factory() as session:
        stored = await session.get(DuelAttempt, attempt.id)
        assert stored.game_id == -9
        assert (await session.scalar(select(DuelEvidence))).source_version == "lazer-v1"


async def test_history_follows_event_pages():
    class Pages:
        async def get_lazer_events(self, room_id, after=None, limit=100):
            events = ([{"id": n} for n in range(1, 101)] if after == 0 else [{"id": 101}])
            return {"room": {"id": room_id}, "events": events,
                    "playlist_items": [{"id": 7, "scores": [after]}]}

    data = await lazer._history(Pages(), 4)
    assert len(data["events"]) == 101
    assert data["playlist_items"] == [{"id": 7, "scores": [100]}]
