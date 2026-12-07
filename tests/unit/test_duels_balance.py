from datetime import timedelta

import pytest
from sqlalchemy import func, select

from db.models.duel import (Duel, DuelAttempt, DuelAudit, DuelBalanceReview, DuelModelVersion, DuelParticipant, DuelPool, DuelPoolEntry,
                            DuelRole, DuelRound)
from db.models.duel_catalog import DuelMapAnalysis, DuelMapAssignment, DuelMapRevision
from db.models.player import Player
from services.duels import balance, generator, series, service, states, training
from services.duels.errors import DuelError
from services.duels.features import FEATURE_VERSION
from tests.unit.test_duels_series import Clock, _ban_all, _drafting, _play, _view, factory

async def _played_series(factory, clock):
    duel_id = await _drafting(factory, clock)
    await _ban_all(factory, clock, duel_id)
    await _play(factory, clock, duel_id, "A")
    return duel_id, await _view(factory, duel_id, 1)

async def test_feedback_belongs_to_participants_and_replaces_itself_with_history(factory):
    clock = Clock()
    duel_id, duel = await _played_series(factory, clock)
    slot = duel["rounds"][0]["slot"]
    first = await balance.feedback(factory, duel_id, 1, slot, "off", "hard", "fair", False, "mostly streams")
    assert first["played"] and first["version"] == 1
    again = await balance.feedback(factory, duel_id, 1, slot, "fits", "fine", None, False, None)
    assert again["version"] == 2 and again["map"]["voices"] == 1 and again["map"]["negatives"] == 0
    with pytest.raises(DuelError) as stranger:
        await balance.feedback(factory, duel_id, 9, slot, "off", None, None, False, None)
    assert stranger.value.code == "NOT_PARTICIPANT"
    with pytest.raises(DuelError):
        await balance.feedback(factory, duel_id, 1, slot, "terrible", None, None, False, None)
    banned = next(e["slot"] for e in duel["pool"]["entries"] if e["banned_by"])
    preview = await balance.feedback(factory, duel_id, 2, banned, "off", None, None, False, None)
    assert not preview["played"]
    assert preview["map"]["q_bad"] == pytest.approx((2 + 0.25) / (4 + 0.25))

def test_a_hard_map_is_not_a_wrong_slot():
    assert balance.cost_of(0.5) == 0.0 and balance.cost_of(0.9) == pytest.approx(0.2)

async def _voices(factory, beatmap, labels, played=True):
    async with factory() as session:
        for number, label in enumerate(labels):
            player = Player(id=100 + number, osu_user_id=10_000 + number, osu_username=f"voice{number}")
            session.add(player)
            await session.flush()
            duel = Duel(id=f"v{beatmap}-{number}", mode="direct", state=states.COMPLETED, rules_version="duels-v1", seed="s")
            session.add(duel)
            await session.flush()
            session.add(DuelParticipant(duel_id=duel.id, player_id=player.id, osu_user_id=player.osu_user_id, side="A"))
            pool = DuelPool(duel_id=duel.id, manifest_hash="m", catalog_version="c", analyzer_version="f", profile_versions={})
            session.add(pool)
            await session.flush()
            session.add(DuelPoolEntry(pool_id=pool.id, slot="NM2", beatmap_id=beatmap, revision_hash="r", mods=["NF"], metrics_snapshot={},
                                      review_state="confident"))
            round_ = DuelRound(duel_id=duel.id, ordinal=1, slot="NM2", state="done")
            session.add(round_)
            await session.flush()
            if played:
                session.add(DuelAttempt(round_id=round_.id, attempt_no=1, expected_mods=["NF"], validity="valid"))
            await session.commit()
        session.add(DuelMapAssignment(beatmap_id=beatmap, slot="NM2", state="AUTO_ASSIGNED", confidence=0.9, margin=0.3, admitted=True))
        await session.commit()
    for number, label in enumerate(labels):
        await balance.feedback(factory, f"v{beatmap}-{number}", 100 + number, "NM2", label, None, None, False, None)

async def test_three_independent_wrong_slot_votes_ask_for_a_review(factory):
    await _voices(factory, 777, ["off", "off", "off"])
    async with factory() as session:
        reviews = (await session.scalars(select(DuelBalanceReview))).all()
        assert [(r.beatmap_id, r.reason) for r in reviews] == [(777, "feedback")]
        assert (await session.get(DuelMapAssignment, 777)).state == "AUTO_ASSIGNED"

async def test_five_played_votes_mostly_against_take_the_map_out_until_review(factory):
    await _voices(factory, 778, ["off", "off", "off", "off", "off", "fits"])
    async with factory() as session:
        assert (await session.get(DuelMapAssignment, 778)).state == "QUARANTINED"
        assert await session.scalar(select(func.count()).select_from(DuelBalanceReview).where(DuelBalanceReview.decision.is_(None))) == 1

async def test_reviewing_needs_the_role_and_is_audited(factory):
    await _voices(factory, 779, ["off", "off", "off"])
    with pytest.raises(balance.Forbidden):
        await balance.review_map(factory, 1, 779, "REJECT", "not aim at all")
    async with factory() as session:
        (await session.get(Player, 1)).telegram_id = 555
        await session.commit()
    with pytest.raises(balance.Forbidden):
        await balance.grant(factory, 2, 2, balance.BALANCE_REVIEWER, "please")
    await balance.grant(factory, 1, 2, balance.BALANCE_REVIEWER, "trusted reviewer", owners=(555,))
    after = await balance.review_map(factory, 2, 779, "REJECT", "streams, not jumps")
    assert after["state"] == "REJECTED"
    with pytest.raises(balance.Forbidden):
        await balance.operator_cancel(factory, 2, "x", "reviewers do not cancel")
    async with factory() as session:
        rows = (await session.scalars(select(DuelAudit).order_by(DuelAudit.id))).all()
        audit = [(row.action, row.role) for row in rows]
        assert audit == [("grant", "OWNER"), ("map_reject", "BALANCE_REVIEWER")]
        assert rows[1].before["state"] != rows[1].after["state"] == "REJECTED", "the journal keeps what the map was before"
        assert (await session.scalar(select(DuelBalanceReview.decision))) == "REJECT"
    assert [r["beatmap_id"] for r in await balance.open_reviews(factory, 2)] == []

async def test_a_role_goes_to_the_player_by_osu_id_or_name_and_can_be_taken_back(factory):
    assert await balance.find_player(factory, "102") == 2
    assert await balance.find_player(factory, "TWO") == 2
    assert await balance.find_player(factory, "2") is None
    assert await balance.find_player(factory, "nobody") is None
    async with factory() as session:
        (await session.get(Player, 1)).telegram_id = 555
        await session.commit()
    await balance.grant(factory, 1, 2, balance.BALANCE_REVIEWER, "", owners=(555,))
    with pytest.raises(balance.Forbidden):
        await balance.revoke(factory, 2, 2, balance.BALANCE_REVIEWER, "")
    await balance.revoke(factory, 1, 2, balance.BALANCE_REVIEWER, "granted by mistake", owners=(555,))
    async with factory() as session:
        assert await session.get(DuelRole, (2, balance.BALANCE_REVIEWER)) is None
    with pytest.raises(DuelError):
        await balance.revoke(factory, 1, 2, balance.BALANCE_REVIEWER, "", owners=(555,))

async def test_bad_feedback_raises_a_map_s_price_in_the_generator():
    plain = generator.Candidate(1, 1, "m", "NM1", 5.0, "confident", 0.9, "r")
    disliked = generator.Candidate(2, 2, "m", "NM1", 5.0, "confident", 0.9, "r", feedback=0.2)
    profile = {slot: generator.Skill(5.0, 0.4) for slot in generator.SLOTS if slot != "TB"}
    first, second = (generator.cost(generator.parts(c, profile, profile, 0.0)) for c in (plain, disliked))
    assert second == pytest.approx(first + 0.2)

async def test_an_operator_fixes_a_stuck_round_from_the_official_game(factory):
    from services.duels.verifier import Budget

    clock = Clock()
    duel_id = await _drafting(factory, clock)
    await _ban_all(factory, clock, duel_id)
    duel = await _view(factory, duel_id, 1)
    _, side = series.turn_side(len(duel["draft"]))
    await series.draft(factory, duel_id, next(p["player"] for p in duel["participants"] if p["side"] == side),
                       [e["slot"] for e in duel["pool"]["entries"] if e["slot"] != "TB" and not e["banned_by"]][0], clock.op(), now=clock.tick())
    await series.round_configured(factory, duel_id, clock.tick())
    for player in (1, 2):
        await series.ready(factory, duel_id, player, clock.op(), now=clock.tick())
    await series.round_started(factory, duel_id, 900, clock.tick())
    await series.round_finished(factory, duel_id, clock.tick())
    async with factory() as session:
        (await session.get(Player, 1)).telegram_id = 555
        entry = await session.scalar(select(DuelPoolEntry).join(DuelPool, DuelPool.id == DuelPoolEntry.pool_id).where(
            DuelPool.duel_id == duel_id, DuelPoolEntry.slot == (await _view(factory, duel_id, 1))["rounds"][0]["slot"]))
        await session.commit()
    start = (clock.now + timedelta(seconds=1)).isoformat() + "Z"

    class Osu:
        async def get_match(self, match_id, after=None, limit=None):
            if after is not None:
                return {"events": []}
            return {"events": [{"id": 1, "game": {"id": 42, "beatmap_id": int(entry.beatmap_id), "mode": "osu", "mode_int": 0,
                                                  "scoring_type": "scorev2", "team_type": "head-to-head", "start_time": start,
                                                  "end_time": start, "mods": list(entry.mods),
                                                  "scores": [{"user_id": 101, "score": 5}, {"user_id": 102, "score": 9}]}}]}

    with pytest.raises(balance.Forbidden):
        await balance.manual_finalize(factory, 2, duel_id, 900, 42, "stuck", Osu(), Budget(per_minute=100))
    fixed = await balance.manual_finalize(factory, 1, duel_id, 900, 42, "the history call timed out", Osu(), Budget(per_minute=100),
                                          owners=(555,))
    assert fixed["rounds"][0]["winner"] == 2 and fixed["state"] == states.SELECTING
    with pytest.raises(DuelError):
        await balance.manual_finalize(factory, 1, duel_id, 900, 42, "again", Osu(), Budget(per_minute=100), owners=(555,))

async def _labelled(factory, count):
    from tests.unit.test_duels_analysis import _features

    async with factory() as session:
        for number in range(count):
            digest = f"{number:032x}"
            kind, slot = ("stream", "NM2") if number % 2 else ("jumps", "NM1")
            session.add(DuelMapRevision(beatmap_id=5000 + number, beatmapset_id=9000 + number, hash=digest, status="ok", ranked_status="ranked"))
            session.add(DuelMapAssignment(beatmap_id=5000 + number, slot=slot, state="HUMAN_APPROVED", revision_hash=digest, admitted=True))
            session.add(DuelMapAnalysis(revision_hash=digest, mods="NF", engine_version="t", feature_version=FEATURE_VERSION, model_version="m",
                                        stars=5.0, features=_features(kind, number)))
        await session.commit()

async def test_a_shadow_model_is_trained_only_with_enough_new_labels_and_published_by_a_person(factory):
    clock = Clock()
    await _labelled(factory, 20)
    assert await training.maybe_train(factory, clock.now, steps=60) is None
    await _labelled_more(factory)
    made = await training.maybe_train(factory, clock.now, steps=60)
    assert made is not None and await training.maybe_train(factory, clock.now + timedelta(hours=1), steps=60) is None
    async with factory() as session:
        shadow = await session.get(DuelModelVersion, made)
        assert made == "kamerton-1" and shadow.state == "shadow" and shadow.report["test"]["count"] > 0 and list(shadow.report["years"]) == ["queue"] and shadow.labels == 60
        (await session.get(Player, 1)).telegram_id = 555
        await session.commit()
    assert await balance.published(factory) is None
    await balance.publish(factory, 1, made, "beats the old one on held-out maps", owners=(555,))
    assert (await balance.published(factory)).version == made
    with pytest.raises(DuelError):
        await balance.delete_model(factory, 1, made, "in use", owners=(555,))
    with pytest.raises(DuelError):
        await balance.rollback(factory, 1, "nothing earlier", owners=(555,))
    await balance.train(factory, "kamerton-9", {}, {}, 0, clock.now)
    with pytest.raises(balance.Forbidden):
        await balance.delete_model(factory, 2, "kamerton-9", "not mine to delete")
    await balance.delete_model(factory, 1, "kamerton-9", "", owners=(555,))
    async with factory() as session:
        assert await session.get(DuelModelVersion, "kamerton-9") is None
        assert await training._number(session) == 10
    await balance.train(factory, "kamerton-10", {"paths": []}, {}, 0, clock.now)
    with pytest.raises(DuelError):
        await balance.publish(factory, 1, "kamerton-10", "built for another analyser", owners=(555,))
    assert (await balance.working_model(factory)).version == made
    async with factory() as session:
        (await session.get(DuelModelVersion, made)).body = {**(await session.get(DuelModelVersion, made)).body, "features": "features-v0"}
        await session.commit()
    assert await balance.working_model(factory) is None

async def test_training_on_the_same_maps_makes_no_new_version(factory):
    await _labelled(factory, 20)
    assert not await training.unchanged(factory)
    first = await training.train(factory, steps=20)
    assert first[0] == "kamerton-1" and await training.unchanged(factory)
    assert await training.train(factory, steps=20) is None
    await _labelled_more(factory)
    assert not await training.unchanged(factory)
    assert (await training.train(factory, steps=20))[0] == "kamerton-2"

async def test_two_trainings_at_once_make_one_version(factory):
    import asyncio

    await _labelled(factory, 20)
    first, second = await asyncio.gather(training.train(factory, steps=20), training.train(factory, steps=20))
    assert sorted([first is None, second is None]) == [False, True]
    assert (first or second)[0] == "kamerton-1"

async def _labelled_more(factory):
    from tests.unit.test_duels_analysis import _features

    async with factory() as session:
        for number in range(20, 60):
            digest = f"{number:032x}"
            kind, slot = ("stream", "NM2") if number % 2 else ("jumps", "NM1")
            session.add(DuelMapRevision(beatmap_id=5000 + number, beatmapset_id=9000 + number, hash=digest, status="ok", ranked_status="ranked"))
            session.add(DuelMapAssignment(beatmap_id=5000 + number, slot=slot, state="HUMAN_APPROVED", revision_hash=digest, admitted=True))
            session.add(DuelMapAnalysis(revision_hash=digest, mods="NF", engine_version="t", feature_version=FEATURE_VERSION, model_version="m",
                                        stars=5.0, features=_features(kind, number)))
        await session.commit()


async def test_add_map_accepts_hd_and_legacy_feature_version_maps_within_star_range(factory):
    from services.duels import balance, importer

    digest_old = "a" * 32
    digest_hd = "b" * 32
    async with factory() as session:
        session.add(DuelRole(player_id=1, role=balance.BALANCE_REVIEWER, granted_by=1))
        session.add(DuelMapRevision(beatmap_id=7001, beatmapset_id=70010, hash=digest_old, status="ok", ranked_status="ranked"))
        session.add(DuelMapAssignment(beatmap_id=7001, slot=None, state="UNASSIGNED", revision_hash=digest_old, admitted=True))
        session.add(DuelMapAnalysis(revision_hash=digest_old, mods="NF", engine_version="t", feature_version="features-v3", model_version="m", stars=6.2, features={}))
        session.add(DuelMapRevision(beatmap_id=7002, beatmapset_id=70020, hash=digest_hd, status="ok", ranked_status="ranked"))
        session.add(DuelMapAssignment(beatmap_id=7002, slot=None, state="UNASSIGNED", revision_hash=digest_hd, admitted=True))
        session.add(DuelMapAnalysis(revision_hash=digest_hd, mods="NF", engine_version="t", feature_version=FEATURE_VERSION, model_version="m", stars=6.0, features={}))
        session.add(DuelMapAnalysis(revision_hash=digest_hd, mods="NFHD", engine_version="t", feature_version=FEATURE_VERSION, model_version="m", stars=None, features={}))
        await session.commit()

    assert await importer._stars(None, 7002, "NFHD", 6.0) == pytest.approx(6.0)
    assert await importer._stars(None, 7002, "NFDT", 4.5) == pytest.approx(6.3)
    assert await importer._stars(None, 7002, "NFHR", 5.0) == pytest.approx(5.4)

    async def bring(bid: int):
        return "known", {"beatmap_id": bid, "status": "ranked", "stars": 6.1}

    added_old = await balance.add_map(factory, 1, 7001, "NM1", "", (1,), bring)
    assert added_old["outcome"] == "known"
    added_hd = await balance.add_map(factory, 1, 7002, "HD2", "", (1,), bring)
    assert added_hd["outcome"] == "known"


async def test_corpus_table_includes_map_settings_and_kamerton_guess(factory):
    from db.models.duel_catalog import DuelTrainingExample
    from services.duels import balance, corpus
    from tests.unit.test_duels_analysis import _features

    digest = "c" * 32
    feats = _features("jumps", 7)
    feats["effective"] = {"cs": 4.2, "ar": 9.3, "od": 8.8, "radius": 36.0, "rate": 1.0}
    feats["length_seconds"] = 185.4
    feats["patterns"] = {**feats.get("patterns", {}), "bpm": 182.0}
    async with factory() as session:
        session.add(DuelRole(player_id=1, role=balance.BALANCE_REVIEWER, granted_by=1))
        session.add(DuelMapRevision(beatmap_id=8001, beatmapset_id=80010, hash=digest, status="ok",
                                    title="Song", artist="Artist", version="Insane", mapper="Mapper"))
        session.add(DuelMapAnalysis(revision_hash=digest, mods="NF", engine_version="t", feature_version=FEATURE_VERSION,
                                    model_version="m", stars=6.15, features=feats))
        session.add(DuelTrainingExample(corpus_version=corpus.OWN_VERSION, source="own:Cup", year=2026, stage="Cup",
                                        original_slot="PENDING", beatmap_id=8001, beatmapset_id=80010,
                                        revision_hash=digest, normalized_label=corpus.EXCLUDED, conflict=False))
        await session.commit()

    cells = await balance.corpus_table(factory, 1, (1,))
    assert len(cells) == 1
    row = cells[0]["maps"][0]
    assert row["cs"] == pytest.approx(4.2)
    assert row["ar"] == pytest.approx(9.3)
    assert row["od"] == pytest.approx(8.8)
    assert row["bpm"] == pytest.approx(182.0)
    assert row["seconds"] == 185
    assert row["stars"] == pytest.approx(6.15)
    assert row["guess"] == []


async def test_corpus_cache_scope_own_reuses_known_maps_and_warms_missing(factory, tmp_path):
    from db.models.duel_catalog import DuelTrainingExample
    from services.duels import balance, corpus, importer
    from tests.unit.test_duels_import import _map

    digest = "d" * 32
    async with factory() as session:
        session.add(DuelRole(player_id=1, role=balance.BALANCE_REVIEWER, granted_by=1))
        # Reference OWC map should be excluded from scope="own"
        session.add(DuelTrainingExample(corpus_version=corpus.CORPUS_VERSION, source="owc", year=2025, stage="finals",
                                        original_slot="NM1", beatmap_id=9001, beatmapset_id=90010,
                                        normalized_label="NM1", conflict=False))
        # Already known map in DB with all analysed mods
        session.add(DuelMapRevision(beatmap_id=9002, beatmapset_id=90020, hash=digest, status="ok",
                                    title="Cached Song", artist="Cached Artist", version="Extra", mapper="Mapper"))
        for mods in importer.ANALYSED:
            session.add(DuelMapAnalysis(revision_hash=digest, mods=mods, engine_version="t", feature_version=FEATURE_VERSION,
                                        model_version="m", stars=6.4 if mods == "NF" else None,
                                        features={"effective": {"cs": 4.0, "ar": 9.5, "od": 9.0, "radius": 36.0, "rate": 1.0}, "length_seconds": 150.0}))
        await session.commit()

    # Adding tournament reuses revision_hash + beatmapset_id for 9002 immediately
    await balance.add_tournament(factory, 1, "Spring Cup", 2026, "NM1 9002\nNM2 9003", "test", (1,))
    own_cells = await balance.corpus_table(factory, 1, (1,), scope="own")
    all_cells = await balance.corpus_table(factory, 1, (1,), scope="all")
    assert len(own_cells) == 2 and len(all_cells) == 3
    by_id = {m["beatmap_id"]: m for cell in own_cells for m in cell["maps"]}
    assert by_id[9002]["file"] is True and by_id[9002]["beatmapset_id"] == 90020 and by_id[9002]["stars"] == pytest.approx(6.4)
    assert by_id[9003]["file"] is False

    # Warm batches fetches only 9003, extracts BeatmapSetID from .osu and stars from osu API
    raw_9003 = _map(9003, 40).replace(b"BeatmapID:9003", b"BeatmapID:9003\nBeatmapSetID:90030")
    asked = []

    async def fetch(address):
        asked.append(address)
        return raw_9003 if address.endswith("/osu/9003") else None

    class FakeOsu:
        async def get_beatmap_attributes(self, bid, mods):
            return {"star_rating": 6.85} if bid == 9003 else None

    warmed = await importer.warm_batches(factory, fetch, str(tmp_path), osu=FakeOsu(), pause=0, report=lambda _: None)
    assert warmed == {"filed": 1}
    assert any(addr.endswith("/osu/9003") for addr in asked) and not any("9002" in addr for addr in asked)

    # Cache automatically invalidates after warm_batches and returns full metadata for 9003
    fresh = await balance.corpus_table(factory, 1, (1,), scope="own")
    by_id = {m["beatmap_id"]: m for cell in fresh for m in cell["maps"]}
    assert by_id[9003]["file"] is True
    assert by_id[9003]["beatmapset_id"] == 90030
    assert by_id[9003]["stars"] == pytest.approx(6.85)

    # Second warm_batches does zero network requests
    asked.clear()
    assert await importer.warm_batches(factory, fetch, str(tmp_path), osu=FakeOsu(), pause=0, report=lambda _: None) == {}
    assert asked == []


async def test_add_map_refreshes_stale_hr_stars_and_accepts_precision_map_in_5_to_5_5(factory):
    from db.models.duel_catalog import DuelMapAnalysis, DuelMapAssignment, DuelMapRevision
    from services.duels import balance

    digest = "e" * 32
    async with factory() as session:
        session.add(DuelRole(player_id=1, role=balance.BALANCE_REVIEWER, granted_by=1))
        session.add(DuelMapRevision(beatmap_id=7100, beatmapset_id=71000, hash=digest, status="ok", ranked_status="ranked"))
        session.add(DuelMapAssignment(beatmap_id=7100, slot=None, state="UNASSIGNED", revision_hash=digest, admitted=True))
        session.add(DuelMapAnalysis(revision_hash=digest, mods="NF", engine_version="t", feature_version=FEATURE_VERSION, model_version="m", stars=4.30, features={}))
        # Stale fallback estimate (4.30 * 1.08 = 4.644) stored earlier when attributes lookup failed
        session.add(DuelMapAnalysis(revision_hash=digest, mods="NFHR", engine_version="t", feature_version=FEATURE_VERSION, model_version="m", stars=4.644, features={}))
        await session.commit()

    class FakeOsu:
        async def get_beatmap_attributes(self, bid, mods):
            return {"star_rating": 5.38} if bid == 7100 and mods == 16 else None

    async def bring(bid: int):
        return "known", {"beatmap_id": bid, "status": "ranked", "stars": 4.30}

    added = await balance.add_map(factory, 1, 7100, "HR2", "precision HR", (1,), bring, osu=FakeOsu())
    assert added["outcome"] == "known"
    async with factory() as session:
        hr_row = await session.scalar(select(DuelMapAnalysis).where(DuelMapAnalysis.revision_hash == digest, DuelMapAnalysis.mods == "NFHR"))
        held = await session.get(DuelMapAssignment, 7100)
    assert hr_row.stars == pytest.approx(5.38)
    assert held.slot == "HR2" and held.state == "HUMAN_APPROVED"
