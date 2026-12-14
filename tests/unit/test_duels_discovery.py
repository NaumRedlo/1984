from dataclasses import replace
from types import SimpleNamespace

import pytest
from sqlalchemy import func, select

from db.models.duel_catalog import DuelMapAssignment, DuelMapRevision, DuelTrainingExample
from services.duels import discovery, generator, mirrors
from services.duels.generator import Candidate, Skill
from services.duels.rules import SLOTS
from tests.unit.test_duels_import import Osu, _map, factory

class Model:
    version = "fixture-model"

    def predict(self, features, base_ar, hr_cs, views, **kwargs):
        assert "NFDT" in views and "NFHR" in views
        return SimpleNamespace(slot="DT1", probability=0.91, margin=0.4)


def candidates(each=1):
    return [Candidate(n, n, f"mapper{n}", slot, 5.5, "human", 1.0, f"{n:032x}")
            for n, slot in enumerate([slot for slot in SLOTS for _ in range(each)], start=1)]

@pytest.mark.parametrize("count", [4, 5])
def test_mixed_pools_keep_the_quota_even_when_catalogue_maps_score_better(count):
    known = candidates(3)
    new = [replace(c, beatmap_id=c.beatmap_id + 100, beatmapset_id=c.beatmapset_id + 100, mapper=f"new{c.beatmap_id}",
                   source="model", level="confident", confidence=0.81) for c in known]
    skills = {slot: Skill(5.5, 0.5) for slot in SLOTS}
    result = generator.generate(known + new, skills, skills, "mixed", generated_count=count)
    assert result.status == "ready"
    assert len(result.entries) == 9
    assert sum(c.candidate.source == "model" for c in result.entries) == count
    assert result == generator.generate(known + new, skills, skills, "mixed", generated_count=count)


def test_a_shortage_of_new_maps_does_not_silently_become_an_all_catalogue_pool():
    skills = {slot: Skill(5.5, 0.5) for slot in SLOTS}
    assert generator.generate(candidates(), skills, skills, "mixed", generated_count=4).status == "unavailable"


async def test_discovered_maps_use_modded_stars_without_catalogue_admission(factory, tmp_path, monkeypatch):
    async def fetch(*args):
        return "fixture", _map(91)
    monkeypatch.setattr(mirrors, "fetch_osu", fetch)
    entry = dict(beatmap_id=91, beatmapset_id=9, status="ranked", length=120, stars=5.0)
    candidate = await discovery.inspect(factory, None, Osu(), str(tmp_path), entry, Model())
    assert (candidate.beatmap_id, candidate.slot, candidate.stars, candidate.source) == (91, "DT1", 6.5, "model")
    async with factory() as session:
        assert await session.scalar(select(func.count()).select_from(DuelMapAssignment)) == 0
        assert await session.scalar(select(func.count()).select_from(DuelMapRevision)) == 1
    assert await discovery.cached(factory, Model(), set()) == [candidate]
    async with factory() as session:
        session.add(DuelMapAssignment(beatmap_id=91, state="QUARANTINED", admitted=False))
        session.add(DuelTrainingExample(beatmap_id=92, corpus_version="fixture", source="batch", year=0,
                                       stage="batch", original_slot="DT1"))
        await session.commit()
        blocked = await discovery.excluded(session)
    assert {91, 92} <= blocked
    assert await discovery.cached(factory, Model(), blocked) == []
    assert await discovery.inspect(factory, None, Osu(), str(tmp_path), entry, Model()) is None


@pytest.mark.parametrize("slot,probability,margin", [(None, 0.99, 0.9), ("DT1", 0.7, 0.4), ("DT1", 0.9, 0.1), ("FM3", 0.99, 0.9)])
def test_unseen_maps_require_confident_in_distribution_predictions(slot, probability, margin):
    class Refusing(Model):
        def predict(self, *args, **kwargs):
            return SimpleNamespace(slot=slot, probability=probability, margin=margin)
    revision = SimpleNamespace(status="ok", ranked_status="ranked")
    analysis = SimpleNamespace(features={"effective": {"ar": 9, "cs": 5.2}}, stars=6.5)
    assert discovery.predicted(Refusing(), revision, {"NF": analysis, "NFHR": analysis, "NFDT": analysis}) is None


@pytest.mark.parametrize("title,version,raw,played", [("Song", "Insane", "", True), ("Song (TV Size)", "Insane", "", False),
                                                      ("Song (Short Ver.)", "Insane", "", False), ("Song", "Insane", "tv size", False)])
def test_an_unseen_map_goes_unreviewed_only_with_a_name_that_raises_no_doubt(title, version, raw, played):
    class Sure(Model):
        version = "slots-test"

        def predict(self, *args, **kwargs):
            return SimpleNamespace(slot="DT1", probability=0.95, margin=0.9)
    revision = SimpleNamespace(status="ok", ranked_status="ranked", title=title, version=version, tags={"raw": raw}, beatmap_id=7, beatmapset_id=70, mapper="Meg", hash="a" * 32)
    analysis = SimpleNamespace(features={"effective": {"ar": 9, "cs": 5.2}}, stars=6.5)
    assert (discovery.predicted(Sure(), revision, {"NF": analysis, "NFHR": analysis, "NFDT": analysis}) is not None) is played


@pytest.mark.parametrize("slot,ar,cs,length,peak,allowed", [
    ("DT1", 9.0, 4.0, 120.0, 1.7, True),
    ("DT1", 9.0, 4.0, 90.0, 1.7, False),
    ("TB", 9.0, 4.0, 160.0, 1.7, False),
    ("HD2", 8.7, 4.0, 140.0, 1.7, False),
    ("HR2", 9.0, 5.8, 140.0, 1.7, False),
    ("NM1", 9.0, 4.0, 140.0, 3.0, False),
])
def test_unseen_maps_enforce_deterministic_slot_rules_and_populate_peak(slot, ar, cs, length, peak, allowed):
    class Sure(Model):
        version = "slots-test"

        def predict(self, *args, **kwargs):
            return SimpleNamespace(slot=slot, probability=0.95, margin=0.9)

    revision = SimpleNamespace(status="ok", ranked_status="ranked", title="Clean", version="Insane",
                             tags={"raw": ""}, beatmap_id=8, beatmapset_id=80, mapper="Meg", hash="b" * 32)
    plain = SimpleNamespace(features={"effective": {"ar": ar, "cs": 4.0}, "length_seconds": length,
                                      "strain": {"peak_concentration": peak}}, stars=5.8)
    hr = SimpleNamespace(features={"effective": {"ar": 10.0, "cs": cs}}, stars=6.2)
    slotted = SimpleNamespace(features=plain.features, stars=6.4)
    found = discovery.predicted(Sure(), revision, {"NF": plain, "NFHR": hr, "NFHD": slotted, "NFDT": slotted})
    assert (found is not None) is allowed
    if found is not None:
        assert found.peak_ratio == pytest.approx(peak)


async def test_inspect_rejects_doubted_and_short_for_predicted_slot(factory, tmp_path, monkeypatch):
    async def fetch(*args):
        return "fixture", _map(93)

    monkeypatch.setattr(mirrors, "fetch_osu", fetch)
    doubted_entry = dict(beatmap_id=93, beatmapset_id=93, status="ranked", length=120, stars=5.0, title="Song [Short-Ver]")
    assert await discovery.inspect(factory, None, Osu(), str(tmp_path), doubted_entry, Model()) is None

    short_entry = dict(beatmap_id=94, beatmapset_id=94, status="ranked", length=90, stars=5.0, title="Clean")
    assert await discovery.inspect(factory, None, Osu(), str(tmp_path), short_entry, Model()) is None


async def test_candidates_prioritize_deficit_slots_before_populated_slots(factory, monkeypatch):
    from services.duels import balance

    cached_rows = [
        Candidate(100 + i, 100 + i, f"m{i}", "DT1", 6.0, "confident", 0.95, f"{100 + i:032x}", source="model")
        for i in range(4)
    ]

    async def fake_working_model(_factory):
        return Model()

    async def fake_cached(_factory, _model, _blocked):
        return list(cached_rows)

    queried_ranges = []

    async def fake_search(fetch, status, offset, limit, least, most, text=""):
        queried_ranges.append((least, most))
        return "mirror", [], 0

    monkeypatch.setattr(balance, "working_model", fake_working_model)
    monkeypatch.setattr(discovery, "cached", fake_cached)
    monkeypatch.setattr(mirrors, "search", fake_search)

    aims = {"DT1": 6.0, "NM3": 5.5}
    await discovery.candidates(factory, Osu(), aims, seed="prio-seed")
    assert queried_ranges, "expected discovery to search for missing slots"
    first_low, first_high = queried_ranges[0]
    assert first_low <= 5.5 <= first_high, "slot with 0 cached maps (NM3) must be queried before DT1 (4 cached maps)"
