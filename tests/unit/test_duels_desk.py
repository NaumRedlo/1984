from datetime import timedelta
import pytest

import pytest_asyncio
from sqlalchemy import select
from sqlalchemy.ext.asyncio import async_sessionmaker, create_async_engine
from sqlalchemy.pool import NullPool

import db.models
from db.database import Base
from db.models.duel import (Duel, DuelAudit, DuelBalanceReview, DuelDeadline, DuelEvent, DuelFeedback, DuelParticipant, DuelRole, DuelRoom,
                            DuelRound)
from db.models.duel_catalog import DuelMapAnalysis, DuelMapAssignment, DuelMapRevision
from db.models.player import Player
from services.duels import desk, states
from services.duels.features import FEATURE_VERSION
from utils.timeutils import utcnow

@pytest_asyncio.fixture
async def factory(tmp_path):
    engine = create_async_engine(f"sqlite+aiosqlite:///{tmp_path / 'desk.db'}", poolclass=NullPool)
    async with engine.begin() as conn:
        await conn.run_sync(Base.metadata.create_all)
    made = async_sessionmaker(engine, expire_on_commit=False)
    async with made() as session:
        session.add_all([Player(id=1, osu_user_id=101, osu_username="one"), Player(id=2, osu_user_id=102, osu_username="two")])
        await session.flush()
        session.add_all([DuelRole(player_id=1, role="BALANCE_REVIEWER"), DuelRole(player_id=1, role="TECHNICAL_OPERATOR")])
        rows = [(1, "NM1", "HUMAN_APPROVED", 5.2, None), (2, "NM1", "AUTO_ASSIGNED", 6.1, (0.9, 0.5)), (3, "NM2", "AUTO_ASSIGNED", 6.6, (0.65, 0.15)),
                (4, None, "UNASSIGNED", 5.0, None), (5, "DT1", "QUARANTINED", 6.0, None)]
        for number, slot, state, stars, sure in rows:
            digest = f"{number:032x}"
            session.add(DuelMapRevision(beatmap_id=number, beatmapset_id=number * 10, hash=digest, status="ok", ranked_status="ranked", mapper="Meg"))
            session.add(DuelMapAssignment(beatmap_id=number, slot=slot, state=state, revision_hash=digest, admitted=True,
                                          confidence=sure[0] if sure else None, margin=sure[1] if sure else None))
            features = {"effective": {"ar": 9.0, "cs": 4.0}}
            for mods in ("NF", "NFHR", "NFDT"):
                session.add(DuelMapAnalysis(revision_hash=digest, mods=mods, engine_version="t", feature_version=FEATURE_VERSION,
                                            model_version="none", stars=stars, features=features))
        session.add(DuelBalanceReview(beatmap_id=3, revision_hash=f"{3:032x}", reason="uncertain_revealed", requested_at=utcnow()))
        old = utcnow() - timedelta(minutes=9)
        session.add(Duel(id="stuck-1", mode="rated", state=states.PAUSED, rules_version="v1", seed="s", phase=3, pause_reason="absence", updated_at=old,
                         created_at=old, wins_a=1, wins_b=0))
        session.add(Duel(id="done-1", mode="rated", state=states.COMPLETED, rules_version="v1", seed="s", finalized_at=utcnow(), winner_id=2,
                         wins_a=1, wins_b=3))
        await session.flush()
        session.add_all([DuelParticipant(duel_id="stuck-1", player_id=1, osu_user_id=101, side="A"),
                         DuelParticipant(duel_id="stuck-1", player_id=2, osu_user_id=102, side="B"),
                         DuelParticipant(duel_id="done-1", player_id=1, osu_user_id=101, side="A"),
                         DuelParticipant(duel_id="done-1", player_id=2, osu_user_id=102, side="B")])
        session.add(DuelFeedback(duel_id="done-1", player_id=2, slot="NM2", beatmap_id=3, played=True, fit_label="off", difficulty_label="hard",
                                 comment="это не стримы", history=[]))
        session.add(DuelAudit(actor_id=1, role="BALANCE_REVIEWER", action="map_approve", target="1", reason="так и есть"))
        await session.commit()
    yield made
    await engine.dispose()

async def test_the_catalogue_is_counted_by_slot_and_star_band(factory):
    found = await desk.coverage(factory, 1)
    assert found["grid"]["NM1"][desk.band_of(5.2)] == 1 and found["grid"]["NM1"][desk.band_of(6.1)] == 1
    assert found["grid"]["NM2"][desk.band_of(6.6)] == 1
    assert found["totals"] == {"playable": 3, "human": 1, "uncertain": 1, "quarantined": 1, "unassigned": 1}
    cell = await desk.coverage_cell(factory, 1, "NM1", desk.band_of(6.1))
    assert [(m["beatmap_id"], m["level"]) for m in cell] == [(2, "confident")]
    assert desk.band_of(5.2) == 0 and desk.band_of(9.7) == desk.band_of(10.0) == len(desk.BANDS) - 1

async def test_the_queue_lists_reviews_first_then_maps_waiting_for_a_slot(factory):
    class Model:
        version = "slots-test"

        def predict(self, features, base_ar, hr_cs, views=None):
            from services.duels.slot_model import Prediction
            return Prediction("NM2", 0.7, 0.3, {"NM2": 0.7, "NM3": 0.2, "OTHER": 0.1}, False, [("streams.share", 1.2)])

    tasks = await desk.queue(factory, 1, model=Model())
    assert [(t["kind"], t["map"]["beatmap_id"]) for t in tasks] == [("review", 3), ("unassigned", 4)]
    first = tasks[0]
    assert first["slot"] == "NM2" and first["opinions"]["off"] == 1 and first["opinions"]["difficulty"] == {"hard": 1}
    assert first["opinions"]["comments"] == ["это не стримы"]
    assert first["map"]["model"]["top"][0] == {"slot": "NM2", "probability": 0.7} and first["map"]["model"]["reasons"][0]["feature"] == "streams.share"

async def test_the_queue_and_the_catalogue_ask_the_database_the_same_few_times_however_many_maps_wait(factory):
    from sqlalchemy import event

    async def asked() -> int:
        engine = factory.kw["bind"]
        count = 0

        def heard(*_):
            nonlocal count
            count += 1

        event.listen(engine.sync_engine, "before_cursor_execute", heard)
        try:
            await desk.queue(factory, 1)
            await desk.coverage(factory, 1)
        finally:
            event.remove(engine.sync_engine, "before_cursor_execute", heard)
        return count

    few = await asked()
    async with factory() as session:
        for number in range(10, 70):
            digest = f"{number:032x}"
            session.add(DuelMapRevision(beatmap_id=number, beatmapset_id=number * 10, hash=digest, status="ok", ranked_status="ranked", mapper="Meg"))
            session.add(DuelMapAssignment(beatmap_id=number, slot="NM3", state="AUTO_ASSIGNED", revision_hash=digest, admitted=True,
                                          confidence=0.6, margin=0.1))
            for mods in ("NF", "NFHR", "NFDT"):
                session.add(DuelMapAnalysis(revision_hash=digest, mods=mods, engine_version="t", feature_version=FEATURE_VERSION,
                                            model_version="none", stars=6.0, features={"effective": {"ar": 9.0, "cs": 4.0}}))
            session.add(DuelBalanceReview(beatmap_id=number, revision_hash=digest, reason="uncertain_revealed", requested_at=utcnow()))
        await session.commit()
    assert len(await desk.queue(factory, 1)) > 60
    assert await asked() == few

async def test_a_catalogue_cell_shows_exemplary_maps_first_and_the_most_typical_first_within_a_tier(factory):
    class Model:
        version = "slots-test"

        def predict(self, features, base_ar, hr_cs, views=None):
            from services.duels.slot_model import Prediction
            typical = features["typical"]
            return Prediction("NM1", typical, 0.3, {"NM1": typical, "NM2": 1 - typical}, False)

    async with factory() as session:
        for number, tier, typical in ((20, "fits", 0.4), (21, "borderline", 0.9), (22, "fits", 0.8), (23, "exemplary", 0.2)):
            digest = f"{number:032x}"
            session.add(DuelMapRevision(beatmap_id=number, beatmapset_id=number * 10, hash=digest, status="ok", ranked_status="ranked", mapper="Meg"))
            session.add(DuelMapAssignment(beatmap_id=number, slot="NM1", state="HUMAN_APPROVED", revision_hash=digest, admitted=True, tier=tier,
                                          reasons=["jumps"]))
            for mods in ("NF", "NFHR", "NFDT"):
                session.add(DuelMapAnalysis(revision_hash=digest, mods=mods, engine_version="t", feature_version=FEATURE_VERSION,
                                            model_version="none", stars=7.1, features={"effective": {"ar": 9.0, "cs": 4.0}, "typical": typical}))
        await session.commit()
    cell = await desk.coverage_cell(factory, 1, "NM1", desk.band_of(7.1), model=Model())
    assert [(found["beatmap_id"], found["tier"]) for found in cell] == [(23, "exemplary"), (22, "fits"), (20, "fits"), (21, "borderline")]
    assert cell[1]["typical"] == pytest.approx(0.8)
    shown = await desk.inspect_map(factory, 1, 23)
    assert (shown["tier"], shown["reasons"]) == ("exemplary", ["jumps"])
    assert [found["beatmap_id"] for found in await desk.coverage_cell(factory, 1, "NM1", desk.band_of(7.1))] == [23, 20, 22, 21]

def test_a_map_shows_its_own_difficulty_settings(tmp_path):
    (tmp_path / "abc.osu").write_text("osu file format v14\n\n[Difficulty]\nHPDrainRate:6\nCircleSize:4.2\nOverallDifficulty:9\n"
                                      "ApproachRate:9.6\nSliderMultiplier:1.8\n\n[Events]\nHPDrainRate:1\n", encoding="utf-8")
    assert desk.settings_of("abc", str(tmp_path)) == {"hp": 6.0, "cs": 4.2, "od": 9.0, "ar": 9.6}
    (tmp_path / "old.osu").write_text("osu file format v5\n[Difficulty]\nHPDrainRate:5\nCircleSize:4\nOverallDifficulty:7\n", encoding="utf-8")
    assert desk.settings_of("old", str(tmp_path))["ar"] == 7.0
    assert desk.settings_of("missing", str(tmp_path)) == {} and desk.settings_of(None, str(tmp_path)) == {}

async def test_maps_kamerton_is_unsure_about_wait_in_the_queue_before_maps_without_a_slot(factory):
    async with factory() as session:
        digest = f"{6:032x}"
        session.add(DuelMapRevision(beatmap_id=6, beatmapset_id=60, hash=digest, status="ok", ranked_status="ranked", mapper="Meg", version="Insane"))
        session.add(DuelMapAssignment(beatmap_id=6, slot="DT2", state="AUTO_ASSIGNED", revision_hash=digest, admitted=True, confidence=0.62, margin=0.11))
        for mods, stars, ar, length in (("NF", 5.0, 9.0, 150.0), ("NFDT", 7.0, 10.33, 100.0)):
            session.add(DuelMapAnalysis(revision_hash=digest, mods=mods, engine_version="t", feature_version=FEATURE_VERSION, model_version="none",
                                        stars=stars, features={"effective": {"ar": ar, "cs": 4.0, "od": 8.0}, "length_seconds": length}))
        await session.commit()
    tasks = await desk.queue(factory, 1)
    assert [(t["kind"], t["reason"], t["map"]["beatmap_id"]) for t in tasks] == [
        ("review", "uncertain_revealed", 3), ("review", "uncertain", 6), ("unassigned", "unassigned", 4)]
    assert tasks[1]["slot"] == "DT2"
    played = tasks[1]["map"]
    assert (played["stars"], played["plain_stars"], played["mods"], played["length"]) == (7.0, 5.0, ["DT"], 100.0)
    assert played["settings"].get("ar") == 10.33
    cell = await desk.coverage_cell(factory, 1, "DT2", desk.band_of(5.0))
    assert cell == [] or all("version" in found for found in cell)

async def test_stuck_duels_the_journal_the_people_and_the_live_list(factory):
    stuck = await desk.stuck(factory, 1)
    assert [(d["id"], d["reason"], d["wins"]) for d in stuck] == [("stuck-1", "absence", {"A": 1, "B": 0})]
    assert [p["name"] for p in stuck[0]["players"]] == ["one", "two"]
    assert (stuck[0]["room"], stuck[0]["round"], stuck[0]["deadline"], stuck[0]["events"]) == (None, None, None, [])
    async with factory() as session:
        session.add_all([DuelRoom(duel_id="stuck-1", room_name="DSR: one vs two", match_id=114482093, origin="bot", status="open"),
                         DuelRound(duel_id="stuck-1", ordinal=2, slot="HR2", state="PLAYING"),
                         DuelEvent(duel_id="stuck-1", sequence=7, type="state", payload={"from": "PLAYING", "to": "PAUSED", "reason": "absence"},
                                   state_version=9),
                         DuelDeadline(duel_id="stuck-1", state_version=2, phase=1, kind="room_join", expires_at=utcnow() - timedelta(minutes=3)),
                         DuelDeadline(duel_id="stuck-1", state_version=9, phase=3, kind="reconnect", expires_at=utcnow())])
        await session.commit()
    detail = (await desk.stuck(factory, 1, present=lambda player: player == 1))[0]
    assert detail["room"] == {"match_id": 114482093, "name": "DSR: one vs two", "status": "open"}
    assert (detail["round"]["ordinal"], detail["round"]["slot"], detail["round"]["beatmap_id"]) == (2, "HR2", None)
    assert [(e["type"], e["reason"]) for e in detail["events"]] == [("state", "absence")]
    assert detail["deadline"]["kind"] == "reconnect" and [p["present"] for p in detail["players"]] == [True, False]
    assert detail["stuck"] is True and (detail["round"]["attempt"], detail["round"]["ties"]) == (1, 0)
    assert [found["id"] for found in await desk.stuck(factory, 1, everything=True, watchers=lambda duel_id: 2)] == ["stuck-1"]
    entries = await desk.journal(factory, 1)
    assert [(e["name"], e["action"]) for e in entries] == [("one", "map_approve")]
    assert await desk.people(factory, 1) == [{"player": 1, "name": "one", "osu_id": 101, "roles": ["BALANCE_REVIEWER", "TECHNICAL_OPERATOR"]}]
    shown = await desk.live(factory, watchers=lambda duel_id: 4)
    assert [d["id"] for d in shown["running"]] == ["stuck-1"] and shown["running"][0]["watching"] == 4
    assert [(d["id"], d["winner"]) for d in shown["finished"]] == [("done-1", 2)] and shown["finished"][0]["seconds_ago"] < 60

async def test_a_search_on_the_mirrors_is_kept_in_the_journal_and_needs_a_reviewer(factory):
    from services.duels import balance

    with pytest.raises(balance.Forbidden):
        await balance.note_discovery(factory, 2, 5.5, 6.0, "мало альтернейта")
    await balance.note_discovery(factory, 1, 5.5, 6.0, "мало альтернейта")
    entries = await desk.journal(factory, 1)
    assert (entries[0]["action"], entries[0]["target"], entries[0]["reason"]) == ("discover", "5.5-6.0", "мало альтернейта")


def test_discovery_uses_half_star_windows_even_for_the_open_top_column():
    assert desk.discovery_range(0) == (5.0, 5.5)
    assert desk.discovery_range(9) == (9.5, 10.0)
    for bad in (-1, 10, True):
        with pytest.raises(ValueError):
            desk.discovery_range(bad)


async def test_confident_maps_can_be_inspected_moved_and_removed_by_reviewers(factory):
    from services.duels import balance
    task = await desk.inspect_map(factory, 1, 2)
    assert task["map"]["beatmap_id"] == 2 and task["state"] == "AUTO_ASSIGNED"
    with pytest.raises(balance.Forbidden):
        await desk.inspect_map(factory, 2, 2)
    changed = await balance.review_map(factory, 1, 2, "MOVE", "corrected", slot="FM3")
    assert changed["slot"] == "FM3" and changed["state"] == "HUMAN_APPROVED"
    removed = await balance.review_map(factory, 1, 2, "REJECT", "not suitable")
    assert removed["state"] == "REJECTED"
    assert await desk.inspect_map(factory, 1, 9999) is None


async def test_presence_requires_a_role_updates_context_and_expires(factory):
    from services.duels import balance, presence
    now = utcnow()
    with pytest.raises(balance.Forbidden):
        await presence.touch(factory, 2, "queue", 2, now=now)
    async with factory() as session:
        session.add(DuelRole(player_id=2, role="BALANCE_REVIEWER"))
        await session.commit()
    await presence.touch(factory, 1, "queue", 2, now=now)
    live = await presence.touch(factory, 2, "label", 2, now=now)
    assert len(live) == 2
    assert [p["name"] for p in live if not p["mine"] and p["beatmap"] == 2] == ["one"]
    live = await presence.touch(factory, 1, "catalog", now=now + timedelta(seconds=10))
    assert next(p for p in live if p["mine"])["beatmap"] is None
    live = await presence.touch(factory, 1, "live", now=now + timedelta(seconds=46))
    assert len(live) == 1 and live[0]["mine"]
    assert await presence.touch(factory, 1, None, now=now + timedelta(seconds=47)) == []
    for section, beatmap in [([], None), ("not-a-section", None), ("queue", True), ("queue", -1)]:
        with pytest.raises(ValueError):
            await presence.touch(factory, 1, section, beatmap, now=now)


def test_bpm_uses_the_longest_timing_section_and_ignores_inherited_points(tmp_path):
    (tmp_path / "map.osu").write_text("[TimingPoints]\n0,500,4,2,0,100,1,0\n2000,-100,4,2,0,100,0,0\n3000,400,4,2,0,100,1,0\n[HitObjects]\n1,1,10000,1,0\n")
    assert desk.bpm_of("map", str(tmp_path)) == 150.0
    assert desk.bpm_of("missing", str(tmp_path)) is None


async def test_unlabelled_batch_waits_for_a_person_and_accepts_bare_ids(factory):
    from sqlalchemy import select
    from services.duels import balance, corpus, importer
    from db.models.duel_catalog import DuelTrainingExample
    result = await balance.add_tournament(factory, 1, "Speed samples", 0,
        "123\nhttps://osu.ppy.sh/beatmaps/456\nDT1 789\n123\nhttps://osu.ppy.sh/beatmapsets/999", "batch")
    assert result == {"added": 3, "read": 3}
    async with factory() as session:
        rows = (await session.scalars(select(DuelTrainingExample).order_by(DuelTrainingExample.beatmap_id))).all()
        labels = await importer.corpus_labels(session)
        assert [int(row.beatmap_id) for row in rows] == [123, 456, 789]
        assert all(len(row.original_slot) <= DuelTrainingExample.__table__.c.original_slot.type.length for row in rows)
        assert importer.resolved(rows[0], labels) == (None, False)
        assert importer.resolved(rows[1], labels) == (None, False)
        assert importer.resolved(rows[2], labels) == ("DT1", True)
    await balance.label_corpus(factory, 1, corpus.OWN_VERSION, 0, "Speed samples", "PENDING", 123, "FM3", "reviewed")
    async with factory() as session:
        labels = await importer.corpus_labels(session)
        assert importer.resolved(rows[0], labels) == ("FM3", True)

async def test_pool_probe_reports_catalogue_deficits_without_creating_a_duel(factory, monkeypatch):
    from sqlalchemy import func, select
    from scripts import duel_probe
    monkeypatch.setattr(duel_probe, "AsyncSessionFactory", factory)
    async with factory() as session:
        before = await session.scalar(select(func.count()).select_from(Duel))
    result = await duel_probe.probe(5.0, 5.2, True, "test")
    assert result["status"] == "unavailable" and result["deficits"]
    assert result["catalogue"] == {"NM1": 1}
    async with factory() as session:
        assert await session.scalar(select(func.count()).select_from(Duel)) == before


async def test_balance_revision_changes_with_data_but_not_presence(factory):
    from services.duels import presence
    from sqlalchemy import delete

    first = await presence.revision(factory)
    await presence.touch(factory, 1, "queue", 2)
    assert await presence.revision(factory) == first
    async with factory() as session:
        item = await session.get(DuelMapAssignment, 4)
        item.slot = "NM2"
        item.updated_at = utcnow() + timedelta(seconds=1)
        await session.commit()
    second = await presence.revision(factory)
    assert second != first
    await presence.touch(factory, 1, "label", 3)
    assert await presence.revision(factory) == second
    async with factory() as session:
        await session.execute(delete(DuelMapAssignment).where(DuelMapAssignment.beatmap_id == 4))
        await session.commit()
    assert await presence.revision(factory) != second


async def test_reserve_catalogue_slots_keep_duel_eligibility_unchanged(factory):
    from services.duels import catalog
    async with factory() as session:
        assignment = await session.get(DuelMapAssignment, 1)
        assignment.slot = "DT3"
        digest = assignment.revision_hash
        await session.commit()
        revision = await session.scalar(select(DuelMapRevision).where(DuelMapRevision.beatmap_id == 1, DuelMapRevision.hash == digest))
        assert catalog.playable(assignment, revision) is None
    coverage = await desk.coverage(factory, 1)
    assert set(("FM3", "HD3", "HR3")).issubset(coverage["slots"]) and not {"FM4", "HD4", "HR4", "DT4", "EZ1", "EZ2", "FL1", "FL2"} & set(coverage["slots"])
    assert coverage["grid"]["DT3"][desk.band_of(5.2)] == 1
    assert coverage["totals"]["human"] == 1
    maps = await desk.coverage_cell(factory, 1, "DT3", desk.band_of(5.2))
    assert [item["beatmap_id"] for item in maps] == [1]
    async with factory() as session:
        assignment = await session.get(DuelMapAssignment, 1)
        assignment.state = "QUARANTINED"
        await session.commit()
    assert not await desk.coverage_cell(factory, 1, "DT3", desk.band_of(5.2))


async def test_catalogue_presence_retains_cell_and_clears_it_on_navigation(factory):
    from services.duels import presence
    live = await presence.touch(factory, 1, "catalog", slot="FM3", band=9)
    assert (live[0]["section"], live[0]["slot"], live[0]["band"]) == ("catalog", "FM3", 9)
    live = await presence.touch(factory, 1, "queue", beatmap=1)
    assert live[0]["slot"] is None and live[0]["band"] is None and live[0]["beatmap"] == 1
    for section, slot, band in [("queue", "FM3", 1), ("catalog", "BAD", 0), ("catalog", "FM3", True), ("catalog", "FM3", 10), ("catalog", None, 0)]:
        with pytest.raises(ValueError):
            await presence.touch(factory, 1, section, slot=slot, band=band)


async def test_catalogue_returns_current_reviewer_name_without_inventing_legacy_authors(factory):
    async with factory() as session:
        assignment = await session.get(DuelMapAssignment, 1)
        assignment.reviewer_id = 2
        player = await session.get(Player, 2)
        player.osu_username = "UpdatedName"
        await session.commit()
    cell = await desk.coverage_cell(factory, 1, "NM1", desk.band_of(5.2))
    assert cell[0]["reviewer"] == "UpdatedName"
    auto = await desk.coverage_cell(factory, 1, "NM1", desk.band_of(6.1))
    assert auto[0]["reviewer"] is None

async def test_discovery_result_is_visible_in_the_balance_journal(factory):
    from services.duels import balance
    await balance.discovery_result(factory, 1, "DT2", 1, "model-test", {"known": 10, "below_threshold": 3, "proposed DT2": 2})
    entries = await desk.journal(factory, 1)
    result = next(entry for entry in entries if entry["action"] == "discover_result")
    assert result["after"]["outcomes"]["below_threshold"] == 3
    assert result["after"]["slot"] == "DT2"


async def test_maps_from_tournament_pools_wait_first_and_show_their_tags(factory):
    async with factory() as session:
        for number, tags in ((30, None), (31, {"raw": "owc2024 qf nm2", "tournaments": ["owc2024"], "stages": ["qf"], "slots": ["NM2"]})):
            digest = f"{number:032x}"
            session.add(DuelMapRevision(beatmap_id=number, beatmapset_id=number * 10, hash=digest, status="ok", ranked_status="ranked", mapper="Meg",
                                        tags=tags))
            session.add(DuelMapAssignment(beatmap_id=number, slot=None, state="UNASSIGNED", revision_hash=digest, admitted=True))
        await session.commit()
    waiting = [task for task in await desk.queue(factory, 1) if task["kind"] == "unassigned"]
    assert [task["map"]["beatmap_id"] for task in waiting][0] == 31
    assert waiting[0]["map"]["tags"] == {"raw": "owc2024 qf nm2", "tournaments": ["owc2024"], "stages": ["qf"], "slots": ["NM2"]}
    assert all(task["map"]["tags"] is None for task in waiting[1:])

async def _named(factory, beatmap_id, **fields):
    async with factory() as session:
        revision = await session.scalar(select(DuelMapRevision).where(DuelMapRevision.beatmap_id == beatmap_id))
        for name, value in fields.items():
            setattr(revision, name, value)
        await session.commit()

async def test_a_trimmed_map_already_in_the_catalogue_leaves_it_whoever_accepted_it(factory):
    await _named(factory, 1, title="Song (TV Size)", version="Insane")
    await _named(factory, 2, title="Song", version="Sped Up Ver.")
    found = await desk.coverage(factory, 1)
    assert found["grid"]["NM1"][desk.band_of(5.2)] == 0 and found["grid"]["NM1"][desk.band_of(6.1)] == 0
    assert 2 not in [task["map"]["beatmap_id"] for task in await desk.queue(factory, 1)]

async def test_a_doubted_map_waits_for_a_reviewer_however_sure_the_model_is(factory):
    await _named(factory, 2, title="Song (Short Ver.)", version="Insane")
    found = await desk.coverage(factory, 1)
    assert found["grid"]["NM1"][desk.band_of(6.1)] == 0
    tasks = await desk.queue(factory, 1)
    task = next(task for task in tasks if task["map"]["beatmap_id"] == 2)
    assert task["reason"] == "doubted" and task["kind"] == "review" and task["slot"] == "NM1"

async def test_a_doubted_map_a_reviewer_approved_stays_in_the_catalogue(factory):
    await _named(factory, 1, title="Song (Game Ver.)", tags={"raw": "tv size"})
    found = await desk.coverage(factory, 1)
    assert found["grid"]["NM1"][desk.band_of(5.2)] == 1

async def test_a_cell_lists_the_maps_that_hold_its_slot_as_their_extra_one(factory):
    async with factory() as session:
        held = await session.scalar(select(DuelMapAssignment).where(DuelMapAssignment.beatmap_id == 1))
        held.secondary_slots = ["NM2"]
        await session.commit()
    found = await desk.coverage(factory, 1)
    assert found["secondary"]["NM2"][desk.band_of(5.2)] == 1
    cell = await desk.coverage_cell(factory, 1, "NM2", desk.band_of(5.2))
    assert [(m["beatmap_id"], m["main_slot"]) for m in cell] == [(1, "NM1")]
    own = await desk.coverage_cell(factory, 1, "NM1", desk.band_of(5.2))
    assert [(m["beatmap_id"], m["main_slot"]) for m in own] == [(1, None)]


async def test_catalogue_audit_flags_rule_violations_and_scores_cells_and_slots(factory):
    async with factory() as session:
        # 5 clean NM4 maps in 6.5-7.0 from 4 mappers -> 100% cell health and ready=1
        for idx, mapper in enumerate(("Alpha", "Beta", "Gamma", "Delta", "Alpha"), start=100):
            digest = f"{idx:032x}"
            session.add(DuelMapRevision(beatmap_id=idx, beatmapset_id=idx * 10, hash=digest, status="ok", ranked_status="ranked", mapper=mapper))
            session.add(DuelMapAssignment(beatmap_id=idx, slot="NM4", state="HUMAN_APPROVED", revision_hash=digest, admitted=True))
            session.add(DuelMapAnalysis(revision_hash=digest, mods="NF", engine_version="t", feature_version=FEATURE_VERSION, model_version="none",
                                        stars=6.7, features={"effective": {"ar": 9.2, "cs": 4.0}, "length_seconds": 180.0, "strain": {"peak_concentration": 1.6}}))
        # HR2 map with CS 4.6 unmodded (5.98 under HR -> cs_low) + spiky
        d_hr = f"{201:032x}"
        session.add(DuelMapRevision(beatmap_id=201, beatmapset_id=2010, hash=d_hr, status="ok", ranked_status="ranked", mapper="Solo"))
        session.add(DuelMapAssignment(beatmap_id=201, slot="HR2", state="HUMAN_APPROVED", revision_hash=d_hr, admitted=True))
        session.add(DuelMapAnalysis(revision_hash=d_hr, mods="NF", engine_version="t", feature_version=FEATURE_VERSION, model_version="none",
                                    stars=5.8, features={"effective": {"ar": 9.2, "cs": 4.6}, "length_seconds": 150.0, "strain": {"peak_concentration": 3.1}}))
        session.add(DuelMapAnalysis(revision_hash=d_hr, mods="NFHR", engine_version="t", feature_version=FEATURE_VERSION, model_version="none",
                                    stars=6.2, features={"effective": {"ar": 10.0, "cs": 5.98}}))
        # HD2 map with AR 8.8 (ar_high) + Short Ver. (trimmed)
        d_hd = f"{202:032x}"
        session.add(DuelMapRevision(beatmap_id=202, beatmapset_id=2020, hash=d_hd, status="ok", ranked_status="ranked", mapper="Solo", title="Track (Short Ver.)"))
        session.add(DuelMapAssignment(beatmap_id=202, slot="HD2", state="HUMAN_APPROVED", revision_hash=d_hd, admitted=True))
        session.add(DuelMapAnalysis(revision_hash=d_hd, mods="NF", engine_version="t", feature_version=FEATURE_VERSION, model_version="none",
                                    stars=6.1, features={"effective": {"ar": 8.8, "cs": 4.0}, "length_seconds": 140.0}))
        session.add(DuelMapAnalysis(revision_hash=d_hd, mods="NFHD", engine_version="t", feature_version=FEATURE_VERSION, model_version="none",
                                    stars=6.1, features={"effective": {"ar": 8.8, "cs": 4.0}}))
        # DT1 map shorter than 1:45 (short) + 2 off feedback votes (off_feedback)
        d_dt = f"{203:032x}"
        session.add(DuelMapRevision(beatmap_id=203, beatmapset_id=2030, hash=d_dt, status="ok", ranked_status="ranked", mapper="Solo"))
        session.add(DuelMapAssignment(beatmap_id=203, slot="DT1", state="HUMAN_APPROVED", revision_hash=d_dt, admitted=True))
        session.add(DuelMapAnalysis(revision_hash=d_dt, mods="NF", engine_version="t", feature_version=FEATURE_VERSION, model_version="none",
                                    stars=4.8, features={"effective": {"ar": 8.5, "cs": 4.0}, "length_seconds": 95.0}))
        session.add(DuelMapAnalysis(revision_hash=d_dt, mods="NFDT", engine_version="t", feature_version=FEATURE_VERSION, model_version="none",
                                    stars=6.8, features={"effective": {"ar": 10.0, "cs": 4.0}, "length_seconds": 63.0}))
        session.add_all([
            DuelFeedback(duel_id="done-1", player_id=1, slot="DT1", beatmap_id=203, played=True, fit_label="off", history=[]),
            DuelFeedback(duel_id="done-1", player_id=2, slot="DT1", beatmap_id=203, played=True, fit_label="off", history=[]),
        ])
        await session.commit()

    found = await desk.coverage(factory, 1)
    nm4 = found["health"]["NM4"]
    b_nm4 = desk.band_of(6.7)
    assert nm4["cells"][b_nm4] == {"score": 100, "issues": 0, "mappers": 4, "skew": False}
    assert nm4["ready"] == 1 and nm4["issues"] == 0 and nm4["mappers"] == 4

    assert found["health"]["HR2"]["issues"] == 1
    assert found["health"]["HD2"]["issues"] == 1
    assert found["health"]["DT1"]["issues"] == 1

    hr_cell = await desk.coverage_cell(factory, 1, "HR2", desk.band_of(6.2))
    assert hr_cell[0]["warnings"] == ["cs_low", "spiky"]
    hd_cell = await desk.coverage_cell(factory, 1, "HD2", desk.band_of(6.1))
    assert set(hd_cell[0]["warnings"]) == {"trimmed", "ar_high"}
    dt_cell = await desk.coverage_cell(factory, 1, "DT1", desk.band_of(6.8))
    assert set(dt_cell[0]["warnings"]) == {"short", "off_feedback"}


async def test_cut_ver_exemption_hd2_ar_tiers_and_balanced_queue_with_audit(factory):
    async with factory() as session:
        # Cut Ver. >= 2:00 (135s) is exempt from trimmed warning; HD2 AR 8.8 at 6.8* is allowed (tier 6.5-8.0 <= 8.8)
        d_cut_ok = f"{301:032x}"
        session.add(DuelMapRevision(beatmap_id=301, beatmapset_id=3010, hash=d_cut_ok, status="ok", ranked_status="ranked",
                                    mapper="A", title="Long Track (Cut Ver.)"))
        session.add(DuelMapAssignment(beatmap_id=301, slot="HD2", state="HUMAN_APPROVED", revision_hash=d_cut_ok, admitted=True))
        session.add(DuelMapAnalysis(revision_hash=d_cut_ok, mods="NF", engine_version="t", feature_version=FEATURE_VERSION, model_version="none",
                                    stars=6.8, features={"effective": {"ar": 8.8, "cs": 4.0}, "length_seconds": 135.0}))
        session.add(DuelMapAnalysis(revision_hash=d_cut_ok, mods="NFHD", engine_version="t", feature_version=FEATURE_VERSION, model_version="none",
                                    stars=6.8, features={"effective": {"ar": 8.8, "cs": 4.0}, "length_seconds": 135.0}))
        # HD2 AR 9.0 at 8.3* is allowed (tier 8.0+ <= 9.0), while AR 9.1 at 8.3* triggers ar_high
        d_hd_hi = f"{302:032x}"
        session.add(DuelMapRevision(beatmap_id=302, beatmapset_id=3020, hash=d_hd_hi, status="ok", ranked_status="ranked", mapper="B"))
        session.add(DuelMapAssignment(beatmap_id=302, slot="HD2", state="HUMAN_APPROVED", revision_hash=d_hd_hi, admitted=True))
        session.add(DuelMapAnalysis(revision_hash=d_hd_hi, mods="NF", engine_version="t", feature_version=FEATURE_VERSION, model_version="none",
                                    stars=8.3, features={"effective": {"ar": 9.0, "cs": 4.0}, "length_seconds": 160.0}))
        session.add(DuelMapAnalysis(revision_hash=d_hd_hi, mods="NFHD", engine_version="t", feature_version=FEATURE_VERSION, model_version="none",
                                    stars=8.3, features={"effective": {"ar": 9.0, "cs": 4.0}, "length_seconds": 160.0}))
        # Unsure maps across 3 slots (DT1, NM4, HR2) — queue must interleave them round-robin and attach audit warnings
        for idx, (slot, cs, peak) in enumerate([
            ("DT1", 4.0, 1.5), ("DT1", 4.0, 1.5), ("DT1", 4.0, 1.5),
            ("NM4", 4.0, 3.0), ("NM4", 4.0, 1.5),
            ("HR2", 4.5, 1.5), ("HR2", 4.8, 1.5),
        ], start=310):
            digest = f"{idx:032x}"
            session.add(DuelMapRevision(beatmap_id=idx, beatmapset_id=idx * 10, hash=digest, status="ok", ranked_status="ranked", mapper="M"))
            session.add(DuelMapAssignment(beatmap_id=idx, slot=slot, state="AUTO_ASSIGNED", revision_hash=digest, admitted=True,
                                          confidence=0.65, margin=0.12))
            session.add(DuelMapAnalysis(revision_hash=digest, mods="NF", engine_version="t", feature_version=FEATURE_VERSION, model_version="none",
                                        stars=6.2, features={"effective": {"ar": 9.0, "cs": cs}, "length_seconds": 150.0, "strain": {"peak_concentration": peak}}))
            session.add(DuelMapAnalysis(revision_hash=digest, mods="NFHR", engine_version="t", feature_version=FEATURE_VERSION, model_version="none",
                                        stars=6.5, features={"effective": {"ar": 10.0, "cs": min(10.0, cs * 1.3)}}))
            session.add(DuelMapAnalysis(revision_hash=digest, mods="NFDT", engine_version="t", feature_version=FEATURE_VERSION, model_version="none",
                                        stars=7.2, features={"effective": {"ar": 10.3, "cs": cs}, "length_seconds": 100.0}))
        await session.commit()

    cut_cell = await desk.coverage_cell(factory, 1, "HD2", desk.band_of(6.8))
    assert next(m for m in cut_cell if m["beatmap_id"] == 301)["warnings"] == []
    hi_cell = await desk.coverage_cell(factory, 1, "HD2", desk.band_of(8.3))
    assert next(m for m in hi_cell if m["beatmap_id"] == 302)["warnings"] == []

    tasks = await desk.queue(factory, 1)
    unsure_tasks = [t for t in tasks if t["reason"] == "uncertain"]
    first_three_slots = [t["slot"] for t in unsure_tasks[:3]]
    assert set(first_three_slots) == {"DT1", "NM4", "HR2"}, f"expected round-robin across slots, got {first_three_slots}"
    by_id = {t["map"]["beatmap_id"]: t for t in unsure_tasks}
    assert "spiky" in by_id[313]["warnings"]
    assert "cs_low" in by_id[315]["warnings"]
    assert by_id[316]["warnings"] == []


async def test_audit_covers_older_feature_versions_unassigned_confident_violations_and_cut_ver(factory):
    async with factory() as session:
        # Map analyzed only under an older feature_version must still be counted and audited
        d_old = f"{401:032x}"
        session.add(DuelMapRevision(beatmap_id=401, beatmapset_id=4010, hash=d_old, status="ok", ranked_status="ranked", mapper="OldM"))
        session.add(DuelMapAssignment(beatmap_id=401, slot="HD2", state="HUMAN_APPROVED", revision_hash=d_old, admitted=True))
        session.add(DuelMapAnalysis(revision_hash=d_old, mods="NF", engine_version="t", feature_version="features-old", model_version="none",
                                    stars=5.8, features={"effective": {"ar": 8.9, "cs": 4.0}, "length_seconds": 140.0, "strain": {"peak_concentration": 2.8}}))
        session.add(DuelMapAnalysis(revision_hash=d_old, mods="NFHD", engine_version="t", feature_version="features-old", model_version="none",
                                    stars=5.8, features={"effective": {"ar": 8.9, "cs": 4.0}, "length_seconds": 140.0}))

        # Confident AUTO_ASSIGNED DT1 map shorter than 105s -> enters queue under uncertain_rules with 'short' warning
        d_short = f"{402:032x}"
        session.add(DuelMapRevision(beatmap_id=402, beatmapset_id=4020, hash=d_short, status="ok", ranked_status="ranked", mapper="FastM"))
        session.add(DuelMapAssignment(beatmap_id=402, slot="DT1", state="AUTO_ASSIGNED", revision_hash=d_short, admitted=True,
                                      confidence=0.95, margin=0.6))
        session.add(DuelMapAnalysis(revision_hash=d_short, mods="NF", engine_version="t", feature_version=FEATURE_VERSION, model_version="none",
                                    stars=4.9, features={"effective": {"ar": 8.5, "cs": 4.0}, "length_seconds": 90.0}))
        session.add(DuelMapAnalysis(revision_hash=d_short, mods="NFDT", engine_version="t", feature_version=FEATURE_VERSION, model_version="none",
                                    stars=6.7, features={"effective": {"ar": 10.0, "cs": 4.0}, "length_seconds": 60.0}))

        # Cut Ver. < 120s must be hidden from counted, coverage_cell, and queue
        d_cut = f"{403:032x}"
        session.add(DuelMapRevision(beatmap_id=403, beatmapset_id=4030, hash=d_cut, status="ok", ranked_status="ranked",
                                    mapper="CutM", title="Track (Cut-Ver.)"))
        session.add(DuelMapAssignment(beatmap_id=403, slot="NM1", state="HUMAN_APPROVED", revision_hash=d_cut, admitted=True))
        session.add(DuelMapAnalysis(revision_hash=d_cut, mods="NF", engine_version="t", feature_version=FEATURE_VERSION, model_version="none",
                                    stars=6.2, features={"effective": {"ar": 9.0, "cs": 4.0}, "length_seconds": 95.0}))

        # UNASSIGNED map with trimmed name and spiky strain still gets audited in queue
        d_wait = f"{404:032x}"
        session.add(DuelMapRevision(beatmap_id=404, beatmapset_id=4040, hash=d_wait, status="ok", ranked_status="ranked",
                                    mapper="WaitM", title="Track (Short-Ver.)"))
        session.add(DuelMapAssignment(beatmap_id=404, slot=None, state="UNASSIGNED", revision_hash=d_wait, admitted=True))
        session.add(DuelMapAnalysis(revision_hash=d_wait, mods="NF", engine_version="t", feature_version=FEATURE_VERSION, model_version="none",
                                    stars=5.9, features={"effective": {"ar": 9.0, "cs": 4.0}, "length_seconds": 120.0, "strain": {"peak_concentration": 3.2}}))
        await session.commit()

    cov = await desk.coverage(factory, 1)
    assert cov["grid"]["HD2"][desk.band_of(5.8)] == 1
    assert cov["grid"]["NM1"][desk.band_of(6.2)] == 1
    cell = await desk.coverage_cell(factory, 1, "HD2", desk.band_of(5.8))
    assert [(m["beatmap_id"], m["warnings"]) for m in cell] == [(401, ["ar_high", "spiky"])]
    assert [m["beatmap_id"] for m in await desk.coverage_cell(factory, 1, "NM1", desk.band_of(6.2))] == [2]
    inspected = await desk.inspect_map(factory, 1, 401)
    assert inspected["warnings"] == ["ar_high", "spiky"]

    tasks = await desk.queue(factory, 1)
    by_id = {t["map"]["beatmap_id"]: t for t in tasks}
    assert by_id[402]["reason"] == "uncertain_rules"
    assert by_id[402]["warnings"] == ["short"]
    assert 403 not in by_id
    assert by_id[404]["reason"] == "unassigned"
    assert by_id[404]["warnings"] == ["trimmed", "spiky"]
