import asyncio
import os
import random
from datetime import datetime, timedelta
from typing import Any, Optional

from sqlalchemy import or_, select

from db.models.duel_catalog import DuelCorpusLabel, DuelMapAnalysis, DuelMapAssignment, DuelMapRevision, DuelTrainingExample
from services.duels import catalog, corpus, mirrors, tags
from services.duels.features import FEATURE_VERSION, analyse, apply_mods
from services.duels.generator import SLOT_MODS
from services.duels.osu_file import OsuFileError, parse
from services.duels.rules import HR2_CS_LIMIT, in_catalogue, min_length_for
from utils.timeutils import utcnow

MOD_BITS = {"NF": 1, "HD": 8, "HR": 16, "DT": 64}
ANALYSED = tuple(sorted({"".join(mods) for mods in SLOT_MODS.values()}))
ENGINE_VERSION = "osu-api-attributes"
SHORTEST = 60
LONGEST = 600

def bits(mods: str) -> int:
    return sum(MOD_BITS[mods[i:i + 2]] for i in range(0, len(mods), 2) if mods[i:i + 2] in MOD_BITS)

def suitable(entry: dict[str, Any]) -> bool:
    length = int(entry.get("length") or 0)
    return (entry.get("status") == "ranked" and SHORTEST <= length <= LONGEST
            and not tags.trimmed(entry.get("title"), entry.get("version"), length=length))

WIKI = "https://raw.githubusercontent.com/ppy/osu-wiki/master/wiki/Tournaments/OWC/{year}/en.md"
YEARS = (2021, 2022, 2023, 2024, 2025)
SEEN_AS = "NF"
VIEWED = ("NFDT", "NFHR")

async def _load_seen(session, digest: Optional[str]) -> tuple[Optional[dict[str, Any]], dict[str, dict[str, Any]], Optional[float]]:
    rows = (await session.scalars(select(DuelMapAnalysis).where(DuelMapAnalysis.revision_hash == digest,
                                                                DuelMapAnalysis.mods.in_((SEEN_AS,) + VIEWED),
                                                                DuelMapAnalysis.feature_version == FEATURE_VERSION))).all() if digest else []
    found = {row.mods: row.features for row in rows if row.features}
    plain_stars = next((float(row.stars) for row in rows if row.mods == SEEN_AS and row.stars is not None), None)
    return found.get(SEEN_AS), {mods: found[mods] for mods in VIEWED if mods in found}, plain_stars


async def seen_of(session, digest: Optional[str]) -> tuple[Optional[dict[str, Any]], dict[str, dict[str, Any]]]:
    plain, views, _ = await _load_seen(session, digest)
    return plain, views


_DEFAULT_SEEN_OF = seen_of


async def seen_with_stars(session, digest: Optional[str]) -> tuple[Optional[dict[str, Any]], dict[str, dict[str, Any]], Optional[float]]:
    if seen_of is not _DEFAULT_SEEN_OF:
        plain, views = await seen_of(session, digest)
        return plain, views, None
    return await _load_seen(session, digest)
GROUP_MODS = {"NM": "NF", "FM": "NF", "TB": "NF", "HD": "NFHD", "HR": "NFHR", "DT": "NFDT"}

async def known(factory, entry: dict[str, Any]) -> bool:
    digest = entry.get("checksum") or ""
    async with factory() as session:
        found = await session.scalar(select(DuelMapAssignment.beatmap_id).where(
            DuelMapAssignment.beatmap_id == entry["beatmap_id"], DuelMapAssignment.revision_hash == digest))
        if found is None:
            return False
        analysed = await _analysed(session, digest)
        return set(ANALYSED).issubset(analysed)

async def _analysed(session, digest: str) -> set[str]:
    return set((await session.scalars(select(DuelMapAnalysis.mods).where(DuelMapAnalysis.revision_hash == digest,
                                                                        DuelMapAnalysis.feature_version == FEATURE_VERSION))).all())

async def _stars(osu, beatmap_id: int, mods: str, nominal: float, checksum: Optional[str] = None) -> Optional[float]:
    wanted = bits(mods) & ~MOD_BITS["NF"]
    if not wanted:
        return nominal
    if osu is not None:
        from utils.osu import assay_service

        if assay_service.enabled():
            clean = "".join(mods[i:i + 2] for i in range(0, len(mods), 2) if mods[i:i + 2] in ("HD", "HR", "DT"))
            if clean:
                served = await assay_service.beatmap(beatmap_id, mods=clean, checksum=checksum)
                if served and served.get("star_rating") is not None:
                    return float(served["star_rating"])
        try:
            found = await osu.get_beatmap_attributes(beatmap_id, wanted)
            value = (found or {}).get("star_rating")
            if value is not None:
                return float(value)
        except Exception as exc:
            from utils.logger import get_logger
            get_logger("duels.importer").warning("star rating lookup failed for beatmap %s (%s): %s", beatmap_id, mods, exc)
    if nominal and nominal > 0:
        if wanted & MOD_BITS["DT"]:
            return round(float(nominal) * DT_STARS, 3)
        if wanted & MOD_BITS["HR"]:
            return round(float(nominal) * 1.08, 3)
        return float(nominal)
    return None

async def ingest(factory, fetch, osu, entry: dict[str, Any], folder: str, model=None,
                 now: Optional[datetime] = None) -> str:
    now = now or utcnow()
    if await known(factory, entry):
        return "known"
    fetched = await mirrors.fetch_osu(fetch, entry["beatmapset_id"], entry["beatmap_id"], entry.get("checksum"))
    if fetched is None:
        return "no_file"
    source, raw = fetched
    digest = await asyncio.to_thread(mirrors.store, folder, raw)
    try:
        beatmap = await asyncio.to_thread(parse, raw)
    except OsuFileError:
        beatmap = None
    if beatmap is None or beatmap.mode != 0 or len(beatmap.objects) < 2:
        async with factory() as session:
            await catalog.revision(session, entry["beatmap_id"], digest, beatmapset_id=entry["beatmapset_id"],
                                   ranked_status=entry.get("status"), mapper=entry.get("mapper"), source=source, now=now)
            await catalog.admit(session, entry["beatmap_id"], digest, False, "parse_failed", now)
            await session.commit()
        return "parse_failed"
    analyses = {}
    for mods in ANALYSED:
        features = await asyncio.to_thread(analyse, beatmap, mods)
        analyses[mods] = (features, await _stars(osu, entry["beatmap_id"], mods, entry["stars"], checksum=digest))
    prediction = None
    described = await tags.description_of(osu, entry["beatmapset_id"])
    if model is not None:
        hr_cs = apply_mods(beatmap, "HR")[0]
        plain_stars = analyses["NF"][1]
        try:
            prediction = model.predict(analyses["NF"][0], beatmap.ar, hr_cs, {mods: analyses[mods][0] for mods in VIEWED if mods in analyses}, stars=plain_stars)
        except TypeError:
            prediction = model.predict(analyses["NF"][0], beatmap.ar, hr_cs, {mods: analyses[mods][0] for mods in VIEWED if mods in analyses})
    async with factory() as session:
        made, _ = await catalog.revision(session, entry["beatmap_id"], digest, beatmapset_id=entry["beatmapset_id"],
                                         ranked_status=entry.get("status"), mapper=entry.get("mapper"), source=source,
                                         object_count=len(beatmap.objects), format_version=beatmap.format_version, now=now)
        made.max_combo = entry.get("max_combo")
        made.title = (entry.get("title") or beatmap.title or "")[:200] or made.title
        made.artist = (entry.get("artist") or beatmap.artist or "")[:200] or made.artist
        made.version = (entry.get("version") or beatmap.version or "")[:200] or made.version
        said = entry.get("tags") or beatmap.tags
        made.tags = tags.read(said, described) if said or described else made.tags
        made.ranked_status = entry.get("status")
        made.beatmapset_id = made.beatmapset_id or entry["beatmapset_id"]
        made.mapper = made.mapper or entry.get("mapper") or (beatmap.creator[:64] if beatmap.creator else None)
        held = await _analysed(session, digest)
        for mods, (features, stars) in analyses.items():
            if mods in held:
                await _restar(session, digest, mods, stars)
                continue
            session.add(DuelMapAnalysis(revision_hash=digest, mods=mods, engine_version=ENGINE_VERSION,
                                        feature_version=FEATURE_VERSION, model_version=model.version if model else "none",
                                        stars=stars, features=features,
                                        predictions=prediction.probabilities if prediction and mods == "NF" else None,
                                        created_at=now))
        await catalog.admit(session, entry["beatmap_id"], digest, True, None, now)
        outcome = "no_slot" if model is not None else "unassigned"
        if prediction is not None and prediction.slot is not None:
            slotted_mods = "".join(SLOT_MODS[prediction.slot]) if prediction.slot in SLOT_MODS else "NF"
            slot_stars = analyses.get(slotted_mods, analyses["NF"])[1]
            violations = catalog.slot_warnings(
                prediction.slot,
                made,
                analyses["NF"][0],
                analyses.get("NFHR", (None,))[0],
                stars=slot_stars,
                length_override=entry.get("length"),
            )
            if violations:
                outcome = "rule_blocked"
            else:
                try:
                    proposed = await catalog.propose(session, entry["beatmap_id"], prediction.slot, prediction.probability,
                                                     prediction.margin, model.version, now)
                    outcome = f"proposed {proposed['slot']}" if proposed["slot"] else "below_threshold"
                except catalog.CatalogRefusal as refusal:
                    outcome = "reserve_slot" if refusal.code == "UNKNOWN_SLOT" else refusal.code.lower()
        await session.commit()
    return outcome

async def _restar(session, digest: str, mods: str, stars: Optional[float]) -> None:
    if stars is None:
        return
    row = await session.scalar(select(DuelMapAnalysis).where(DuelMapAnalysis.revision_hash == digest, DuelMapAnalysis.mods == mods,
                                                             DuelMapAnalysis.feature_version == FEATURE_VERSION))
    if row is not None and row.stars is None:
        row.stars = stars

def search_range(least: float, most: float, slot: Optional[str] = None) -> tuple[float, float]:
    if slot and slot.startswith("DT"):
        return least / DT_STARS, most / DT_STARS
    if slot and slot.startswith("HR"):
        return least / 1.3, most
    return least, most


async def discover(factory, fetch, osu, folder: str, least: float, most: float, pages: int, amount: int = 50,
                   model=None, pause: float = 1.0, report=print, *, slot=None, page_from=0, new_limit=None, advance=None) -> dict[str, int]:
    counted: dict[str, int] = {}
    seen: set[int] = set()
    low, high = search_range(least, most, slot)
    imported = [0]

    async def take(entries) -> bool:
        for entry in entries:
            if entry["beatmap_id"] in seen or not suitable(entry):
                continue
            seen.add(entry["beatmap_id"])
            outcome = await ingest(factory, fetch, osu, entry, folder, model)
            counted[outcome] = counted.get(outcome, 0) + 1
            report(f"{entry['beatmap_id']} {entry['artist']} - {entry['title']} [{entry['version']}] {entry['stars']:.2f}: {outcome}")
            if outcome != "known":
                imported[0] += 1
                if new_limit is not None and imported[0] >= new_limit:
                    return True
                await asyncio.sleep(pause)
        return False

    for text in tags.QUERIES:
        found = await mirrors.search(fetch, "ranked", 0, amount, low, high, text=text)
        if found:
            report(f"mirror {found[0]}, tags {text}, NM {low:.2f}-{high:.2f}, candidates {len(found[1])}")
            if await take(found[1]):
                return counted
    for page in range(page_from, page_from + pages):
        if advance is not None:
            advance(page)
        found = await mirrors.search(fetch, "ranked", page * amount, amount, low, high)
        if found is None:
            counted["mirrors_unavailable"] = counted.get("mirrors_unavailable", 0) + 1
            report("every mirror refused the search")
            break
        name, entries, total = found
        report(f"mirror {name}, page {page}, NM {low:.2f}-{high:.2f}, candidates {len(entries)}, model {model.version if model else 'none'}")
        if not total:
            if advance is not None:
                advance(0)
            break
        if await take(entries):
            return counted
        if advance is not None:
            advance(0 if total < amount else page + 1)
        if total < amount:
            break
    return counted

async def ingest_one(factory, fetch, osu, beatmap_id: int, folder: str, model=None,
                     now: Optional[datetime] = None) -> tuple[str, Optional[dict[str, Any]]]:
    entry = await mirrors.describe(fetch, beatmap_id)
    if entry is None:
        return "not_found", None
    if not entry["standard"]:
        return "not_standard", entry
    if not SHORTEST <= entry["length"] <= LONGEST:
        return "length", entry
    if tags.trimmed(entry.get("title"), entry.get("version"), length=entry["length"]):
        return "trimmed", entry
    return await ingest(factory, fetch, osu, entry, folder, model, now), entry

async def rename(factory, fetch, osu, folder: str, pause: float = 0.5, report=print) -> dict[str, int]:
    counted = {"named": 0, "tagged": 0, "untouched": 0, "barred": 0, "doubted": 0}
    async with factory() as session:
        held_all = (await session.scalars(select(DuelMapRevision).order_by(DuelMapRevision.beatmap_id))).all()
    wanted = [held for held in held_all if held.title is None or held.version is None or not (held.tags or {}).get("raw")]
    for held in wanted:
        missing_meta = held.title is None or held.version is None
        read = await _named(folder, held.hash) if missing_meta or not (held.tags or {}).get("raw") else None
        named = read[:4] if read is not None and missing_meta else None
        said, described = None, ""
        if not (held.tags or {}).get("raw"):
            said = read[4] if read is not None else None
            if not said:
                entry = await mirrors.describe(fetch, held.beatmap_id)
                said = (entry or {}).get("tags")
                await asyncio.sleep(pause)
            described = await tags.description_of(osu, held.beatmapset_id)
        async with factory() as session:
            made = await session.get(DuelMapRevision, held.id)
            if named is not None:
                made.title = made.title or named[0] or None
                made.artist = made.artist or named[1] or None
                made.version = made.version or named[2] or None
                made.mapper = made.mapper or named[3] or None
            if said or described:
                made.tags = tags.read(said, described)
            await session.commit()
        counted["named"] += named is not None
        counted["tagged"] += bool(said or described)
        counted["untouched"] += named is None and not (said or described)
    async with factory() as session:
        rows = (await session.execute(select(DuelMapAssignment, DuelMapRevision).join(
            DuelMapRevision, (DuelMapRevision.beatmap_id == DuelMapAssignment.beatmap_id) & (DuelMapRevision.hash == DuelMapAssignment.revision_hash))
            .where(DuelMapAssignment.state.in_((catalog.AUTO_ASSIGNED, catalog.HUMAN_APPROVED))).order_by(DuelMapAssignment.beatmap_id))).all()
    for assignment, revision in rows:
        what = "barred" if catalog.barred(revision) else "doubted" if catalog.doubted(revision) else None
        if what is not None:
            counted[what] += 1
            report(f"{what} {assignment.beatmap_id} {assignment.slot} {assignment.state}: {revision.artist} - {revision.title} [{revision.version}]")
    return counted

async def _named(folder: str, digest: str) -> Optional[tuple[str, str, str, str, str]]:
    path = os.path.join(folder, f"{digest}.osu")
    if not os.path.exists(path):
        return None
    try:
        beatmap = await asyncio.to_thread(parse, await asyncio.to_thread(_read, path))
    except (OSError, OsuFileError):
        return None
    return beatmap.title[:200], beatmap.artist[:200], beatmap.version[:200], (getattr(beatmap, "creator", "") or "")[:64], getattr(beatmap, "tags", "")

REANALYSE_FAILURES = (OsuFileError, ValueError, ArithmeticError, IndexError, KeyError, TypeError)

async def reanalyse(factory, folder: str, report=print, now: Optional[datetime] = None) -> dict[str, int]:
    now = now or utcnow()
    counted = {"analysed": 0, "current": 0, "missing_file": 0, "unreadable": 0, "unsupported": 0, "failed": 0}
    async with factory() as session:
        revisions = (await session.execute(select(DuelMapRevision.beatmap_id, DuelMapRevision.hash).order_by(DuelMapRevision.beatmap_id))).all()
    done: set[str] = set()
    for beatmap_id, digest in revisions:
        if digest in done:
            continue
        done.add(digest)
        async with factory() as session:
            wanted = sorted(set(ANALYSED) - await _analysed(session, digest))
        if not wanted:
            counted["current"] += 1
            continue
        outcome, detail = await _reanalysed(factory, folder, digest, wanted, now)
        counted[outcome] += 1
        report(f"{beatmap_id} {digest}: {outcome} {detail}")
    return counted

async def _reanalysed(factory, folder: str, digest: str, wanted: list[str], now: datetime) -> tuple[str, str]:
    path = os.path.join(folder, f"{digest}.osu")
    if not os.path.exists(path):
        return "missing_file", path
    try:
        beatmap = await asyncio.to_thread(parse, await asyncio.to_thread(_read, path))
    except (OSError, OsuFileError) as error:
        return "unreadable", str(error)
    if beatmap.mode != 0 or len(beatmap.objects) < 2:
        return "unsupported", f"mode {beatmap.mode}, {len(beatmap.objects)} objects"
    try:
        analyses = {mods: await asyncio.to_thread(analyse, beatmap, mods) for mods in wanted}
    except REANALYSE_FAILURES as error:
        return "failed", f"{type(error).__name__}: {error}"
    async with factory() as session:
        for mods, features in analyses.items():
            earlier = await session.scalar(select(DuelMapAnalysis.stars).where(
                DuelMapAnalysis.revision_hash == digest, DuelMapAnalysis.mods == mods, DuelMapAnalysis.stars.is_not(None))
                .order_by(DuelMapAnalysis.created_at.desc()).limit(1))
            session.add(DuelMapAnalysis(revision_hash=digest, mods=mods, engine_version=ENGINE_VERSION, feature_version=FEATURE_VERSION,
                                        model_version="none", stars=earlier, features=features, created_at=now))
        await session.commit()
    return "analysed", ", ".join(wanted)

HUNT_MOST = 5
HUNT_DEPTH = 20
DT_STARS = 1.4


def fits_slot(entry: dict[str, Any], slot: str) -> bool:
    from services.duels.slot_model import hd2_ar_limit

    if tags.doubted(entry.get("title"), entry.get("version"), length=entry.get("length")):
        return False
    if tags.tagged_short({"raw": entry.get("tags") or ""}, length=entry.get("length")):
        return False
    ar = entry.get("ar")
    cs = entry.get("cs")
    length = int(entry.get("length") or 0)
    if slot == "HD2" and ar is not None and float(ar) > hd2_ar_limit(entry.get("stars")):
        return False
    if slot == "HR2" and cs is not None and float(cs) * 1.3 < HR2_CS_LIMIT - 1e-6:
        return False
    return length >= min_length_for(slot)


async def _osu_search(osu, least: float, most_stars: float) -> list[dict[str, Any]]:
    if osu is None or not hasattr(osu, "search_beatmapsets"):
        return []
    try:
        query = f"stars>={least:.2f} stars<{most_stars:.2f}"
        body = await osu.search_beatmapsets(query=query, status="ranked", mode="osu", sort="plays_desc")
    except Exception:
        return []
    if not isinstance(body, dict):
        return []
    found = []
    for beatmapset in body.get("beatmapsets") or []:
        if not isinstance(beatmapset, dict):
            continue
        for beatmap in beatmapset.get("beatmaps") or []:
            if not isinstance(beatmap, dict) or beatmap.get("mode") not in ("osu", 0) or beatmap.get("convert"):
                continue
            entry = mirrors._entry(beatmapset, beatmap)
            if entry is not None and least <= entry["stars"] < most_stars and entry["status"] in mirrors.STATUSES:
                found.append(entry)
    return found


def _cells(grid: dict[str, list[int]]) -> list[tuple[float, str, int, float]]:
    from services.duels import desk
    from services.duels.rules import SLOTS

    bands = range(len(desk.BANDS))
    band_mean = {band: sum(grid[slot][band] for slot in SLOTS) / len(SLOTS) for band in bands}
    slot_mean = {slot: sum(grid[slot]) / len(desk.BANDS) for slot in SLOTS}
    found = []
    for slot in SLOTS:
        for band in bands:
            reference = max(float(desk.ENOUGH), band_mean[band], slot_mean[slot])
            found.append(((reference - grid[slot][band]) / (reference + 1), slot, band, reference))
    return found

def scarcest(grid: dict[str, list[int]], rng: random.Random) -> tuple[float, str, int, float]:
    return max(_cells(grid), key=lambda cell: (cell[0], rng.random()))

async def hunt(factory, fetch, osu, folder: str, model=None, mode: str = "gaps", rng: Optional[random.Random] = None, most: int = HUNT_MOST,
               depth: int = HUNT_DEPTH, amount: int = 50, pause: float = 1.0, report=print) -> dict[str, Any]:
    from services.duels import desk

    rng = rng or random.SystemRandom()
    async with factory() as session:
        grid = (await desk.counted(session))["grid"]
    _, slot, band, reference = (scarcest(grid, rng) if mode == "gaps" else rng.choice(_cells(grid)))
    least, most_stars = search_range(*desk.discovery_range(band), slot)
    page = rng.randrange(depth)
    preferred: list[dict[str, Any]] = []
    fallback: list[dict[str, Any]] = []
    seen_ids: set[int] = set()
    for step in range(3):
        found = await mirrors.search(fetch, "ranked", ((page + step) % max(1, depth)) * amount, amount, least, most_stars)
        raw_entries = list(found[1]) if found else (await _osu_search(osu, least, most_stars) if step == 0 else [])
        for entry in raw_entries:
            bid = entry.get("beatmap_id")
            if bid in seen_ids or not suitable(entry):
                continue
            seen_ids.add(bid)
            (preferred if fits_slot(entry, slot) else fallback).append(entry)
        if len(preferred) >= most or (not found and step == 0):
            break
    rng.shuffle(preferred)
    rng.shuffle(fallback)
    entries = preferred + fallback
    counted: dict[str, int] = {}
    years: list[int] = []
    for entry in entries:
        if sum(counted.values()) >= most:
            break
        outcome = await ingest(factory, fetch, osu, entry, folder, model)
        if outcome == "known":
            continue
        counted[outcome] = counted.get(outcome, 0) + 1
        if str(entry.get("ranked_date") or "")[:4].isdigit():
            years.append(int(str(entry["ranked_date"])[:4]))
        report(f"hunt {slot} {least:.2f}-{most_stars:.2f} page {page}: {entry['beatmap_id']} {outcome}")
        if pause:
            await asyncio.sleep(pause)
    return {"mode": mode, "slot": slot, "band": band, "had": grid[slot][band], "reference": round(reference, 1),
            "stars": [round(least, 2), round(most_stars, 2)], "page": page,
            "added": sum(counted.values()), "outcomes": counted, "years": [min(years), max(years)] if years else None}

async def _name_revision(session, revision: DuelMapRevision, folder: str) -> None:
    path = os.path.join(folder, f"{revision.hash}.osu")
    if not os.path.exists(path):
        return
    try:
        beatmap = await asyncio.to_thread(parse, await asyncio.to_thread(_read, path))
    except (OSError, OsuFileError):
        return
    revision.title, revision.artist, revision.version = beatmap.title[:200] or None, beatmap.artist[:200] or None, beatmap.version[:200] or None
    revision.mapper = revision.mapper or beatmap.creator[:64] or None
    await session.commit()

def _read(path: str) -> bytes:
    with open(path, "rb") as handle:
        return handle.read()

async def _example_stars(osu, beatmap_id: int) -> Optional[float]:
    if osu is None:
        return None
    try:
        found = await osu.get_beatmap_attributes(beatmap_id, 0)
        value = (found or {}).get("star_rating")
        if value is not None:
            return float(value)
    except Exception:
        pass
    return None

async def _example_file(factory, fetch, example: corpus.Example, folder: str, now: datetime, osu=None) -> Optional[str]:
    async with factory() as session:
        held = await session.scalar(select(DuelMapRevision).where(DuelMapRevision.beatmap_id == example.beatmap_id)
                                    .order_by(DuelMapRevision.downloaded_at.desc()))
        if held is not None and await _analysed(session, held.hash) >= set(ANALYSED):
            changed = False
            if held.title is None:
                await _name_revision(session, held, folder)
            if held.beatmapset_id is None and example.beatmapset_id:
                held.beatmapset_id = example.beatmapset_id
                changed = True
            if osu is not None:
                plain = await session.scalar(select(DuelMapAnalysis).where(
                    DuelMapAnalysis.revision_hash == held.hash, DuelMapAnalysis.mods == SEEN_AS,
                    DuelMapAnalysis.feature_version == FEATURE_VERSION))
                if plain is not None and plain.stars is None:
                    stars = await _example_stars(osu, example.beatmap_id)
                    if stars is not None:
                        plain.stars = stars
                        changed = True
            if changed:
                await session.commit()
            return held.hash
    fetched = await mirrors.fetch_osu(fetch, example.beatmapset_id or 0, example.beatmap_id, None)
    if fetched is None:
        return None
    source, raw = fetched
    digest = await asyncio.to_thread(mirrors.store, folder, raw)
    try:
        beatmap = await asyncio.to_thread(parse, raw)
    except OsuFileError:
        return None
    if beatmap.mode != 0 or len(beatmap.objects) < 2:
        return None
    set_id = example.beatmapset_id or beatmap.beatmapset_id
    stars_nf = await _example_stars(osu, example.beatmap_id)
    if (set_id is None or stars_nf is None) and osu is not None:
        entry = await mirrors.describe(fetch, example.beatmap_id)
        if entry is not None:
            set_id = set_id or entry.get("beatmapset_id")
            if stars_nf is None and entry.get("stars"):
                stars_nf = float(entry["stars"])
    analyses = {mods: await asyncio.to_thread(analyse, beatmap, mods) for mods in ANALYSED}
    async with factory() as session:
        revision = await session.scalar(select(DuelMapRevision).where(DuelMapRevision.beatmap_id == example.beatmap_id,
                                                                     DuelMapRevision.hash == digest))
        if revision is None:
            session.add(DuelMapRevision(beatmap_id=example.beatmap_id, beatmapset_id=set_id, hash=digest,
                                        format_version=beatmap.format_version, status="ok", source=source,
                                        object_count=len(beatmap.objects), downloaded_at=now, mapper=beatmap.creator[:64] or None,
                                        title=beatmap.title[:200] or None, artist=beatmap.artist[:200] or None, version=beatmap.version[:200] or None))
        else:
            if revision.beatmapset_id is None and set_id:
                revision.beatmapset_id = set_id
            revision.title = revision.title or beatmap.title[:200] or None
            revision.artist = revision.artist or beatmap.artist[:200] or None
            revision.version = revision.version or beatmap.version[:200] or None
            revision.mapper = revision.mapper or beatmap.creator[:64] or None
        held = await _analysed(session, digest)
        for mods, features in analyses.items():
            if mods not in held:
                session.add(DuelMapAnalysis(revision_hash=digest, mods=mods, engine_version=ENGINE_VERSION,
                                            feature_version=FEATURE_VERSION, model_version="none",
                                            stars=stars_nf if mods == SEEN_AS else None,
                                            features=features, created_at=now))
        await session.commit()
    return digest

async def load_corpus(factory, fetch, folder: str, years=YEARS, pause: float = 1.0, report=print,
                      now: Optional[datetime] = None) -> dict[str, int]:
    now = now or utcnow()
    examples: list[corpus.Example] = []
    for year in years:
        body = await fetch(WIKI.format(year=year))
        found = corpus.read_wiki(body.decode("utf-8", errors="replace"), year, WIKI.format(year=year)) if body else []
        report(f"OWC {year}: {len(found)} maps")
        examples.extend(found)
    clashes = corpus.conflicts(examples)
    counted: dict[str, int] = {}
    for example in corpus.distinct(examples):
        digest = await _example_file(factory, fetch, example, folder, now)
        async with factory() as session:
            row = await session.scalar(select(DuelTrainingExample).where(
                DuelTrainingExample.corpus_version == corpus.CORPUS_VERSION, DuelTrainingExample.year == example.year,
                DuelTrainingExample.stage == example.stage, DuelTrainingExample.original_slot == example.original_slot,
                DuelTrainingExample.beatmap_id == example.beatmap_id))
            if row is None:
                row = DuelTrainingExample(corpus_version=corpus.CORPUS_VERSION, source=example.source, year=example.year,
                                          stage=example.stage, original_slot=example.original_slot, beatmap_id=example.beatmap_id,
                                          beatmapset_id=example.beatmapset_id, fetched_at=now)
                session.add(row)
            row.mods = GROUP_MODS.get(example.original_slot[:2])
            row.revision_hash = digest
            row.normalized_label = corpus.label(example.original_slot)
            row.conflict = example.beatmap_id in clashes
            await session.commit()
        outcome = "filed" if digest else "no_file"
        counted[outcome] = counted.get(outcome, 0) + 1
        report(f"{example.year} {example.stage} {example.original_slot} {example.beatmap_id}: {outcome}")
        if pause:
            await asyncio.sleep(pause)
    return counted

def resolved(example, labels: dict[tuple, str]) -> tuple[Optional[str], bool]:
    cell = (example.corpus_version, example.year, example.stage, example.original_slot)
    if cell + (int(example.beatmap_id),) in labels:
        chosen, verified = labels[cell + (int(example.beatmap_id),)], True
    elif cell + (None,) in labels:
        chosen, verified = labels[cell + (None,)], True
    else:
        chosen, verified = corpus.label(example.original_slot) or example.normalized_label, False
    chosen = corpus.read_back(chosen, example.original_slot)
    return (None if chosen == corpus.EXCLUDED else chosen), verified

MISSING_STATUS = "missing"
MISSING_RETRY_AFTER = timedelta(days=7)


def missing_query(versions: Optional[tuple[str, ...]] = None, *, retry_after: Optional[timedelta] = MISSING_RETRY_AFTER,
                  now: Optional[datetime] = None):
    query = select(DuelTrainingExample).where(DuelTrainingExample.revision_hash.is_(None), DuelTrainingExample.excluded.isnot(True))
    if versions is not None:
        query = query.where(DuelTrainingExample.corpus_version.in_(versions))
    if retry_after is not None:
        cutoff = (now or utcnow()) - retry_after
        query = query.where(or_(
            DuelTrainingExample.ranked_status.is_(None),
            DuelTrainingExample.ranked_status != MISSING_STATUS,
            DuelTrainingExample.fetched_at <= cutoff,
        ))
    return query

async def load_missing(factory, fetch, folder: str, pause: float = 1.0, report=print, now: Optional[datetime] = None,
                       versions: Optional[tuple[str, ...]] = None, progress=None, osu=None,
                       retry_after: Optional[timedelta] = MISSING_RETRY_AFTER) -> dict[str, int]:
    now = now or utcnow()
    async with factory() as session:
        waiting = (await session.scalars(missing_query(versions, retry_after=retry_after, now=now))).all()
    counted: dict[str, int] = {}
    for done, row in enumerate(waiting, 1):
        example = corpus.Example(row.year, row.stage, row.original_slot, int(row.beatmap_id),
                                 int(row.beatmapset_id) if row.beatmapset_id else None, row.source)
        digest = await _example_file(factory, fetch, example, folder, now, osu=osu)
        async with factory() as session:
            held = await session.get(DuelTrainingExample, row.id)
            if held is not None:
                if digest:
                    revision = await session.scalar(select(DuelMapRevision).where(DuelMapRevision.hash == digest))
                    held.revision_hash = digest
                    if held.beatmapset_id is None and revision is not None and revision.beatmapset_id:
                        held.beatmapset_id = revision.beatmapset_id
                    if held.ranked_status == MISSING_STATUS:
                        held.ranked_status = None
                else:
                    held.ranked_status = MISSING_STATUS
                held.fetched_at = utcnow()
                await session.commit()
        outcome = "filed" if digest else "no_file"
        counted[outcome] = counted.get(outcome, 0) + 1
        report(f"{row.corpus_version} {row.original_slot} {row.beatmap_id}: {outcome}")
        if progress is not None:
            progress(done)
        if pause:
            await asyncio.sleep(pause)
    return counted

async def warm_batches(factory, fetch, folder: str, osu=None, pause: float = 0.25, report=print) -> dict[str, int]:
    counted = await load_missing(factory, fetch, folder, pause=pause, report=report, versions=(corpus.OWN_VERSION,), osu=osu)
    async with factory() as session:
        rows = (await session.scalars(select(DuelTrainingExample).where(
            DuelTrainingExample.corpus_version == corpus.OWN_VERSION,
            DuelTrainingExample.revision_hash.is_not(None),
            DuelTrainingExample.excluded.isnot(True),
        ))).all()
        hashes = sorted({row.revision_hash for row in rows if row.revision_hash})
        revisions: dict[str, DuelMapRevision] = {}
        plain_analyses: dict[str, DuelMapAnalysis] = {}
        for at in range(0, len(hashes), 500):
            chunk = hashes[at:at + 500]
            for rev in (await session.scalars(select(DuelMapRevision).where(DuelMapRevision.hash.in_(chunk)))).all():
                revisions[rev.hash] = rev
            for an in (await session.scalars(select(DuelMapAnalysis).where(
                DuelMapAnalysis.revision_hash.in_(chunk),
                DuelMapAnalysis.mods == SEEN_AS,
                DuelMapAnalysis.feature_version == FEATURE_VERSION,
            ))).all():
                plain_analyses[an.revision_hash] = an
    enriched = 0
    seen_hashes: set[str] = set()
    for row in rows:
        digest = row.revision_hash
        if not digest or digest in seen_hashes:
            continue
        seen_hashes.add(digest)
        rev = revisions.get(digest)
        plain = plain_analyses.get(digest)
        need_set = (row.beatmapset_id is None) or (rev is not None and rev.beatmapset_id is None)
        need_stars = plain is not None and plain.stars is None
        if not need_set and not need_stars:
            continue
        set_id = row.beatmapset_id or (rev.beatmapset_id if rev is not None else None)
        stars = await _example_stars(osu, int(row.beatmap_id)) if need_stars else None
        if (set_id is None or (need_stars and stars is None)) and fetch is not None:
            entry = await mirrors.describe(fetch, int(row.beatmap_id))
            if entry is not None:
                set_id = set_id or entry.get("beatmapset_id")
                if need_stars and stars is None and entry.get("stars"):
                    stars = float(entry["stars"])
        if set_id is None and stars is None:
            continue
        async with factory() as session:
            changed = False
            if set_id is not None:
                db_rev = await session.scalar(select(DuelMapRevision).where(DuelMapRevision.hash == digest))
                if db_rev is not None and db_rev.beatmapset_id is None:
                    db_rev.beatmapset_id = set_id
                    changed = True
                for ex in (await session.scalars(select(DuelTrainingExample).where(
                    DuelTrainingExample.revision_hash == digest, DuelTrainingExample.beatmapset_id.is_(None)))).all():
                    ex.beatmapset_id = set_id
                    ex.fetched_at = utcnow()
                    changed = True
            if stars is not None:
                db_plain = await session.scalar(select(DuelMapAnalysis).where(
                    DuelMapAnalysis.revision_hash == digest, DuelMapAnalysis.mods == SEEN_AS,
                    DuelMapAnalysis.feature_version == FEATURE_VERSION))
                if db_plain is not None and db_plain.stars is None:
                    db_plain.stars = stars
                    changed = True
            if changed:
                await session.commit()
                enriched += 1
        if pause:
            await asyncio.sleep(pause)
    if enriched:
        counted["enriched"] = enriched
    return counted

async def corpus_labels(session) -> dict[tuple, str]:
    rows = (await session.scalars(select(DuelCorpusLabel).order_by(DuelCorpusLabel.updated_at))).all()
    return {(row.corpus_version, row.year, row.stage, row.original_slot, int(row.beatmap_id) if row.beatmap_id is not None else None): row.label
            for row in rows}

async def reassess(factory, model, now: Optional[datetime] = None) -> dict[str, int]:
    from services.duels import kamerton

    now = now or utcnow()
    counted: dict[str, int] = {}
    async with factory() as session:
        waiting = (await session.scalars(select(DuelMapAssignment).where(DuelMapAssignment.state.in_([catalog.UNASSIGNED, catalog.AUTO_ASSIGNED]),
                                                                         DuelMapAssignment.admitted.is_(True)))).all()
        for assignment in waiting:
            plain, views, plain_stars = await seen_with_stars(session, assignment.revision_hash)
            if not plain or "NFHR" not in views:
                counted["no_analysis"] = counted.get("no_analysis", 0) + 1
                continue
            try:
                prediction = model.predict(plain, plain["effective"]["ar"], views["NFHR"]["effective"]["cs"], views, stars=plain_stars)
            except TypeError:
                prediction = model.predict(plain, plain["effective"]["ar"], views["NFHR"]["effective"]["cs"], views)
            why = kamerton.refusal(prediction)
            if why is None and prediction.slot in SLOT_MODS:
                revision = await session.scalar(
                    select(DuelMapRevision).where(
                        DuelMapRevision.beatmap_id == assignment.beatmap_id,
                        DuelMapRevision.hash == assignment.revision_hash,
                    )
                ) if assignment.revision_hash else None
                slotted_mods = "".join(SLOT_MODS[prediction.slot])
                if slotted_mods == SEEN_AS:
                    slot_stars = plain_stars
                else:
                    slotted = await session.scalar(
                        select(DuelMapAnalysis).where(
                            DuelMapAnalysis.revision_hash == assignment.revision_hash,
                            DuelMapAnalysis.mods == slotted_mods,
                            DuelMapAnalysis.feature_version == FEATURE_VERSION,
                        )
                    )
                    slot_stars = float(slotted.stars) if slotted is not None and slotted.stars is not None else plain_stars
                if slot_stars is not None and not in_catalogue(slot_stars):
                    why = "stars_range"
                elif catalog.slot_warnings(prediction.slot, revision, plain, views.get("NFHR"), stars=slot_stars, check_short_min=15.0):
                    why = "rule_blocked"
            outcome = await catalog.reconsider(session, int(assignment.beatmap_id), prediction.slot, prediction.probability, prediction.margin,
                                               model.version, why, now)
            if outcome is None:
                continue
            said = f"{outcome} {prediction.slot}" if outcome in ("proposed", "moved", "kept") else outcome
            counted[said] = counted.get(said, 0) + 1
        await session.commit()
    return counted
