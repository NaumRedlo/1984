import asyncio
import hashlib
import uuid
from dataclasses import replace
from datetime import datetime, timedelta
from typing import Any, Optional

from sqlalchemy import select

from db.models.duel import DuelAudit, DuelModelVersion
from services.duels import balance, kamerton
from utils.timeutils import utcnow

NAME = "kamerton"
FETCH_PAUSE = 1.0
NEW_LABELS_LEAST = 25
EVERY = timedelta(days=1)
HELD_OUT = 5
busy = asyncio.Lock()

def held_out(set_id: int) -> bool:
    return int(hashlib.sha256(str(set_id).encode()).hexdigest(), 16) % HELD_OUT == 0

async def missing_reanalysis(factory, folder: Optional[str] = None) -> int:
    import os

    from config.settings import DUEL_OSU_FOLDER
    from db.models.duel_catalog import DuelMapAnalysis, DuelMapRevision
    from services.duels.features import FEATURE_VERSION

    target = folder or DUEL_OSU_FOLDER
    if not target or not os.path.isdir(target):
        return 0
    async with factory() as session:
        all_hashes = set((await session.scalars(select(DuelMapRevision.hash).distinct())).all())
        done_hashes = set((await session.scalars(
            select(DuelMapAnalysis.revision_hash).where(DuelMapAnalysis.feature_version == FEATURE_VERSION).distinct()
        )).all())
    return sum(1 for digest in all_hashes - done_hashes if os.path.exists(os.path.join(target, f"{digest}.osu")))


async def unchanged(factory) -> bool:
    from services.duels.features import FEATURE_VERSION

    if await missing_reanalysis(factory) > 0:
        return False
    found = await kamerton.examples(factory)
    async with factory() as session:
        last = await session.scalar(select(DuelModelVersion).where(DuelModelVersion.version.like(f"{NAME}-%"))
                                    .order_by(DuelModelVersion.created_at.desc()))
    if last is None or (last.body or {}).get("features") != FEATURE_VERSION:
        return False
    return (last.report or {}).get("fingerprint") == kamerton.fingerprint(found)

async def missing_files(factory) -> int:
    from sqlalchemy import func

    from services.duels import corpus, importer

    async with factory() as session:
        return await session.scalar(select(func.count()).select_from(
            importer.missing_query((corpus.OWN_VERSION,)).subquery())) or 0

async def fetch_batches(factory, report, fetch=None, folder: Optional[str] = None, pause: float = FETCH_PAUSE) -> dict[str, int]:
    from config.settings import DUEL_OSU_FOLDER
    from services.duels import corpus, importer, mirrors

    total = await missing_files(factory)
    if not total:
        return {}
    report(phase="fetching", fetched=0, fetch_total=total)

    async def load(fetching):
        return await importer.load_missing(factory, fetching, folder or DUEL_OSU_FOLDER, pause, report=lambda text: None,
                                           versions=(corpus.OWN_VERSION,), progress=lambda done: report(fetched=done))

    if fetch is not None:
        return await load(fetch)
    import aiohttp

    async with aiohttp.ClientSession(timeout=aiohttp.ClientTimeout(total=120, sock_read=30)) as session:
        return await load(mirrors.aiohttp_fetch(session))

async def reanalyse_stored(factory, report, folder: Optional[str] = None) -> dict[str, int]:
    from config.settings import DUEL_OSU_FOLDER
    from services.duels import importer

    target = folder or DUEL_OSU_FOLDER
    missing = await missing_reanalysis(factory, target)
    if not missing:
        return {}
    report(phase="reanalysing", fetched=0, fetch_total=missing)
    processed = 0

    def on_item(_text: str) -> None:
        nonlocal processed
        processed += 1
        report(fetched=min(missing, processed))

    return await importer.reanalyse(factory, target, report=on_item)


def _people(found: list[kamerton.Example]) -> int:
    return sum(1 for example in found if example.verified or example.feedback_verified)

async def _number(session) -> int:
    names = list((await session.scalars(select(DuelModelVersion.version).where(DuelModelVersion.version.like(f"{NAME}-%")))).all())
    names += (await session.scalars(select(DuelAudit.target).where(DuelAudit.action == "delete_model", DuelAudit.target.like(f"{NAME}-%")))).all()
    return max((int(name.split("-", 1)[1]) for name in names if name.split("-", 1)[1].isdigit()), default=0) + 1

async def train(factory, steps: int = 400, now: Optional[datetime] = None, report=None) -> Optional[tuple[str, dict[str, Any]]]:
    async with busy:
        return await _train(factory, steps, now, report)

async def _train(factory, steps: int, now: Optional[datetime], report=None) -> Optional[tuple[str, dict[str, Any]]]:
    now = now or utcnow()
    emit = report or (lambda **_: None)
    emit(phase="gathering")
    examples = await kamerton.examples(factory)
    if len({example.slot for example in examples if example.slot in kamerton.SLOTS}) < 2:
        return None
    printed = kamerton.fingerprint(examples)
    async with factory() as session:
        last = await session.scalar(select(DuelModelVersion).where(DuelModelVersion.version.like(f"{NAME}-%"))
                                    .order_by(DuelModelVersion.created_at.desc()))
    if last is not None and (last.report or {}).get("fingerprint") == printed:
        return None
    judged, baseline, years = [], [], {}
    raw_folds = [
        (str(year), [example for example in examples if not example.own and not example.decided and not example.feedback_verified and example.year == year])
        for year in sorted({example.year for example in examples if not example.own and not example.decided and not example.feedback_verified})
    ]
    raw_folds.append(("queue", [example for example in examples if example.decided and example.slot != kamerton.OTHER and held_out(example.set_id)]))
    checks = []
    for name, group in raw_folds:
        held = [example for example in group if example.slot in kamerton.SLOTS and example.gate_valid()]
        sets = {example.set_id for example in group}
        rest = [example for example in examples if example.set_id not in sets]
        if held and len({example.slot for example in rest if example.slot in kamerton.SLOTS}) >= 2:
            checks.append((name, held, rest))
    unit = (kamerton.STACK_FOLDS + 2) * steps
    total = (len(checks) + 1) * unit + len(checks) + 1
    emit(maps=len(examples), total=total, completed=0, checks_total=len(checks), checks_done=0)
    loop = asyncio.get_running_loop()
    def reporter(offset):
        def progressed(done):
            loop.call_soon_threadsafe(lambda: emit(completed=offset + done))
        return progressed
    offset = 0
    for index, (name, held, rest) in enumerate(checks):
        emit(phase="validation", fold=name, checks_done=index)
        model = await asyncio.to_thread(kamerton.StackedModel.fit, rest, 0.01, steps, progress=reporter(offset))
        part = await asyncio.to_thread(kamerton.judged_on, model, held)
        # Compare top choices on identical unseen sets without fitting a second model.
        if model.nm3_offset:
            baseline.extend(await asyncio.to_thread(kamerton.judged_on, replace(model, nm3_offset=0.0), held))
        else:
            baseline.extend(part)
        years[name] = kamerton.summary(part)
        judged += part
        offset += unit + 1
        emit(completed=offset, checks_done=index + 1)
    emit(phase="fitting", fold=None)
    model = await asyncio.to_thread(kamerton.StackedModel.fit, examples, 0.01, steps, progress=reporter(offset))
    emit(phase="saving", completed=total - 1)
    async with factory() as session:
        number = await _number(session)
    version = f"{NAME}-{number}"
    model.version = version
    corpus = [example for example in examples if not example.decided and not example.feedback_verified]
    test_summary = kamerton.summary(judged)
    before = kamerton.summary(baseline)["per_slot"]["NM3"]
    nm3_check = {"without_offset": before, "with_offset": test_summary["per_slot"]["NM3"],
                 "changed": sum(a.best != b.best for a, b in zip(baseline, judged)),
                 "fixed": sum(a.best != b.best and b.best == b.truth for a, b in zip(baseline, judged)),
                 "lost": sum(a.best != b.best and a.best == a.truth for a, b in zip(baseline, judged))}
    rejected_ex = [example for example in examples if example.slot == kamerton.OTHER]
    known_ex = [example for example in examples if example.slot in kamerton.PARTS]
    quality_check = None
    if model.quality is not None and rejected_ex and known_ex:
        caught = sum(1 for ex in rejected_ex if not model.quality.accepts(ex.plain, ex.views))
        kept = sum(1 for ex in known_ex if model.quality.accepts(ex.plain, ex.views))
        quality_check = {
            "threshold": model.quality.threshold,
            "rejected_caught": round(caught / len(rejected_ex), 4),
            "approved_passed": round(kept / len(known_ex), 4),
        }
    found_report = {"name": NAME, "number": number, "kind": "stacked", "maps": len(examples), "corpus": len(corpus),
                    "own": sum(1 for example in corpus if example.own),
                    "queue": sum(1 for example in examples if example.decided and example.slot != kamerton.OTHER),
                    "rejected": sum(1 for example in examples if example.decided and example.slot == kamerton.OTHER),
                    "feedback_confirmed": sum(1 for example in examples if example.feedback_verified),
                    "secondary": sum(1 for example in examples if example.secondary),
                    "verified": sum(1 for example in corpus if example.verified),
                    "temperature": round(model.slots.temperature, 4),
                    "slot_temperatures": model.slot_temperatures or {},
                    "nm3_offset": model.nm3_offset, "nm3_check": nm3_check,
                    "quality_gate": model.quality is not None, "quality_check": quality_check,
                    "gbdt_weight": round(model.gbdt_weight, 4),
                    "gbdt_rounds": len(model.gbdt.trees) if model.gbdt is not None else 0,
                    "trusted": sorted(kamerton.trusted({"test": test_summary})),
                    "test": test_summary, "years": years, "fingerprint": printed}
    await balance.train(factory, version, model.dump(), found_report, _people(examples), now)
    return version, found_report

async def maybe_train(factory, now: Optional[datetime] = None, steps: int = 400) -> Optional[str]:
    if busy.locked() or running_job() is not None:
        return None
    now = now or utcnow()
    async with factory() as session:
        last = await session.scalar(select(DuelModelVersion).order_by(DuelModelVersion.created_at.desc()))
    if last is not None and now - last.created_at < EVERY:
        return None
    before = last.labels if last is not None and last.version.startswith(f"{NAME}-") else 0
    if _people(await kamerton.examples(factory)) - before < NEW_LABELS_LEAST:
        return None
    if running_job() is not None:
        return None
    made = await run_job(factory, open_job(now), steps, now)
    return made[0] if made is not None else None

JOBS_KEPT = 20
jobs: dict[str, dict[str, Any]] = {}

def open_job(now: Optional[datetime] = None) -> str:
    for old in [name for name, job in jobs.items() if job["state"] != "running"][:max(0, len(jobs) + 1 - JOBS_KEPT)]:
        del jobs[old]
    name = uuid.uuid4().hex[:12]
    jobs[name] = {"job": name, "state": "running", "version": None, "error": None, "started_at": (now or utcnow()).isoformat(), "finished_at": None, "phase": "queued", "completed": 0, "total": 0, "maps": 0, "fetched": 0, "fetch_total": 0, "checks_done": 0, "checks_total": 0, "fold": None, "revision": 0}
    return name

def running_job() -> Optional[str]:
    return next((name for name, job in jobs.items() if job["state"] == "running"), None)

def snapshot(name: Optional[str] = None) -> Optional[dict[str, Any]]:
    if name is None:
        name = running_job() or next(reversed(jobs), None)
    job = jobs.get(name)
    if job is None:
        return None
    end = datetime.fromisoformat(job["finished_at"]) if job["finished_at"] else utcnow()
    return {**job, "elapsed_seconds": max(0, int((end - datetime.fromisoformat(job["started_at"])).total_seconds()))}


async def run_job(factory, name: str, steps: int = 400, now: Optional[datetime] = None) -> Optional[tuple[str, dict[str, Any]]]:
    job = jobs[name]
    def report(**values):
        if job["state"] == "running":
            job.update(values)
            job["revision"] += 1
    try:
        await fetch_batches(factory, report)
        await reanalyse_stored(factory, report)
        made = await train(factory, steps, now=now, report=report)
    except asyncio.CancelledError:
        job.update(state="interrupted", finished_at=utcnow().isoformat(), revision=job["revision"] + 1)
        raise
    except Exception as error:
        job.update(state="failed", error=f"{type(error).__name__}: {error}"[:500], finished_at=utcnow().isoformat(), revision=job["revision"] + 1)
        raise
    job.update(state="done" if made is not None else "nothing_new", version=made[0] if made is not None else None,
               completed=job["total"] if made is not None else job["completed"], finished_at=utcnow().isoformat(), revision=job["revision"] + 1)
    return made
