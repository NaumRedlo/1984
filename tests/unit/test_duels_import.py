import hashlib
import io
import json
import zipfile

import pytest
import pytest_asyncio
from sqlalchemy import select
from sqlalchemy.ext.asyncio import async_sessionmaker, create_async_engine
from sqlalchemy.pool import NullPool

import db.models
from db.database import Base
from db.models.duel_catalog import DuelMapAnalysis, DuelMapAssignment, DuelMapRevision
from services.duels import importer, kamerton, mirrors, training

HEAD = """osu file format v14

[General]
Mode: 0

[Metadata]
Title:Example Song
Creator:Meg
BeatmapID:{beatmap_id}

[Difficulty]
HPDrainRate:5
CircleSize:4
OverallDifficulty:8
ApproachRate:9
SliderMultiplier:1.4
SliderTickRate:1

[TimingPoints]
0,250,4,2,0,60,1,0

[HitObjects]
"""

def _map(beatmap_id: int, count: int = 40) -> bytes:
    objects = [f"{100 + (37 * i) % 300},{100 + (53 * i) % 200},{1000 + 120 * i},1,0,0:0:0:0:" for i in range(count)]
    return (HEAD.format(beatmap_id=beatmap_id) + "\n".join(objects) + "\n").encode()

def _archive(files: dict[str, bytes]) -> bytes:
    buffer = io.BytesIO()
    with zipfile.ZipFile(buffer, "w") as bundle:
        for name, raw in files.items():
            bundle.writestr(name, raw)
    return buffer.getvalue()

def _set(set_id: int, maps: list[tuple[int, float, str, int, bytes]]) -> dict:
    return {"id": set_id, "artist": "Artist", "title": f"Song {set_id}", "creator": "Meg", "status": "ranked",
            "beatmaps": [{"id": beatmap_id, "difficulty_rating": stars, "mode": mode, "status": "ranked", "version": "Extra",
                          "total_length": length, "max_combo": 40, "checksum": hashlib.md5(raw, usedforsecurity=False).hexdigest(), "convert": False}
                         for beatmap_id, stars, mode, length, raw in maps]}

class Osu:
    def __init__(self):
        self.asked = []

    async def get_beatmap_attributes(self, beatmap_id, mods=None, ruleset=0):
        self.asked.append((beatmap_id, mods))
        return {"star_rating": 5.0 + {8: 0.1, 16: 0.4, 64: 1.5}[mods]}

@pytest_asyncio.fixture
async def factory(tmp_path):
    engine = create_async_engine(f"sqlite+aiosqlite:///{tmp_path / 'import.db'}", poolclass=NullPool)
    async with engine.begin() as conn:
        await conn.run_sync(Base.metadata.create_all)
    yield async_sessionmaker(engine, expire_on_commit=False)
    await engine.dispose()

@pytest.fixture(autouse=True)
def rested():
    mirrors.resting.clear()
    yield
    mirrors.resting.clear()

def test_search_keeps_standard_maps_in_range_and_only_ranked_ones_are_filed():
    raw = _map(1)
    body = json.dumps([_set(10, [(1, 5.5, "osu", 120, raw), (2, 3.0, "osu", 120, raw), (3, 5.5, "mania", 120, raw)]),
                       {**_set(11, [(4, 6.0, "osu", 120, raw)]), "status": "loved",
                        "beatmaps": [{**_set(11, [(4, 6.0, "osu", 120, raw)])["beatmaps"][0], "status": "loved"}]}]).encode()
    found = mirrors.read_search(body, 4.0, 8.0)
    assert [entry["beatmap_id"] for entry in found] == [1, 4]
    assert [entry["beatmap_id"] for entry in found if importer.suitable(entry)] == [1]
    assert mirrors.read_search(b"not json", 4.0, 8.0) == []

async def test_a_failing_mirror_rests_and_the_next_one_answers():
    asked = []
    raw = _map(7)

    async def fetch(address):
        asked.append(address)
        if "osu.direct" in address:
            raise OSError("down")
        return _archive({"a.osu": raw})

    assert await mirrors.fetch_osu(fetch, 70, 7, hashlib.md5(raw).hexdigest(), clock=lambda: 0.0) == ("beatconnect.io", raw)
    asked.clear()
    assert await mirrors.fetch_osu(fetch, 70, 7, None, clock=lambda: 1.0) == ("beatconnect.io", raw)
    assert all("osu.direct" not in address for address in asked)
    assert all("osu.ppy.sh" not in address for address in asked)
    asked.clear()
    await mirrors.fetch_osu(fetch, 70, 7, None, clock=lambda: mirrors.REST + 1)
    assert any("osu.direct" in address for address in asked)

async def test_an_old_map_without_its_id_is_checked_by_the_mirror_checksum():
    old = b"osu file format v8\n\n[General]\nAudioFilename: a.mp3\n"
    other = b"osu file format v8\n\n[General]\nAudioFilename: b.mp3\n"
    asked = []

    async def fetch(address):
        asked.append(address)
        if "api/v2/b/58970" in address:
            return json.dumps({"id": 58970, "beatmapset_id": 16457, "checksum": hashlib.md5(old).hexdigest()}).encode()
        if "osu.direct/api/osu/58970" in address:
            return other
        if "beatconnect.io/b/16457" in address:
            return _archive({"other.osu": other, "old.osu": old})
        return None

    assert await mirrors.fetch_osu(fetch, 0, 58970, None, clock=lambda: mirrors.REST * 10) == ("beatconnect.io", old)

    async def gone(address):
        if "api/v2/b/" in address:
            return json.dumps({"id": 4384670, "beatmapset_id": 2091789, "checksum": "f" * 32}).encode()
        if "/d/2091789" in address:
            return _archive({"a.osu": _map(4478118)})
        return None

    assert await mirrors.fetch_osu(gone, 0, 4384670, None, clock=lambda: mirrors.REST * 10) is None

async def test_discovery_files_ranked_maps_with_stars_for_every_slot_mod(factory, tmp_path):
    good, short = _map(1), _map(2)
    sets = [_set(10, [(1, 5.5, "osu", 150, good), (2, 5.6, "osu", 30, short)])]

    async def fetch(address):
        if "search" in address:
            return json.dumps(sets if "offset=0" in address else []).encode()
        if "osu.direct/api/osu/1" in address:
            return good
        return None

    osu = Osu()
    seen = []
    counted = await importer.discover(factory, fetch, osu, str(tmp_path / "osu"), 4.0, 8.0, pages=3, amount=1, pause=0, report=seen.append)
    assert counted == {"unassigned": 1}
    async with factory() as session:
        revision = await session.scalar(select(DuelMapRevision))
        analyses = {row.mods: row.stars for row in (await session.scalars(select(DuelMapAnalysis))).all()}
        assignment = await session.get(DuelMapAssignment, 1)
    assert (revision.beatmap_id, revision.status, revision.source, revision.max_combo) == (1, "ok", "osu.direct", 40)
    assert (revision.title, revision.artist, revision.version) == ("Song 10", "Artist", "Extra")
    assert analyses == {"NF": 5.5, "NFDT": 6.5, "NFHD": 5.1, "NFHR": 5.4}
    assert (assignment.slot, assignment.state, assignment.admitted) == (None, "UNASSIGNED", True)
    assert sorted(mods for _, mods in osu.asked) == [8, 16, 64]
    assert (tmp_path / "osu" / f"{hashlib.md5(good).hexdigest()}.osu").exists()
    again = await importer.discover(factory, fetch, osu, str(tmp_path / "osu"), 4.0, 8.0, pages=1, amount=1, pause=0, report=seen.append)
    assert again == {"known": 1}

async def test_a_published_model_proposes_a_slot_on_import(factory, tmp_path):
    from services.duels.slot_model import Prediction

    raw = _map(5)

    class Model:
        version = "slots-test"

        def predict(self, features, base_ar, hr_cs, views=None):
            assert features["mods"] == "NF" and base_ar == 9
            return Prediction("NM1", 0.9, 0.5, {"NM1": 0.9}, False)

    async def fetch(address):
        return raw if "/osu/5" in address else None

    entry = {"beatmap_id": 5, "beatmapset_id": 50, "checksum": hashlib.md5(raw).hexdigest(), "stars": 5.0, "status": "ranked",
             "mapper": "Meg", "length": 100, "max_combo": 40}
    assert await importer.ingest(factory, fetch, Osu(), entry, str(tmp_path), Model()) == "proposed NM1"
    async with factory() as session:
        assignment = await session.get(DuelMapAssignment, 5)
    assert (assignment.slot, assignment.state) == ("NM1", "AUTO_ASSIGNED")

async def test_a_broken_file_is_quarantined_not_offered(factory, tmp_path):
    raw = b"osu file format v14\n\n[General]\nMode: 0\n\n[Metadata]\nBeatmapID:6\n"

    async def fetch(address):
        return raw if "/osu/6" in address else None

    entry = {"beatmap_id": 6, "beatmapset_id": 60, "checksum": None, "stars": 5.0, "status": "ranked", "length": 100}
    assert await importer.ingest(factory, fetch, Osu(), entry, str(tmp_path)) == "parse_failed"
    async with factory() as session:
        revision = await session.scalar(select(DuelMapRevision))
        assignment = await session.get(DuelMapAssignment, 6)
    assert revision.status == "quarantined" and assignment.admitted is False

def _described(beatmap_id: int, raw: bytes, status: str = "graveyard", mode="osu", length: int = 120, stars: float = 5.2) -> bytes:
    return json.dumps({"id": beatmap_id, "beatmapset_id": beatmap_id * 10, "mode": mode, "status": status, "total_length": length,
                       "difficulty_rating": stars, "version": "Lonely", "max_combo": 40,
                       "beatmapset": {"title": "Graveyard Song", "artist": "Artist", "creator": "Meg", "status": status}}).encode()

async def test_one_map_is_described_by_the_mirror_and_checked_before_import(factory, tmp_path):
    raw = _map(9)
    answers = {"api/v2/b/9": _described(9, raw), "/osu/9": raw, "api/v2/b/10": _described(10, raw, mode="mania"),
               "api/v2/b/11": _described(11, raw, length=30)}

    async def fetch(address):
        return next((body for part, body in answers.items() if part in address), None)

    outcome, entry = await importer.ingest_one(factory, fetch, Osu(), 9, str(tmp_path))
    assert (outcome, entry["beatmapset_id"], entry["status"], entry["title"]) == ("unassigned", 90, "graveyard", "Graveyard Song")
    assert (await importer.ingest_one(factory, fetch, Osu(), 10, str(tmp_path)))[0] == "not_standard"
    assert (await importer.ingest_one(factory, fetch, Osu(), 11, str(tmp_path)))[0] == "length"
    assert await importer.ingest_one(factory, fetch, Osu(), 12, str(tmp_path)) == ("not_found", None)
    async with factory() as session:
        revision = await session.scalar(select(DuelMapRevision))
    assert (revision.beatmap_id, revision.ranked_status, revision.status) == (9, "graveyard", "ok")

async def test_a_reviewer_adds_one_map_and_an_unranked_one_plays_only_with_a_person_s_slot(factory, tmp_path):
    from db.models.duel import DuelAudit, DuelRole
    from db.models.player import Player
    from services.duels import balance, catalog

    first, second = _map(21), _map(22)
    easy = _map(24)
    answers = {"api/v2/b/21": _described(21, first), "/osu/21": first, "api/v2/b/22": _described(22, second, status="loved"), "/osu/22": second,
               "api/v2/b/24": _described(24, easy, stars=3.0), "/osu/24": easy}

    async def fetch(address):
        return next((body for part, body in answers.items() if part in address), None)

    brought = []

    async def bring(beatmap_id):
        brought.append(beatmap_id)
        return await importer.ingest_one(factory, fetch, Osu(), beatmap_id, str(tmp_path))

    async with factory() as session:
        session.add_all([Player(id=1, osu_user_id=101, osu_username="one"), Player(id=2, osu_user_id=102, osu_username="two")])
        await session.flush()
        session.add(DuelRole(player_id=1, role=balance.BALANCE_REVIEWER))
        await session.commit()
    with pytest.raises(balance.Forbidden):
        await balance.add_map(factory, 2, 21, "NM2", "not a reviewer", (), bring)
    with pytest.raises(catalog.CatalogRefusal) as unknown:
        await balance.add_map(factory, 1, 21, "XX9", "no such slot", (), bring)
    assert unknown.value.code == "UNKNOWN_SLOT" and brought == []
    with pytest.raises(catalog.CatalogRefusal) as missing:
        await balance.add_map(factory, 1, 23, None, "not on any mirror", (), bring)
    assert missing.value.code == "MAP_NOT_FOUND"
    assert await balance.add_map(factory, 1, 21, "NM2", "a fine graveyard aim map", (), bring) == {"outcome": "unassigned", "status": "graveyard"}
    assert await balance.add_map(factory, 1, 22, None, "let Kamerton look", (), bring) == {"outcome": "unassigned", "status": "loved"}
    async with factory() as session:
        rows = {row.beatmap_id: row for row in (await session.scalars(select(DuelMapAssignment))).all()}
        revisions = {row.beatmap_id: row for row in (await session.scalars(select(DuelMapRevision))).all()}
        audit = [(row.action, row.target) for row in (await session.scalars(select(DuelAudit).order_by(DuelAudit.id))).all()]
    assert (rows[21].slot, rows[21].state) == ("NM2", catalog.HUMAN_APPROVED)
    assert catalog.playable(rows[21], revisions[21]) == "human"
    assert (rows[22].slot, rows[22].state) == (None, catalog.UNASSIGNED)
    rows[22].slot, rows[22].state, rows[22].confidence, rows[22].margin = "NM1", catalog.AUTO_ASSIGNED, 0.95, 0.5
    assert catalog.playable(rows[22], revisions[22]) is None, "a model alone never plays a map that is not ranked"
    assert audit == [("map_add", "21"), ("map_approve", "21"), ("map_add", "22")]
    assert await balance.add_map(factory, 1, 21, "NM3", "moved after a second look", (), bring) == {"outcome": "unassigned", "status": "graveyard"}
    async with factory() as session:
        assert (await session.get(DuelMapAssignment, 21)).slot == "NM3"
    await balance.review_map(factory, 1, 22, "REJECT", "not a duel map")
    async with factory() as session:
        assert (await session.get(DuelMapAssignment, 22)).state == catalog.REJECTED
    with pytest.raises(catalog.CatalogRefusal) as stays:
        await balance.review_map(factory, 1, 22, "APPROVE", "approving straight away is still refused")
    assert stays.value.code == "REJECTED_STAYS"
    with pytest.raises(catalog.CatalogRefusal) as never_rejected:
        await balance.review_map(factory, 1, 21, "RESTORE", "this one was never rejected")
    assert never_rejected.value.code == "NOT_REJECTED"
    await balance.review_map(factory, 1, 22, "RESTORE", "restored from the journal")
    async with factory() as session:
        assert (await session.get(DuelMapAssignment, 22)).state == catalog.UNASSIGNED
    await balance.review_map(factory, 1, 22, "REJECT", "rejected again")
    assert await balance.add_map(factory, 1, 22, "NM1", "brought back by its link", (), bring) == {"outcome": "unassigned", "status": "loved"}
    async with factory() as session:
        back = await session.get(DuelMapAssignment, 22)
        assert (back.slot, back.state) == ("NM1", catalog.HUMAN_APPROVED)
        audit = [row.action for row in (await session.scalars(select(DuelAudit).order_by(DuelAudit.id))).all()]
    assert audit[-3:] == ["map_add", "map_restore", "map_approve"], "a restored map leaves its trace in the journal"
    with pytest.raises(catalog.CatalogRefusal) as easy_nm:
        await balance.add_map(factory, 1, 24, "NM1", "too easy without mods", (), bring)
    assert easy_nm.value.code == "STARS_RANGE"
    assert (await balance.add_map(factory, 1, 24, "DT1", "with DT it is 6.5", (), bring))["outcome"] in ("known", "unassigned")
    async with factory() as session:
        assert (await session.get(DuelMapAssignment, 24)).slot == "DT1"

def test_the_catalogue_holds_five_to_ten_stars_and_nothing_else():
    from services.duels.rules import in_catalogue
    assert [in_catalogue(stars) for stars in (4.99, 5.0, 7.3, 10.0, 10.01, None)] == [False, True, True, True, False, False]

WIKI_PAGE = """# osu! World Cup 2023

## Mappools

### Grand Finals

**[Download the mappack here](https://packs.ppy.sh/P231.zip)**

- No Mod
  1. [A - B (C) \\[D\\]](https://osu.ppy.sh/beatmapsets/10#osu/1)
  2. [A - B (C) \\[E\\]](https://osu.ppy.sh/beatmapsets/20#osu/2)
  5. [A - B (C) \\[F\\]](https://osu.ppy.sh/beatmapsets/30#osu/3)
- Hidden
  2. [A - B (C) \\[G\\]](https://osu.ppy.sh/beatmapsets/40#osu/4)
- Flashlight
  1. [A - B (C) \\[H\\]](https://osu.ppy.sh/beatmapsets/50#osu/5)
- Tiebreaker
  1. **[A - B (C) \\[I\\]](https://osu.ppy.sh/beatmapsets/60#osu/6)**

## Match results

- No Mod
  1. [A - B (C) \\[X\\]](https://osu.ppy.sh/beatmapsets/70#osu/7)
"""

def test_wiki_pools_become_slots_and_foreign_slots_become_negatives():
    from services.duels import corpus

    found = corpus.read_wiki(WIKI_PAGE, 2023, "wiki")
    assert [(e.stage, e.original_slot, e.beatmap_id, e.beatmapset_id) for e in found] == [
        ("grand finals", "NM1", 1, 10), ("grand finals", "NM2", 2, 20), ("grand finals", "NM5", 3, 30),
        ("grand finals", "HD2", 4, 40), ("grand finals", "FL1", 5, 50), ("grand finals", "TB", 6, 60)]
    assert [corpus.label(e.original_slot) for e in found] == ["NM1", "NM2", "NM5", "HD2", None, "TB"], "Flashlight is no catalogue slot"
    assert (corpus.label("FM4"), corpus.label("HD4"), corpus.label("HR4"), corpus.label("DT4"), corpus.label("FM3"), corpus.label("NM7")) == (
        None, None, None, None, "FM3", "NM7"
    ), "retired 4th mod slots are no slots at all"

async def test_the_corpus_is_filed_apart_from_the_catalogue_and_trains_a_shadow_model(factory, tmp_path):
    from db.models.duel import DuelModelVersion

    files = {i: _map(i, 30 + 5 * i) for i in range(1, 7)}

    async def fetch(address):
        if "osu-wiki" in address:
            return WIKI_PAGE.replace("2023", "2021").encode() if "/2021/" in address else None
        for number, raw in files.items():
            if address.endswith(f"/osu/{number}"):
                return raw
        return None

    counted = await importer.load_corpus(factory, fetch, str(tmp_path), years=(2021,), pause=0, report=lambda text: None)
    assert counted == {"filed": 6}
    async with factory() as session:
        examples = (await session.scalars(select(db.models.duel_catalog.DuelTrainingExample))).all()
        assignments = (await session.scalars(select(DuelMapAssignment))).all()
        analyses = (await session.scalars(select(DuelMapAnalysis))).all()
    assert {e.original_slot: (e.normalized_label, e.mods) for e in examples}["HD2"] == ("HD2", "NFHD")
    assert assignments == [] and len(analyses) == 6 * len(importer.ANALYSED)
    again = await importer.load_corpus(factory, fetch, str(tmp_path), years=(2021,), pause=0, report=lambda text: None)
    assert again == {"filed": 6}
    rows = await kamerton.corpus_examples(factory)
    assert sorted(row.slot for row in rows) == ["HD2", "NM1", "NM2", "NM5", "TB"], "FL1 has no skills in Kamerton yet, so it is not learned or counted"
    from services.duels.slot_model import seen_vector, vector
    hidden = next(row for row in rows if row.slot == "HD2")
    async with factory() as session:
        example = next(e for e in (await session.scalars(select(db.models.duel_catalog.DuelTrainingExample))).all() if e.original_slot == "HD2")
        plain = await session.scalar(select(DuelMapAnalysis).where(DuelMapAnalysis.revision_hash == example.revision_hash, DuelMapAnalysis.mods == "NF"))
    seen = seen_vector(hidden.plain, hidden.views)
    assert seen[:len(vector(plain.features))] == vector(plain.features) and len(seen) > len(vector(plain.features))
    version, found = await training.train(factory, steps=20)
    assert version == "kamerton-1" and found["maps"] == 5 and found["test"]["count"] == 0 and found["years"] == {}
    async with factory() as session:
        assert (await session.get(DuelModelVersion, version)).state == "shadow"
    entry = {"beatmap_id": 1, "beatmapset_id": 10, "checksum": hashlib.md5(files[1]).hexdigest(), "stars": 5.0, "status": "ranked",
             "mapper": "Meg", "length": 100, "max_combo": 30}
    assert await importer.ingest(factory, fetch, Osu(), entry, str(tmp_path)) == "unassigned"
    async with factory() as session:
        assignment = await session.get(DuelMapAssignment, 1)
        revision = await session.scalar(select(DuelMapRevision).where(DuelMapRevision.beatmap_id == 1))
        stars = await session.scalar(select(DuelMapAnalysis.stars).where(DuelMapAnalysis.revision_hash == revision.hash,
                                                                         DuelMapAnalysis.mods == "NFDT"))
    assert assignment.admitted and revision.ranked_status == "ranked" and stars == 6.5

async def test_stored_maps_are_analysed_again_for_a_new_feature_version_keeping_their_stars_and_naming_failures(factory, tmp_path, monkeypatch):
    raw = _map(31)
    digest = mirrors.store(str(tmp_path), raw)
    broken = mirrors.store(str(tmp_path), b"not an osu file")
    async with factory() as session:
        session.add(DuelMapRevision(beatmap_id=31, beatmapset_id=310, hash=digest, status="ok"))
        session.add(DuelMapRevision(beatmap_id=310, beatmapset_id=310, hash=digest, status="ok"))
        session.add(DuelMapAnalysis(revision_hash=digest, mods="NFDT", engine_version="old", feature_version="features-v1",
                                    model_version="none", stars=6.4, features={}))
        session.add(DuelMapRevision(beatmap_id=32, beatmapset_id=320, hash="f" * 32, status="ok"))
        session.add(DuelMapRevision(beatmap_id=33, beatmapset_id=330, hash=broken, status="ok"))
        await session.commit()
    seen = []
    assert await importer.reanalyse(factory, str(tmp_path), report=seen.append) == {
        "analysed": 1, "current": 0, "missing_file": 1, "unreadable": 1, "unsupported": 0, "failed": 0}
    assert any(line.startswith("32 ") and "missing_file" in line for line in seen) and any(line.startswith("33 ") and "unreadable" in line for line in seen)
    async with factory() as session:
        fresh = {row.mods: row for row in (await session.scalars(select(DuelMapAnalysis).where(
            DuelMapAnalysis.feature_version == importer.FEATURE_VERSION))).all()}
    assert set(fresh) == set(importer.ANALYSED) and fresh["NFDT"].stars == 6.4 and fresh["NF"].stars is None
    again = await importer.reanalyse(factory, str(tmp_path), report=seen.append)
    assert (again["analysed"], again["current"]) == (0, 1), "a second run carries on where the first stopped"

    import scripts.duel_corpus as script

    monkeypatch.setattr(script, "AsyncSessionFactory", factory)
    monkeypatch.setattr(script, "DUEL_OSU_FOLDER", str(tmp_path))
    await script.reanalyse()


async def test_a_published_model_sorts_waiting_catalogue_maps(factory, tmp_path):
    from services.duels.slot_model import Prediction

    raws = {7: _map(7), 8: _map(8, 50)}

    async def fetch(address):
        for number, raw in raws.items():
            if address.endswith(f"/osu/{number}"):
                return raw
        return None

    for number, raw in raws.items():
        entry = {"beatmap_id": number, "beatmapset_id": number * 10, "checksum": hashlib.md5(raw).hexdigest(), "stars": 5.0,
                 "status": "ranked", "mapper": "Meg", "length": 100, "max_combo": 40}
        assert await importer.ingest(factory, fetch, Osu(), entry, str(tmp_path)) == "unassigned"

    class Model:
        version = "slots-test"

        def predict(self, features, base_ar, hr_cs, views=None):
            assert base_ar == 9 and hr_cs == pytest.approx(5.2)
            sure = features["objects"] == 40
            return Prediction("DT1", 0.9 if sure else 0.4, 0.5 if sure else 0.05, {}, False)

    assert await importer.reassess(factory, Model()) == {"proposed DT1": 1, "below_threshold": 1}
    async with factory() as session:
        assert (await session.get(DuelMapAssignment, 7)).slot == "DT1"
        assert (await session.get(DuelMapAssignment, 8)).slot is None

async def test_reviewers_map_owc_cells_and_their_own_pools_and_training_follows(factory, tmp_path):
    from db.models.duel import DuelAudit, DuelRole
    from db.models.player import Player
    from services.duels import balance, corpus
    from services.duels.errors import DuelError

    files = {i: _map(i, 30 + 5 * i) for i in range(1, 12)}

    async def fetch(address):
        if "osu-wiki" in address:
            return WIKI_PAGE.replace("2023", "2021").encode() if "/2021/" in address else None
        for number, raw in files.items():
            if address.endswith(f"/osu/{number}"):
                return raw
        return None

    async with factory() as session:
        session.add_all([Player(id=1, osu_user_id=101, osu_username="naum"), Player(id=2, osu_user_id=102, osu_username="guest")])
        await session.flush()
        session.add(DuelRole(player_id=1, role=balance.BALANCE_REVIEWER))
        await session.commit()
    await importer.load_corpus(factory, fetch, str(tmp_path), years=(2021,), pause=0, report=lambda text: None)
    with pytest.raises(balance.Forbidden):
        await balance.corpus_table(factory, 2)
    cells = await balance.corpus_table(factory, 1)
    assert [(c["slot"], c["maps"][0]["label"], c["maps"][0]["verified"]) for c in cells if c["slot"] in ("NM2", "NM5")] == [("NM2", "NM2", False), ("NM5", "NM5", False)]
    assert all(m["title"] for c in cells for m in c["maps"] if m["file"])
    from sqlalchemy import update
    from db.models.duel_catalog import DuelMapRevision
    async with factory() as session:
        await session.execute(update(DuelMapRevision).values(title=None))
        await session.commit()
    await importer.load_corpus(factory, fetch, str(tmp_path), years=(2021,), pause=0, report=lambda text: None)
    assert all(m["title"] == "Example Song" for c in await balance.corpus_table(factory, 1) for m in c["maps"] if m["file"])
    await balance.label_corpus(factory, 1, corpus.CORPUS_VERSION, 2021, "grand finals", "NM2", None, "NM3", "в этом году NM2 был альтернированием")
    await balance.label_corpus(factory, 1, corpus.CORPUS_VERSION, 2021, "grand finals", "NM5", 3, "NM4", "техника")
    await balance.label_corpus(factory, 1, corpus.CORPUS_VERSION, 2021, "grand finals", "NM1", 1, corpus.EXCLUDED, "спорная карта")
    with pytest.raises(DuelError):
        await balance.label_corpus(factory, 1, corpus.CORPUS_VERSION, 2021, "grand finals", "NM1", 1, "XX9", "нет такого")
    rows = await kamerton.corpus_examples(factory)
    assert sorted((row.slot, row.verified) for row in rows) == [("HD2", False), ("NM3", True), ("NM4", True), ("TB", False)]
    await balance.label_corpus(factory, 1, corpus.CORPUS_VERSION, 2021, "grand finals", "NM5", 3, "OTHER", "подтвердил как было")
    rows = await kamerton.corpus_examples(factory)
    assert ("NM5", True) in [(row.slot, row.verified) for row in rows]
    await balance.label_corpus(factory, 1, corpus.CORPUS_VERSION, 2021, "grand finals", "NM5", None, "OTHER", "")
    assert [c["label"] for c in await balance.corpus_table(factory, 1) if c["slot"] == "NM5"] == ["NM5"]
    await balance.label_corpus(factory, 1, corpus.CORPUS_VERSION, 2021, "grand finals", "NM5", 3, "NM5", "пятый NM пока не в дуэлях")
    cells = await balance.corpus_table(factory, 1)
    assert [m["label"] for c in cells if c["slot"] == "NM5" for m in c["maps"] if m["beatmap_id"] == 3] == ["NM5"]
    rows = await kamerton.corpus_examples(factory)
    assert sorted((row.slot, row.verified) for row in rows) == [("HD2", False), ("NM3", True), ("NM5", True), ("TB", False)]
    added = await balance.add_tournament(factory, 1, "Russian Cup", 2024,
                                         "NM1 https://osu.ppy.sh/beatmapsets/80#osu/8\nDT1 https://osu.ppy.sh/b/9\nFM1 https://osu.ppy.sh/b/10\nтекст", "мой турнир")
    assert added == {"added": 3, "read": 3}
    assert await importer.load_missing(factory, fetch, str(tmp_path), pause=0, report=lambda text: None) == {"filed": 3}
    rows = await kamerton.corpus_examples(factory)
    own = sorted((row.slot, row.own, row.verified) for row in rows if row.own)
    assert own == [("DT1", True, True), ("FM1", True, True), ("NM1", True, True)]
    version, found = await training.train(factory, steps=10)
    assert version == "kamerton-1" and found["own"] == 3 and found["verified"] == 5
    async with factory() as session:
        actions = sorted(row.action for row in (await session.scalars(select(DuelAudit))).all())
    assert actions == ["add_tournament", "corpus_label", "corpus_label", "corpus_label", "corpus_label", "corpus_label", "corpus_label"]


async def test_mirror_search_sends_the_star_filter_and_keeps_an_empty_answer():
    from urllib.parse import urlparse, parse_qs
    requested = []
    raw = _map(1)
    answers = [b"[]", json.dumps({"beatmapsets": [_set(10, [(1, 7.7, "osu", 120, raw), (2, 8.0, "osu", 120, raw)])]}).encode()]
    async def fetch(url):
        requested.append(url)
        query = parse_qs(urlparse(url).query)["q"][0]
        assert query == "[beatmaps.difficulty_rating >= 7.5 AND beatmaps.difficulty_rating < 8]"
        return answers.pop(0)
    assert await mirrors.search(fetch, "ranked", 0, 50, 7.5, 8.0) == ("osu.direct", [], 0)
    name, entries, count = await mirrors.search(fetch, "ranked", 0, 50, 7.5, 8.0)
    assert name == "osu.direct" and count == 1 and [e["beatmap_id"] for e in entries] == [1]
    assert all("osu.direct" in url for url in requested) and len(requested) == 2


async def test_error_json_is_not_a_successful_empty_search():
    requested = []
    async def fetch(url):
        requested.append(url)
        return b'{"error":"maintenance"}'
    assert await mirrors.search(fetch, "ranked", 0, 50, 7.5, 8.0) is None
    assert len(requested) == len(mirrors.SEARCHES)


async def test_reviewers_and_the_owner_see_rename_exclude_and_delete_batches_whole_or_map_by_map(factory, monkeypatch):
    from db.models.duel import DuelAudit, DuelRole
    from db.models.duel_catalog import DuelTrainingExample
    from db.models.player import Player
    from services.duels import balance
    from services.duels.errors import DuelError

    async with factory() as session:
        session.add_all([Player(id=1, osu_user_id=101, osu_username="owner", telegram_id=555), Player(id=2, osu_user_id=102, osu_username="reviewer"),
                         Player(id=3, osu_user_id=103, osu_username="player")])
        await session.flush()
        session.add(DuelRole(player_id=2, role=balance.BALANCE_REVIEWER))
        await session.commit()
    pool = "NM1 https://osu.ppy.sh/b/11\nNM2 https://osu.ppy.sh/b/12\nhttps://osu.ppy.sh/b/13"
    await balance.add_tournament(factory, 2, "Russian Cup", 2024, pool, "our pool")
    await balance.add_tournament(factory, 2, "Other Cup", 2023, "NM1 https://osu.ppy.sh/b/21", "another")
    with pytest.raises(balance.Forbidden):
        await balance.batches(factory, 3)
    assert await balance.batches(factory, 2) == await balance.batches(factory, 1, owners=(555,))
    found = await balance.batches(factory, 1, owners=(555,))
    russian = next(batch for batch in found if batch["name"] == "Russian Cup")
    assert (russian["year"], russian["maps"], russian["labelled"], russian["excluded"]) == (2024, 3, 2, 0)
    assert russian["author"] == {"player": 2, "name": "reviewer", "osu_id": 102} and russian["added_at"]
    with pytest.raises(DuelError) as clash:
        await balance.rename_batch(factory, 1, "Russian Cup", 2024, "Other Cup", 2023, "same as another", owners=(555,))
    assert clash.value.code == "BATCH_EXISTS"
    assert await balance.rename_batch(factory, 1, "Russian Cup", 2024, "RC Finals", 2025, "clearer name", owners=(555,)) == {"name": "RC Finals", "year": 2025}
    renamed = next(batch for batch in await balance.batches(factory, 1, owners=(555,)) if batch["name"] == "RC Finals")
    assert (renamed["year"], renamed["maps"], renamed["labelled"]) == (2025, 3, 2), "labels travel with the batch"
    assert renamed["author"]["name"] == "reviewer" and renamed["added_at"], "the author stays after a rename"
    await balance.rename_batch(factory, 1, "RC Finals", 2025, "RC 2025", 2025, "shorter", owners=(555,))
    await balance.rename_batch(factory, 1, "RC 2025", 2025, "RC Finals", 2025, "back again", owners=(555,))
    again = next(batch for batch in await balance.batches(factory, 1, owners=(555,)) if batch["name"] == "RC Finals")
    assert again["author"]["name"] == "reviewer" and again["added_at"] == renamed["added_at"], "and after renaming it twice"
    await balance.exclude_batch(factory, 1, "RC Finals", 2025, 12, True, "mislabelled", owners=(555,))

    async def seen(session, digest):
        return {"objects": 1}, {}

    monkeypatch.setattr(importer, "seen_of", seen)
    async with factory() as session:
        for row in (await session.scalars(select(DuelTrainingExample))).all():
            row.revision_hash = f"{row.beatmap_id:032x}"
        await session.commit()
    learned = await kamerton.examples(factory)
    assert sorted(row.set_id for row in learned) == [11, 21], "an excluded map and an unlabelled one stay out of training"
    await balance.exclude_batch(factory, 1, "RC Finals", 2025, None, False, "back in", owners=(555,))
    assert sorted(row.set_id for row in await kamerton.examples(factory)) == [11, 12, 21]
    assert await balance.delete_batch(factory, 1, "RC Finals", 2025, 11, "not this map", owners=(555,)) == {"maps": 1}
    assert await balance.delete_batch(factory, 1, "Other Cup", 2023, None, "test batch", owners=(555,)) == {"maps": 1}
    with pytest.raises(DuelError) as gone:
        await balance.delete_batch(factory, 1, "Other Cup", 2023, None, "twice", owners=(555,))
    assert gone.value.code == "BATCH_NOT_FOUND"
    assert [(batch["name"], batch["maps"]) for batch in await balance.batches(factory, 1, owners=(555,))] == [("RC Finals", 2)]
    async with factory() as session:
        actions = [row.action for row in (await session.scalars(select(DuelAudit).order_by(DuelAudit.id))).all()]
    assert actions[2:] == ["batch_rename", "batch_rename", "batch_rename", "batch_exclude", "batch_include", "batch_delete", "batch_delete"]



async def test_an_old_training_table_gains_the_exclusion_flag_once(tmp_path, monkeypatch):
    from sqlalchemy import text

    from db.migrations._utils import existing_columns
    from db.migrations.add_duel_batches import run_duel_batches_migration

    engine = create_async_engine(f"sqlite+aiosqlite:///{tmp_path / 'old.db'}", poolclass=NullPool)
    async with engine.begin() as conn:
        await conn.run_sync(Base.metadata.create_all)
        await conn.execute(text('ALTER TABLE "duel_training_examples" DROP COLUMN "excluded"'))
        await conn.execute(text("INSERT INTO duel_training_examples (corpus_version, source, year, stage, original_slot, beatmap_id, revision_hash, "
                                "conflict, fetched_at) VALUES ('own-v1', 'own:Cup', 2024, 'Cup', 'NM1', 7, 'f00d', FALSE, '2026-10-27 00:00:00')"))
    await run_duel_batches_migration(engine)
    await run_duel_batches_migration(engine)
    async with engine.begin() as conn:
        assert "excluded" in await existing_columns(conn, "duel_training_examples")
    made = async_sessionmaker(engine, expire_on_commit=False)

    async def seen(session, digest):
        return {"objects": 1}, {}

    monkeypatch.setattr(importer, "seen_of", seen)
    assert [row.set_id for row in await kamerton.corpus_examples(made)] == [7], "an old row without the flag still trains"
    async with made() as session:
        from db.models.duel_catalog import DuelTrainingExample
        row = await session.scalar(select(DuelTrainingExample))
        assert row.excluded is None
    await engine.dispose()


async def test_kamerton_hunts_up_to_five_new_maps_for_the_emptiest_cell_and_notes_it(factory, tmp_path):
    from db.models.duel import DuelAudit
    from services.duels import balance, desk
    from tasks.duels import hunt_mode

    maps = {beatmap_id: _map(beatmap_id) for beatmap_id in range(300, 309)}
    sets = [{**_set(beatmap_id * 10, [(beatmap_id, 5.2, "osu", 120, raw)]), "ranked_date": f"20{14 + beatmap_id % 9}-05-01T00:00:00Z"}
            for beatmap_id, raw in maps.items()]
    asked = []

    async def fetch(address):
        asked.append(address)
        if "search" in address:
            from urllib.parse import unquote
            import re as pattern
            least = float(pattern.search(r"difficulty_rating >= ([0-9.]+)", unquote(address)).group(1))
            for one in sets:
                one["beatmaps"][0]["difficulty_rating"] = least + 0.01
            return json.dumps(sets).encode()
        for beatmap_id, raw in maps.items():
            if f"/osu/{beatmap_id}" in address:
                return raw
        return None

    seen = []
    found = await importer.hunt(factory, fetch, Osu(), str(tmp_path), mode="gaps", pause=0, report=seen.append)
    assert found["added"] == importer.HUNT_MOST and len(seen) == importer.HUNT_MOST
    assert found["slot"] in desk.SLOTS
    assert found["years"] and 2014 <= found["years"][0] <= found["years"][1] <= 2022
    search = next(address for address in asked if "search" in address)
    assert f"offset={found['page'] * 50}" in search
    if found["slot"].startswith("DT"):
        assert found["stars"][1] < desk.discovery_range(found["band"])[1]
    again = await importer.hunt(factory, fetch, Osu(), str(tmp_path), mode="random", pause=0, report=seen.append)
    assert again["added"] == len(maps) - importer.HUNT_MOST, "maps already filed are skipped"
    await balance.note_hunt(factory, found)
    async with factory() as session:
        noted = await session.scalar(select(DuelAudit).where(DuelAudit.action == "auto_discover"))
    assert (noted.actor_id, noted.role, noted.after["added"]) == (0, "SYSTEM", importer.HUNT_MOST)
    assert [hunt_mode("mixed", turn) for turn in range(4)] == ["gaps", "gaps", "gaps", "random"] and hunt_mode("random", 0) == "random"


def test_the_hunt_goes_where_a_slot_has_few_maps_compared_with_the_others():
    from random import SystemRandom

    from services.duels import desk
    from services.duels.rules import SLOTS

    grid = {slot: [12] * len(desk.BANDS) for slot in SLOTS}
    grid["HR2"][3] = 7
    shortage, slot, band, reference = importer.scarcest(grid, SystemRandom())
    assert (slot, band) == ("HR2", 3), "seven maps are few where every other slot has twelve, although seven is not under five"
    assert reference == pytest.approx(11.5) and shortage > 0
    empty = {slot: [0] * len(desk.BANDS) for slot in SLOTS}
    assert importer.scarcest(empty, SystemRandom())[3] == desk.ENOUGH, "an empty catalogue still aims at five maps"



@pytest.mark.parametrize("slot,expected", [("NM3", (7.5, 8.0)), ("HD2", (7.5, 8.0)), ("DT2", (7.5 / 1.4, 8.0 / 1.4)), ("HR2", (7.5 / 1.3, 8.0))])
def test_search_range_accounts_for_mods(slot, expected):
    assert importer.search_range(7.5, 8.0, slot) == pytest.approx(expected)

async def test_search_resumes_the_same_page_when_the_import_budget_is_reached(monkeypatch):
    from types import SimpleNamespace
    asked, cursor, seen = [], [], set()
    entries = [{"beatmap_id": i, "status": "ranked", "length": 120, "artist": "A", "title": "T", "version": "D", "stars": 4.1} for i in range(1, 5)]
    async def search(fetch, status, offset, amount, low, high, text=""):
        if text:
            return None
        asked.append((offset, low, high))
        return "test", entries if offset == 0 else [], 50 if offset == 0 else 0
    async def ingest(*args):
        number = args[3]["beatmap_id"]
        if number in seen:
            return "known"
        seen.add(number)
        return "proposed DT2"
    monkeypatch.setattr(mirrors, "search", search)
    monkeypatch.setattr(importer, "ingest", ingest)
    options = dict(model=SimpleNamespace(version="test"), slot="DT2", pause=0, report=lambda _: None, new_limit=2, advance=cursor.append)
    first = await importer.discover(None, None, None, "", 5.5, 6.0, 4, **options)
    assert first == {"proposed DT2": 2} and cursor[-1] == 0
    second = await importer.discover(None, None, None, "", 5.5, 6.0, 4, page_from=cursor[-1], **options)
    assert second == {"known": 2, "proposed DT2": 2} and seen == {1, 2, 3, 4}
    third = await importer.discover(None, None, None, "", 5.5, 6.0, 4, page_from=cursor[-1], **options)
    assert third == {"known": 4} and cursor[-1] == 0
    assert asked[-1][0] == 50
    assert asked[0][1:] == pytest.approx((5.5 / 1.4, 6.0 / 1.4))

async def test_failed_search_reports_mirror_outage_and_keeps_cursor(monkeypatch):
    async def search(*args, **kwargs):
        return None
    monkeypatch.setattr(mirrors, "search", search)
    cursor = []
    assert await importer.discover(None, None, None, "", 5.0, 5.5, 4, page_from=8, advance=cursor.append, report=lambda _: None) == {"mirrors_unavailable": 1}
    assert cursor[-1] == 8

@pytest.mark.parametrize("slot,probability,margin,expected", [("NM1", .4, .1, "below_threshold"), (None, .2, .01, "no_slot"), ("FM3", .95, .8, "reserve_slot")])
async def test_import_reports_why_a_map_has_no_slot(factory, tmp_path, slot, probability, margin, expected):
    from services.duels.slot_model import Prediction
    class Model:
        version = "test"
        def predict(self, *args):
            return Prediction(slot, probability, margin, {}, False)
    raw = _map(51)
    async def fetch(address):
        return raw if "/osu/51" in address else None
    entry = {"beatmap_id": 51, "beatmapset_id": 50, "checksum": hashlib.md5(raw).hexdigest(), "stars": 5.0, "status": "ranked", "length": 100}
    assert await importer.ingest(factory, fetch, Osu(), entry, str(tmp_path), Model()) == expected
    async with factory() as session:
        assignment = await session.get(DuelMapAssignment, 51)
        assert assignment.slot is None


async def test_tournament_tags_are_searched_first_and_trimmed_versions_are_skipped(monkeypatch):
    from types import SimpleNamespace
    from services.duels import tags

    asked, taken = [], []
    tagged = [{"beatmap_id": 1, "status": "ranked", "length": 120, "artist": "A", "title": "Rebuilding", "version": "Extra", "stars": 6.1,
               "tags": "owc2024 qf nm2 quarterfinals"},
              {"beatmap_id": 2, "status": "ranked", "length": 95, "artist": "A", "title": "Song (Cut Ver.)", "version": "Extra", "stars": 6.1,
               "tags": "owc2024"}]
    plain = [{"beatmap_id": 3, "status": "ranked", "length": 120, "artist": "A", "title": "Song (TV Size)", "version": "Extra", "stars": 6.1},
             {"beatmap_id": 4, "status": "ranked", "length": 120, "artist": "A", "title": "Other", "version": "Extra", "stars": 6.1}]
    async def search(fetch, status, offset, amount, low, high, text=""):
        asked.append(text)
        if text:
            return ("osu.direct", tagged, 2) if text == "owc2024" else None
        return "test", plain, 2
    async def ingest(*args):
        taken.append(args[3]["beatmap_id"])
        return "proposed NM2"
    monkeypatch.setattr(mirrors, "search", search)
    monkeypatch.setattr(importer, "ingest", ingest)
    await importer.discover(None, None, None, "", 6.0, 6.5, 1, model=SimpleNamespace(version="test"), pause=0, report=lambda _: None)
    assert asked == [*tags.QUERIES, ""] and taken == [1, 4]


async def test_a_map_keeps_its_tournament_tags_and_a_trimmed_version_is_not_added(factory, tmp_path, monkeypatch):
    raw = _map(52)
    async def fetch(address):
        return raw if "/osu/52" in address else None
    entry = {"beatmap_id": 52, "beatmapset_id": 50, "checksum": hashlib.md5(raw).hexdigest(), "stars": 5.0, "status": "ranked", "length": 100,
             "tags": "owc2024 sf hd1 semifinals"}
    await importer.ingest(factory, fetch, Osu(), entry, str(tmp_path))
    async with factory() as session:
        revision = await session.scalar(select(DuelMapRevision).where(DuelMapRevision.beatmap_id == 52))
    assert (revision.tags["tournaments"], revision.tags["stages"], revision.tags["slots"]) == (["owc2024"], ["sf"], ["HD1"])
    assert revision.tags["raw"] == "owc2024 sf hd1 semifinals"

    async def described(fetch, beatmap_id):
        return {**entry, "beatmap_id": beatmap_id, "standard": True, "title": "Song (Cut Ver.)"}
    monkeypatch.setattr(mirrors, "describe", described)
    assert (await importer.ingest_one(factory, fetch, Osu(), 53, str(tmp_path)))[0] == "trimmed"


async def test_a_map_added_without_tags_from_the_mirror_keeps_those_of_its_file(factory, tmp_path):
    raw = _map(54).replace(b"[Metadata]\n", b"[Metadata]\nTags:owc2025 qf dt2 stream\n", 1)
    assert b"Tags:owc2025" in raw
    async def fetch(address):
        return raw if "/osu/54" in address else None
    entry = {"beatmap_id": 54, "beatmapset_id": 55, "checksum": hashlib.md5(raw).hexdigest(), "stars": 5.0, "status": "ranked", "length": 100, "tags": ""}
    await importer.ingest(factory, fetch, Osu(), entry, str(tmp_path))
    async with factory() as session:
        revision = await session.scalar(select(DuelMapRevision).where(DuelMapRevision.beatmap_id == 54))
    assert revision.tags["raw"] == "owc2025 qf dt2 stream"
    assert (revision.tags["tournaments"], revision.tags["slots"]) == (["owc2025"], ["DT2"])


async def test_a_revision_whose_tags_were_read_empty_reads_them_again_from_its_file(factory, tmp_path, monkeypatch):
    digest = "b" * 32
    (tmp_path / f"{digest}.osu").write_bytes(b"osu file format v14\n")
    async with factory() as session:
        session.add(DuelMapRevision(beatmap_id=92, beatmapset_id=920, hash=digest, status="ok", ranked_status="ranked", title="Song", version="Hard",
                                    tags={"raw": "", "tournaments": [], "stages": [], "slots": []}))
        session.add(DuelMapRevision(beatmap_id=93, beatmapset_id=930, hash="c" * 32, status="ok", ranked_status="ranked", title="Other", version="Hard",
                                    tags={"raw": "stream", "tournaments": [], "stages": [], "slots": []}))
        await session.commit()

    class Parsed:
        title, artist, version, tags = "Song", "Artist", "Hard", "owc2024 nm3"

    async def described(fetch, beatmap_id):
        raise AssertionError("the file already holds the tags")

    monkeypatch.setattr(importer, "parse", lambda raw: Parsed)
    monkeypatch.setattr(importer.mirrors, "describe", described)
    counted = await importer.rename(factory, None, None, str(tmp_path), pause=0, report=lambda said: None)
    assert (counted["tagged"], counted["named"]) == (1, 0)
    async with factory() as session:
        made = await session.scalar(select(DuelMapRevision).where(DuelMapRevision.beatmap_id == 92))
        kept = await session.scalar(select(DuelMapRevision).where(DuelMapRevision.beatmap_id == 93))
    assert made.tags["raw"] == "owc2024 nm3" and made.tags["slots"] == ["NM3"]
    assert kept.tags["raw"] == "stream"


async def test_a_tag_search_asks_only_mirrors_that_read_the_query():
    asked = []
    async def fetch(address):
        asked.append(address)
        return b'{"beatmapsets": []}'
    await mirrors.search(fetch, "ranked", 0, 50, 6.0, 7.0, clock=lambda: 10**9, text="owc2024")
    assert asked and all("osu.direct" in address and "owc2024" in address for address in asked)


async def test_old_revisions_get_their_names_and_tags_and_shortened_maps_are_listed(factory, tmp_path, monkeypatch):
    from db.models.duel_catalog import DuelMapAssignment, DuelMapRevision

    digest = "a" * 32
    (tmp_path / f"{digest}.osu").write_bytes(b"osu file format v14\n")
    async with factory() as session:
        session.add(DuelMapRevision(beatmap_id=91, beatmapset_id=910, hash=digest, status="ok", ranked_status="ranked"))
        session.add(DuelMapAssignment(beatmap_id=91, slot="NM1", state="AUTO_ASSIGNED", revision_hash=digest, admitted=True))
        await session.commit()

    class Parsed:
        title, artist, version = "Song (TV Size)", "Artist", "Insane"

    async def described(fetch, beatmap_id):
        return {"tags": "owc2024 qf nm2"}

    monkeypatch.setattr(importer, "parse", lambda raw: Parsed)
    monkeypatch.setattr(importer.mirrors, "describe", described)
    said = []
    counted = await importer.rename(factory, None, None, str(tmp_path), pause=0, report=said.append)
    assert counted == {"named": 1, "tagged": 1, "untouched": 0, "barred": 1, "doubted": 0}
    assert said == [f"barred 91 NM1 AUTO_ASSIGNED: Artist - Song (TV Size) [Insane]"]
    async with factory() as session:
        made = await session.scalar(select(DuelMapRevision).where(DuelMapRevision.beatmap_id == 91))
    assert made.title == "Song (TV Size)" and made.tags["tournaments"] == ["owc2024"]


async def test_a_training_job_fetches_its_batches_maps_first_and_says_so(factory, tmp_path, monkeypatch):
    from db.models.duel import DuelRole
    from db.models.player import Player
    from services.duels import balance

    files = {i: _map(i, 30 + 5 * i) for i in range(8, 11)}
    asked = []

    async def fetch(address):
        asked.append(address)
        for number, raw in files.items():
            if address.endswith(f"/osu/{number}"):
                return raw
        return None

    async with factory() as session:
        session.add(Player(id=1, osu_user_id=101, osu_username="naum"))
        await session.flush()
        session.add(DuelRole(player_id=1, role=balance.BALANCE_REVIEWER))
        await session.commit()
    await balance.add_tournament(factory, 1, "Russian Cup", 2024,
                                 "NM1 https://osu.ppy.sh/b/8\nDT1 https://osu.ppy.sh/b/9\nFM1 https://osu.ppy.sh/b/10", "мой турнир")
    assert await training.missing_files(factory) == 3
    assert not any(example.own for example in await kamerton.examples(factory))

    trained = []

    async def train(factory, steps=400, now=None, report=None):
        trained.append(sorted(example.slot for example in await kamerton.examples(factory) if example.own))
        return "kamerton-1", {}

    real = training.fetch_batches
    monkeypatch.setattr(training, "jobs", {})
    monkeypatch.setattr(training, "train", train)
    monkeypatch.setattr(training, "fetch_batches", lambda factory, report: real(factory, report, fetch, str(tmp_path), 0))
    name = training.open_job()
    await training.run_job(factory, name)
    job = training.snapshot(name)
    assert trained == [["DT1", "FM1", "NM1"]]
    assert job["state"] == "done" and job["phase"] == "fetching"
    assert (job["fetched"], job["fetch_total"]) == (3, 3)
    assert await training.missing_files(factory) == 0

    asked.clear()
    second = training.open_job()
    await training.run_job(factory, second)
    assert asked == [] and training.snapshot(second)["fetch_total"] == 0


async def test_unfetchable_batch_maps_enter_cooldown_until_retry_window(factory, tmp_path):
    from datetime import timedelta
    from db.models.duel import DuelRole
    from db.models.duel_catalog import DuelTrainingExample
    from db.models.player import Player
    from services.duels import balance, training
    from utils.timeutils import utcnow

    async with factory() as session:
        session.add(Player(id=1, osu_user_id=101, osu_username="naum"))
        await session.flush()
        session.add(DuelRole(player_id=1, role=balance.BALANCE_REVIEWER))
        await session.commit()
    await balance.add_tournament(factory, 1, "Custom Cup", 2026, "NM1 https://osu.ppy.sh/b/999001", "тест")
    assert await training.missing_files(factory) == 1

    async def always_missing(address):
        return None

    t0 = utcnow()
    res = await importer.load_missing(factory, always_missing, str(tmp_path), pause=0, now=t0)
    assert res == {"no_file": 1}
    assert await training.missing_files(factory) == 0, "missing maps should not retry on every training start"

    async with factory() as session:
        row = await session.scalar(select(DuelTrainingExample).where(DuelTrainingExample.beatmap_id == 999001))
        assert row.ranked_status == importer.MISSING_STATUS
        row.fetched_at = t0 - importer.MISSING_RETRY_AFTER - timedelta(minutes=1)
        await session.commit()

    assert await training.missing_files(factory) == 1
    raw = _map(999001)

    async def found_now(address):
        return raw if "/osu/999001" in address else None

    res2 = await importer.load_missing(factory, found_now, str(tmp_path), pause=0, osu=Osu())
    assert res2 == {"filed": 1}
    assert await training.missing_files(factory) == 0
    async with factory() as session:
        row = await session.scalar(select(DuelTrainingExample).where(DuelTrainingExample.beatmap_id == 999001))
        assert row.revision_hash is not None and row.ranked_status is None


async def test_hunt_prefers_slot_fitting_maps_and_falls_back_to_osu_search(factory, monkeypatch):
    assert importer.fits_slot({"ar": 8.0, "cs": 4.0, "length": 120}, "HD2")
    assert not importer.fits_slot({"ar": 9.3, "cs": 4.0, "length": 120}, "HD2")
    assert importer.fits_slot({"ar": 9.0, "cs": 4.7, "length": 120}, "HR2")
    assert not importer.fits_slot({"ar": 9.0, "cs": 4.0, "length": 120}, "HR2")
    assert importer.fits_slot({"ar": 9.0, "cs": 4.0, "length": 240}, "TB")
    assert not importer.fits_slot({"ar": 9.0, "cs": 4.0, "length": 120}, "TB")

    async def no_mirror(*args, **kwargs):
        return None

    class FakeOsu:
        async def search_beatmapsets(self, **kwargs):
            q = kwargs.get("query", "")
            low = float(q.split("stars>=")[1].split()[0])
            return {"beatmapsets": [{
                "id": 900, "creator": "m", "artist": "a", "title": "t", "status": "ranked", "ranked_date": "2024-01-01",
                "beatmaps": [{"id": 901, "mode": "osu", "convert": False, "difficulty_rating": round(low + 0.1, 2), "status": "ranked",
                              "version": "v", "total_length": 250, "ar": 8.0, "cs": 5.0}],
            }]}

    taken = []
    async def fake_ingest(factory, fetch, osu, entry, folder, model):
        taken.append(entry["beatmap_id"])
        return "proposed NM1"

    monkeypatch.setattr(mirrors, "search", no_mirror)
    monkeypatch.setattr(importer, "ingest", fake_ingest)
    result = await importer.hunt(factory, None, FakeOsu(), "", mode="gaps", most=1, pause=0, report=lambda _: None)
    assert result["added"] == 1 and taken == [901]


def test_wiki_url_conversion_title_extraction_and_table_parsing():
    from services.duels import corpus

    assert corpus.wiki_raw_url("https://osu.ppy.sh/wiki/en/Tournaments/OWC/2026") == (
        "https://raw.githubusercontent.com/ppy/osu-wiki/master/wiki/Tournaments/OWC/2026/en.md"
    )
    assert corpus.wiki_raw_url("https://osu.ppy.sh/wiki/ru/Tournaments/Corsace_Open/2025#mappools") == (
        "https://raw.githubusercontent.com/ppy/osu-wiki/master/wiki/Tournaments/Corsace_Open/2025/en.md"
    )
    assert corpus.wiki_raw_url("https://osu.ppy.sh/wiki/Tournaments/OWC/2026") == (
        "https://raw.githubusercontent.com/ppy/osu-wiki/master/wiki/Tournaments/OWC/2026/en.md"
    )
    assert corpus.wiki_raw_url("https://github.com/ppy/osu-wiki/blob/master/wiki/Tournaments/OWC/2026/en.md") == (
        "https://raw.githubusercontent.com/ppy/osu-wiki/master/wiki/Tournaments/OWC/2026/en.md"
    )
    assert corpus.wiki_raw_url("https://example.com/wiki/OWC") is None
    assert corpus.wiki_raw_url("https://osu.ppy.sh/wiki/en/../../secret") is None

    assert corpus.wiki_title("https://osu.ppy.sh/wiki/en/Tournaments/OWC/2026") == ("OWC", 2026)
    assert corpus.wiki_title("https://osu.ppy.sh/wiki/en/Tournaments/Corsace_Open/2025") == ("Corsace Open", 2025)

    table_md = """# Custom Cup 2026

## Mappool

### Finals

| Slot | Beatmap |
| --- | --- |
| NM1 | [Song A](https://osu.ppy.sh/beatmapsets/100#osu/101) |
| DT2 | [Song B](https://osu.ppy.sh/b/202) |
| TB | [Song C](https://osu.ppy.sh/beatmaps/303) |
"""
    found = corpus.read_wiki(table_md, 2026, "wiki")
    assert [(e.stage, e.original_slot, e.beatmap_id, e.beatmapset_id) for e in found] == [
        ("finals", "NM1", 101, 100),
        ("finals", "DT2", 202, None),
        ("finals", "TB", 303, None),
    ]


async def test_fits_slot_and_ingest_block_deterministic_rule_violations(factory, tmp_path):
    from services.duels.slot_model import Prediction

    assert not importer.fits_slot({"ar": 8.0, "cs": 4.0, "length": 100}, "DT1")
    assert importer.fits_slot({"ar": 8.0, "cs": 4.0, "length": 105}, "DT1")
    assert not importer.fits_slot({"ar": 8.0, "cs": 4.0, "length": 170}, "TB")
    assert importer.fits_slot({"ar": 8.0, "cs": 4.0, "length": 180}, "TB")
    assert not importer.fits_slot({"title": "Song (Short-Ver.)", "ar": 8.0, "cs": 4.0, "length": 150}, "NM1")
    assert not importer.fits_slot({"tags": "tv size anime", "ar": 8.0, "cs": 4.0, "length": 150}, "NM1")

    class SureShortDT:
        version = "test"

        def predict(self, *args, **kwargs):
            return Prediction("DT1", 0.95, 0.7, {}, False)

    raw = _map(59)

    async def fetch(address):
        return raw if "/osu/59" in address else None

    entry = {"beatmap_id": 59, "beatmapset_id": 590, "checksum": hashlib.md5(raw).hexdigest(), "stars": 5.0, "status": "ranked", "length": 95}
    assert await importer.ingest(factory, fetch, Osu(), entry, str(tmp_path), SureShortDT()) == "rule_blocked"
    async with factory() as session:
        assignment = await session.get(DuelMapAssignment, 59)
        assert assignment.slot is None and assignment.state == "UNASSIGNED"


async def test_reassess_revokes_auto_assigned_map_when_deterministic_rules_fail(factory, tmp_path):
    from services.duels import catalog
    from services.duels.features import FEATURE_VERSION
    from services.duels.slot_model import Prediction

    digest = "c" * 32
    async with factory() as session:
        session.add(DuelMapRevision(
            beatmap_id=60, beatmapset_id=600, hash=digest, status="ok",
            ranked_status="ranked", title="Short DT", version="Insane", mapper="Meg",
        ))
        session.add(DuelMapAssignment(
            beatmap_id=60, slot="DT1", state=catalog.AUTO_ASSIGNED, revision_hash=digest,
            admitted=True, confidence=0.92, margin=0.45,
        ))
        session.add(DuelMapAnalysis(
            revision_hash=digest, mods="NF", engine_version="test", feature_version=FEATURE_VERSION,
            model_version="v", stars=5.2, features={"effective": {"ar": 9.0, "cs": 4.0}, "length_seconds": 90.0},
        ))
        session.add(DuelMapAnalysis(
            revision_hash=digest, mods="NFHR", engine_version="test", feature_version=FEATURE_VERSION,
            model_version="v", stars=5.6, features={"effective": {"ar": 10.0, "cs": 5.2}, "length_seconds": 90.0},
        ))
        session.add(DuelMapAnalysis(
            revision_hash=digest, mods="NFDT", engine_version="test", feature_version=FEATURE_VERSION,
            model_version="v", stars=6.8, features={"effective": {"ar": 10.3, "cs": 4.0}, "length_seconds": 60.0},
        ))
        await session.commit()

    class SureDT:
        version = "kamerton-reassess-test"

        def predict(self, *args, **kwargs):
            return Prediction("DT1", 0.94, 0.50, {"DT1": 0.94}, False)

    counts = await importer.reassess(factory, SureDT())
    assert counts.get("revoked") == 1
    async with factory() as session:
        after = await session.get(DuelMapAssignment, 60)
        assert after.slot is None and after.state == catalog.UNASSIGNED
