from datetime import timedelta
from dataclasses import replace

import pytest

import pytest_asyncio
from sqlalchemy import select
from sqlalchemy.ext.asyncio import async_sessionmaker, create_async_engine
from sqlalchemy.pool import NullPool

import db.models
from db.database import Base
from db.models.duel import Duel, DuelRoom
from db.models.duel_catalog import DuelMapAnalysis, DuelMapAssignment, DuelMapRevision
from db.models.player import Player
from services.duels import balance, deadlines, outbox, series, service, states
from services.duels.bancho_text import parse_line, said
from services.duels.coordinator import FOUND_IN_POOL, Coordinator
from services.duels.features import FEATURE_VERSION
from services.duels.generator import SLOT_MODS, Skill
from services.duels.rules import SLOTS
from services.duels.verifier import Budget
from utils.timeutils import utcnow

def _bancho(channel: str, text: str):
    return said(parse_line(f":BanchoBot!cho@ppy.sh PRIVMSG {channel} :{text}"))

class FakeBancho:
    def __init__(self):
        self.listeners = []
        self.said = []
        self.joined = []
        self.map = None
        self.mods = []
        self.made = 0

    def listen(self, listener):
        self.listeners.append(listener)

    async def emit(self, channel, text):
        for listener in list(self.listeners):
            await listener(_bancho(channel, text))

    async def join(self, channel):
        self.joined.append(channel)

    async def make(self, name, timeout):
        self.made += 1
        return 500

    async def say(self, target, text):
        self.said.append(text)
        if text.startswith("!mp map"):
            self.map = int(text.split()[2])
            await self.emit(target, f"Changed beatmap to https://osu.ppy.sh/b/{self.map} Some - Song [Hard]")
        elif text.startswith("!mp mods"):
            self.mods = [m for m in text.split()[2:] if m != "Freemod"]
            names = {"NF": "NoFail", "HD": "Hidden", "HR": "HardRock", "DT": "DoubleTime"}
            await self.emit(target, "Enabled " + ", ".join(names[m] for m in self.mods) + ", disabled FreeMod")
        elif text == "!mp settings":
            names = {"NF": "NoFail", "HD": "Hidden", "HR": "HardRock", "DT": "DoubleTime"}
            for line in ("Room name: Dossier, History: https://osu.ppy.sh/mp/500",
                         f"Beatmap: https://osu.ppy.sh/b/{self.map} Some - Song [Hard]",
                         "Team mode: HeadToHead, Win condition: ScoreV2",
                         "Active mods: " + ", ".join(names[m] for m in self.mods),
                         "Players: 2",
                         "Slot 1  Ready     https://osu.ppy.sh/u/101 one              ",
                         "Slot 2  Ready     https://osu.ppy.sh/u/102 two              "):
                await self.emit(target, line)
        elif text.startswith("!mp start"):
            await self.emit(target, "The match has started!")

class FakeOsu:
    def __init__(self):
        self.events = []

    async def get_match(self, match_id, after=None, limit=None):
        return {"events": [event for event in self.events if after is None or event["id"] > after][:limit]}

@pytest_asyncio.fixture
async def factory(tmp_path):
    engine = create_async_engine(f"sqlite+aiosqlite:///{tmp_path / 'coordinator.db'}", poolclass=NullPool)
    async with engine.begin() as conn:
        await conn.run_sync(Base.metadata.create_all)
    made = async_sessionmaker(engine, expire_on_commit=False)
    async with made() as session:
        session.add_all([Player(id=1, osu_user_id=101, osu_username="one"), Player(id=2, osu_user_id=102, osu_username="two")])
        number = 0
        for slot in SLOTS:
            for stars in (5.2, 5.3, 5.4, 5.5, 5.6):
                number += 1
                digest = f"{number:032x}"
                session.add(DuelMapRevision(beatmap_id=number, beatmapset_id=number, hash=digest, status="ok", ranked_status="ranked",
                                            mapper=f"mapper{number}"))
                session.add(DuelMapAssignment(beatmap_id=number, slot=slot, state="HUMAN_APPROVED", revision_hash=digest, admitted=True))
                session.add(DuelMapAnalysis(revision_hash=digest, mods="".join(SLOT_MODS[slot]), engine_version="test",
                                            feature_version=FEATURE_VERSION, model_version="none", stars=stars, features={}))
        await session.commit()
    yield made
    await engine.dispose()

@pytest.fixture(autouse=True)
def unseen_candidates(monkeypatch):
    from services.duels import discovery
    from services.duels.coordinator import catalogue

    async def found(factory, osu, aims, seed):
        async with factory() as session:
            known = await catalogue(session)
        return [replace(candidate, beatmap_id=candidate.beatmap_id + 1000,
                        beatmapset_id=candidate.beatmapset_id + 1000, source="model") for candidate in known]
    monkeypatch.setattr(discovery, "candidates", found)

    async def every(factory):
        return frozenset(SLOTS)
    monkeypatch.setattr(balance, "trusted_slots", every)

async def _fives(factory, people):
    skills = {slot: Skill(5.5, 0.5) for slot in SLOTS}
    return skills, skills

async def _state(factory, duel_id):
    async with factory() as session:
        return (await session.get(Duel, duel_id)).state

async def test_a_round_goes_from_challenge_to_an_official_point_through_bancho(factory, monkeypatch):
    monkeypatch.setattr(outbox, "HANDLERS", {})
    bancho, osu = FakeBancho(), FakeOsu()
    coordinator = Coordinator(factory, bancho, osu, profiles=_fives, budget=Budget(per_minute=1000))
    coordinator.install()

    duel = await service.invite(factory, 1, 2, "invite-e2e")
    await service.accept(factory, duel["id"], 2, "accept-e2e")
    assert await outbox.sweep(factory) == 1
    assert await _state(factory, duel["id"]) == states.WAITING_ROOM
    assert await outbox.sweep(factory) == 1
    assert await _state(factory, duel["id"]) == states.WAITING_PLAYERS
    assert bancho.made == 1 and "!mp set 0 3 2" in bancho.said and "!mp invite one" in bancho.said
    async with factory() as session:
        room = await session.scalar(select(DuelRoom))
        assert (room.status, room.match_id, len(room.capabilities["password"]) >= 8) == ("open", 500, True)

    await bancho.emit("#mp_500", "one joined in slot 1.")
    assert await _state(factory, duel["id"]) == states.WAITING_PLAYERS
    asked = await series.reinvite(factory, duel["id"], 1, "reinvite-e2e")
    assert asked["actions"] == ["reinvite", "surrender"]
    before = len(bancho.said)
    assert await outbox.sweep(factory) == 1
    assert bancho.said[before:] == ["!mp invite two"]
    await bancho.emit("#mp_500", "two joined in slot 2.")
    assert await _state(factory, duel["id"]) == states.PREPARING

    async with factory() as session:
        shown = await series.view(session, await session.get(Duel, duel["id"]), 1)
        outsider = await series.view(session, await session.get(Duel, duel["id"]), None)
    assert shown["room"]["match_id"] == 500 and shown["room"]["password"] and outsider["room"] is None
    for player in (1, 2):
        await series.pool_ack(factory, duel["id"], player, shown["pool"]["manifest"], f"ack-{player}-e2e")
    assert await _state(factory, duel["id"]) == states.DRAFTING

    assert sum(e["source"] == "model" for e in shown["pool"]["entries"]) == FOUND_IN_POOL
    side = {p["side"]: p["player"] for p in shown["participants"]}
    free = [s for s in SLOTS if s != "TB"]
    for turn, who in enumerate(series.BANS):
        await series.draft(factory, duel["id"], side[who], free[turn], f"ban-{turn}-e2e")
    picked = free[4]
    await series.draft(factory, duel["id"], side["B"], picked, "pick-e2e")
    assert await _state(factory, duel["id"]) == states.ROUND_SETUP
    assert await outbox.sweep(factory) == 1
    assert await _state(factory, duel["id"]) == states.WAITING_READY
    assert bancho.mods == list(SLOT_MODS[picked])

    version = (await service.read(factory, duel["id"], 1))["version"]
    for player in (1, 2):
        await series.ready(factory, duel["id"], player, f"ready-{player}-e2e", expected_version=version)
    assert await outbox.sweep(factory) == 1
    assert await _state(factory, duel["id"]) == states.PLAYING

    await bancho.emit("#mp_500", "The match has finished!")
    assert await _state(factory, duel["id"]) == states.VERIFYING
    assert await outbox.sweep(factory) == 0
    async with factory() as session:
        from db.models.duel import DuelCommand
        waiting = await session.scalar(select(DuelCommand).where(DuelCommand.kind == "verify_round"))
        assert (waiting.status, waiting.last_error) == ("pending", "NotYet: no_game_yet")
        waiting.next_attempt_at = utcnow() - timedelta(seconds=1)
        await session.commit()

    start = (utcnow() + timedelta(seconds=1)).isoformat() + "Z"
    osu.events = [{"id": 1, "detail": {"type": "match-created"}},
                  {"id": 2, "detail": {"type": "other"}, "game": {
                      "id": 9001, "beatmap_id": bancho.map, "mode": "osu", "mode_int": 0, "scoring_type": "scorev2",
                      "team_type": "head-to-head", "start_time": start, "end_time": start, "mods": list(SLOT_MODS[picked]),
                      "scores": [{"user_id": 101, "score": 700000, "mods": []}, {"user_id": 102, "score": 650000, "mods": []}]}}]
    assert await outbox.sweep(factory) == 1
    async with factory() as session:
        after = await series.view(session, await session.get(Duel, duel["id"]), 1)
    assert after["state"] == states.SELECTING
    assert after["rounds"][0]["winner"] == 1
    assert after["wins"][next(p["side"] for p in after["participants"] if p["player"] == 1)] == 1
    assert await outbox.sweep(factory) == 1
    assert any(picked in line and "one wins" in line and "Match score:" in line
               and "Return to Dossier" in line for line in bancho.said)


async def test_a_map_with_a_secondary_slot_is_offered_twice_and_counted_apart(factory):
    from services.duels import catalog, desk
    from services.duels.coordinator import catalogue
    from db.models.duel import DuelRole

    async with factory() as session:
        held = await session.get(DuelMapAssignment, 1)
        held.secondary_slots = ["HD2"]
        session.add(DuelMapAnalysis(revision_hash=held.revision_hash, mods="NFHD", engine_version="test", feature_version=FEATURE_VERSION,
                                    model_version="none", stars=5.6, features={}))
        session.add(DuelRole(player_id=1, role="BALANCE_REVIEWER"))
        await session.commit()
    async with factory() as session:
        found = [c for c in await catalogue(session) if c.beatmap_id == 1]
    assert sorted((c.slot, c.secondary) for c in found) == [("HD2", True), (found[0].slot if not found[0].secondary else found[1].slot, False)]
    coverage = await desk.coverage(factory, 1)
    assert sum(coverage["secondary"]["HD2"]) == 1 and coverage["secondary"]["HD2"][desk.band_of(5.6)] == 1
    assert catalog.secondary_of(held) == "HD2"


async def test_a_pool_falls_back_to_collected_maps_when_kamertons_own_finds_do_not_fit(factory, monkeypatch):
    from services.duels import discovery
    from services.duels.coordinator import catalogue

    async def far(factory, osu, aims, seed):
        async with factory() as session:
            known = await catalogue(session)
        return [replace(candidate, beatmap_id=candidate.beatmap_id + 2000, beatmapset_id=candidate.beatmapset_id + 2000,
                        stars=9.9, source="model") for candidate in known]
    monkeypatch.setattr(discovery, "candidates", far)
    monkeypatch.setattr(outbox, "HANDLERS", {})
    bancho, osu = FakeBancho(), FakeOsu()
    Coordinator(factory, bancho, osu, profiles=_fives, budget=Budget(per_minute=1000)).install()
    duel = await service.invite(factory, 1, 2, "invite-far")
    await service.accept(factory, duel["id"], 2, "accept-far")
    assert await outbox.sweep(factory) == 1
    assert await _state(factory, duel["id"]) == states.WAITING_ROOM
    from db.models.duel import DuelPool, DuelPoolEntry

    async with factory() as session:
        entries = (await session.scalars(select(DuelPoolEntry).join(DuelPool, DuelPool.id == DuelPoolEntry.pool_id)
                                         .where(DuelPool.duel_id == duel["id"]))).all()
    assert len(entries) == len(SLOTS) and all(entry.metrics_snapshot["source"] == "catalogue" for entry in entries)

async def test_a_new_analyser_keeps_maps_in_the_catalogue_until_they_are_measured_again(factory):
    from services.duels.coordinator import catalogue

    async with factory() as session:
        before = len(await catalogue(session))
        for row in (await session.scalars(select(DuelMapAnalysis))).all():
            row.feature_version = "features-old"
        await session.commit()
    async with factory() as session:
        assert len(await catalogue(session)) == before
        held = await session.get(DuelMapAssignment, 1)
        session.add(DuelMapAnalysis(revision_hash=held.revision_hash, mods="NF", engine_version="test", feature_version=FEATURE_VERSION,
                                    model_version="none", stars=6.1, features={}))
        await session.commit()
    async with factory() as session:
        assert next(c for c in await catalogue(session) if c.beatmap_id == 1).stars == 6.1


async def _due(factory):
    from db.models.duel import DuelCommand

    async with factory() as session:
        for command in (await session.scalars(select(DuelCommand).where(DuelCommand.status == "pending"))).all():
            command.next_attempt_at = utcnow() - timedelta(seconds=1)
        await session.commit()


async def _to_ready(factory, bancho):
    duel = await service.invite(factory, 1, 2, "invite-verify")
    await service.accept(factory, duel["id"], 2, "accept-verify")
    await outbox.sweep(factory)
    await outbox.sweep(factory)
    for line in ("one joined in slot 1.", "two joined in slot 2."):
        await bancho.emit("#mp_500", line)
    async with factory() as session:
        shown = await series.view(session, await session.get(Duel, duel["id"]), 1)
    for player in (1, 2):
        await series.pool_ack(factory, duel["id"], player, shown["pool"]["manifest"], f"ack-{player}-verify")
    side = {p["side"]: p["player"] for p in shown["participants"]}
    free = [s for s in SLOTS if s != "TB"]
    for turn, who in enumerate(series.BANS):
        await series.draft(factory, duel["id"], side[who], free[turn], f"ban-{turn}-verify")
    await series.draft(factory, duel["id"], side["B"], free[4], "pick-verify")
    await outbox.sweep(factory)
    assert await _state(factory, duel["id"]) == states.WAITING_READY
    return duel["id"], free[4]


def _game(game_id, beatmap, mods, start, scores):
    return {"id": game_id, "detail": {"type": "other"}, "game": {
        "id": game_id, "beatmap_id": beatmap, "mode": "osu", "mode_int": 0, "scoring_type": "scorev2", "team_type": "head-to-head",
        "start_time": start, "end_time": start, "mods": mods,
        "scores": [{"user_id": user, "score": score, "mods": []} for user, score in scores]}}


async def test_a_round_is_judged_on_its_own_game_and_waits_for_late_scores(factory, monkeypatch):
    monkeypatch.setattr(outbox, "HANDLERS", {})
    bancho, osu = FakeBancho(), FakeOsu()
    coordinator = Coordinator(factory, bancho, osu, profiles=_fives, budget=Budget(per_minute=1000))
    coordinator.install()
    duel_id, picked = await _to_ready(factory, bancho)

    await bancho.emit("#mp_500", "two left the game.")
    assert await _state(factory, duel_id) == states.PAUSED
    coordinator.present = lambda player_id: player_id != 2
    await bancho.emit("#mp_500", "two joined in slot 2.")
    assert await _state(factory, duel_id) == states.PAUSED, "the room alone is not enough while the app is away"
    coordinator.present = lambda player_id: True
    await bancho.emit("#mp_500", "two left the game.")
    await bancho.emit("#mp_500", "two joined in slot 2.")
    assert await _state(factory, duel_id) == states.WAITING_READY

    version = (await service.read(factory, duel_id, 1))["version"]
    for player in (1, 2):
        await series.ready(factory, duel_id, player, f"ready-{player}-verify", expected_version=version)
    await outbox.sweep(factory)
    assert await _state(factory, duel_id) == states.PLAYING
    await bancho.emit("#mp_500", "The match has finished!")
    mods = list(SLOT_MODS[picked])
    earlier = (utcnow() - timedelta(hours=1)).isoformat() + "Z"
    osu.events = [_game(8000, bancho.map, mods, earlier, [(101, 500000), (102, 400000)])]
    await outbox.sweep(factory)
    assert await _state(factory, duel_id) == states.VERIFYING, "an older game on the same map is not this round"

    start = (utcnow() + timedelta(seconds=1)).isoformat() + "Z"
    osu.events.append(_game(9001, bancho.map, mods, start, [(101, 700000)]))
    await _due(factory)
    await outbox.sweep(factory)
    from db.models.duel import DuelCommand
    async with factory() as session:
        waiting = await session.scalar(select(DuelCommand).where(DuelCommand.kind == "verify_round"))
        assert waiting.last_error == "NotYet: scores_missing"
    assert await _state(factory, duel_id) == states.VERIFYING

    osu.events[-1] = _game(9001, bancho.map, mods, start, [(101, 700000), (102, 650000)])
    await _due(factory)
    await outbox.sweep(factory)
    async with factory() as session:
        after = await series.view(session, await session.get(Duel, duel_id), 1)
    assert after["state"] == states.SELECTING and after["rounds"][0]["winner"] == 1


async def test_a_drop_during_the_countdown_stops_it_in_the_room(factory, monkeypatch):
    monkeypatch.setattr(outbox, "HANDLERS", {})
    bancho, osu = FakeBancho(), FakeOsu()
    coordinator = Coordinator(factory, bancho, osu, profiles=_fives, budget=Budget(per_minute=1000))
    coordinator.install()
    duel_id, _ = await _to_ready(factory, bancho)
    version = (await service.read(factory, duel_id, 1))["version"]
    for player in (1, 2):
        await series.ready(factory, duel_id, player, f"ready-{player}-halt", expected_version=version)
    assert await _state(factory, duel_id) == states.STARTING
    await series.player_lost(factory, duel_id, 2)
    before = len(bancho.said)
    await outbox.sweep(factory)
    assert "!mp start 5" not in bancho.said[before:]
    assert bancho.said[before:][:2] == ["!mp aborttimer", "!mp abort"]
    assert await _state(factory, duel_id) == states.PAUSED


async def test_pressing_ready_in_the_room_starts_the_round(factory, monkeypatch):
    monkeypatch.setattr(outbox, "HANDLERS", {})
    bancho, osu = FakeBancho(), FakeOsu()
    coordinator = Coordinator(factory, bancho, osu, profiles=_fives, budget=Budget(per_minute=1000))
    coordinator.install()
    duel_id, _ = await _to_ready(factory, bancho)
    await bancho.emit("#mp_500", "All players are ready")
    assert await _state(factory, duel_id) == states.STARTING
    await outbox.sweep(factory)
    assert await _state(factory, duel_id) == states.PLAYING


async def test_catalogue_and_history_enforce_rules_peak_and_repeat_avoidance(factory):
    from db.models.duel import DuelParticipant, DuelPool, DuelPoolEntry
    from services.duels.coordinator import _player_history, catalogue

    now = utcnow()
    async with factory() as session:
        # Clean HUMAN_APPROVED NM1 map with secondary HR2 that violates cs_low -> NM1 stays, HR2 secondary is dropped
        d1 = f"{1001:032x}"
        session.add(DuelMapRevision(beatmap_id=1001, beatmapset_id=10010, hash=d1, status="ok", ranked_status="ranked", mapper="CleanM"))
        session.add(DuelMapAssignment(beatmap_id=1001, slot="NM1", secondary_slots=["HR2"], state="HUMAN_APPROVED", revision_hash=d1, admitted=True))
        session.add(DuelMapAnalysis(revision_hash=d1, mods="NF", engine_version="t", feature_version=FEATURE_VERSION, model_version="none",
                                    stars=5.6, features={"effective": {"ar": 9.0, "cs": 4.2}, "length_seconds": 150.0, "strain": {"peak_concentration": 1.8}}))
        session.add(DuelMapAnalysis(revision_hash=d1, mods="NFHR", engine_version="t", feature_version=FEATURE_VERSION, model_version="none",
                                    stars=5.9, features={"effective": {"ar": 10.0, "cs": 5.46}}))

        # AUTO_ASSIGNED confident DT1 map with length < 105s -> excluded by slot_warnings
        d2 = f"{1002:032x}"
        session.add(DuelMapRevision(beatmap_id=1002, beatmapset_id=10020, hash=d2, status="ok", ranked_status="ranked", mapper="ShortM"))
        session.add(DuelMapAssignment(beatmap_id=1002, slot="DT1", state="AUTO_ASSIGNED", revision_hash=d2, admitted=True, confidence=0.95, margin=0.7))
        session.add(DuelMapAnalysis(revision_hash=d2, mods="NF", engine_version="t", feature_version=FEATURE_VERSION, model_version="none",
                                    stars=4.6, features={"effective": {"ar": 8.5, "cs": 4.0}, "length_seconds": 90.0}))
        session.add(DuelMapAnalysis(revision_hash=d2, mods="NFDT", engine_version="t", feature_version=FEATURE_VERSION, model_version="none",
                                    stars=6.2, features={"effective": {"ar": 10.0, "cs": 4.0}, "length_seconds": 60.0}))

        # HUMAN_APPROVED NM2 Cut Ver. < 120s -> barred
        d3 = f"{1003:032x}"
        session.add(DuelMapRevision(beatmap_id=1003, beatmapset_id=10030, hash=d3, status="ok", ranked_status="ranked", mapper="CutM", title="Song (Cut Ver.)"))
        session.add(DuelMapAssignment(beatmap_id=1003, slot="NM2", state="HUMAN_APPROVED", revision_hash=d3, admitted=True))
        session.add(DuelMapAnalysis(revision_hash=d3, mods="NF", engine_version="t", feature_version=FEATURE_VERSION, model_version="none",
                                    stars=5.8, features={"effective": {"ar": 9.0, "cs": 4.0}, "length_seconds": 100.0}))

        # Recent revealed/used duel for player 1 on 1001 and revealed-only for player 2 on 1001
        session.add(Duel(id="hist-1", mode="rated", state=states.COMPLETED, rules_version="v1", seed="h1", finalized_at=now - timedelta(days=1)))
        await session.flush()
        session.add_all([
            DuelParticipant(duel_id="hist-1", player_id=1, osu_user_id=101, side="A"),
            DuelParticipant(duel_id="hist-1", player_id=2, osu_user_id=102, side="B"),
        ])
        pool = DuelPool(id="pool-hist-1", duel_id="hist-1", manifest_hash="m", catalog_version="v", analyzer_version="v",
                        profile_versions={}, created_at=now - timedelta(days=2), revealed_at=now - timedelta(days=2, hours=1))
        session.add(pool)
        await session.flush()
        session.add(DuelPoolEntry(pool_id="pool-hist-1", slot="NM1", beatmap_id=1001, revision_hash=d1, mods=["NF"],
                                  metrics_snapshot={}, review_state="HUMAN_APPROVED", used=True))
        await session.commit()

        history = await _player_history(session, (1, 2), now)
        candidates = await catalogue(session, history=history)

    added = [c for c in candidates if c.beatmap_id >= 1000]
    assert [(c.beatmap_id, c.slot, c.secondary) for c in added] == [(1001, "NM1", False)]
    c = added[0]
    assert c.peak_ratio == pytest.approx(1.8)
    assert c.played_days == (2, 2)
    assert c.revealed_days == (2, 2)
