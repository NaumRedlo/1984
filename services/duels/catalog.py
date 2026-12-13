from datetime import datetime
from typing import Any, Optional

from sqlalchemy import select

from db.models.duel_catalog import DuelAssignmentLog, DuelMapAssignment, DuelMapRevision
from services.duels import tags
from services.duels.rules import HR2_CS_LIMIT, PEAK_LIMIT, SLOTS, min_length_for, reserved
from utils.timeutils import utcnow

UNASSIGNED = "UNASSIGNED"
AUTO_ASSIGNED = "AUTO_ASSIGNED"
HUMAN_APPROVED = "HUMAN_APPROVED"
REJECTED = "REJECTED"
QUARANTINED = "QUARANTINED"

EXEMPLARY = "exemplary"
FITS = "fits"
BORDERLINE = "borderline"
TIERS = (EXEMPLARY, FITS, BORDERLINE)
REASONS = ("jumps", "turns", "streams", "bursts", "triplets", "rhythm", "sliders", "low_ar", "small_circles", "stamina")
MOST_REASONS = 3

CONFIDENT = (0.80, 0.20)
UNCERTAIN = (0.60, 0.10)

KEEP = object()

def secondary_of(row: Optional[DuelMapAssignment]) -> Optional[str]:
    held = row.secondary_slots if row is not None else None
    return held[0] if isinstance(held, list) and held else None

class CatalogRefusal(Exception):
    def __init__(self, code: str):
        super().__init__(code)
        self.code = code

def confidence_level(probability: Optional[float], margin: Optional[float]) -> Optional[str]:
    if probability is None or margin is None:
        return None
    if probability >= CONFIDENT[0] and margin >= CONFIDENT[1]:
        return "confident"
    if probability >= UNCERTAIN[0] and margin >= UNCERTAIN[1]:
        return "uncertain"
    return None

def _view(row: Optional[DuelMapAssignment]) -> Optional[dict[str, Any]]:
    if row is None:
        return None
    return {"slot": row.slot, "secondary": secondary_of(row), "tier": row.tier, "reasons": list(row.reasons or []), "state": row.state, "confidence": row.confidence, "margin": row.margin,
            "version": row.assignment_version, "revision": row.revision_hash, "admitted": row.admitted,
            "locked": row.locked_at is not None}

async def _log(session, beatmap_id: int, actor_id: Optional[int], action: str, before, after, reason: Optional[str], now: datetime):
    session.add(DuelAssignmentLog(beatmap_id=beatmap_id, actor_id=actor_id, action=action, before=before, after=after,
                                  reason=reason, created_at=now))

async def _row(session, beatmap_id: int) -> Optional[DuelMapAssignment]:
    return await session.scalar(select(DuelMapAssignment).where(DuelMapAssignment.beatmap_id == beatmap_id).with_for_update())

async def propose(session, beatmap_id: int, slot: str, probability: float, margin: float, version: str,
                  now: Optional[datetime] = None, unsure_again: bool = False) -> dict[str, Any]:
    now = now or utcnow()
    if slot not in SLOTS:
        raise CatalogRefusal("UNKNOWN_SLOT")
    row = await _row(session, beatmap_id)
    before = _view(row)
    if row is not None and row.state in (HUMAN_APPROVED, REJECTED, QUARANTINED):
        raise CatalogRefusal("DECIDED_BY_HUMAN" if row.state != QUARANTINED else "QUARANTINED")
    if unsure_again and row is not None and row.state == AUTO_ASSIGNED and confidence_level(row.confidence, row.margin) != "confident":
        row.slot = None
    if row is not None and row.slot is not None and row.slot != slot:
        raise CatalogRefusal("SLOT_FIXED")
    level = confidence_level(probability, margin)
    if row is None:
        row = DuelMapAssignment(beatmap_id=beatmap_id)
        session.add(row)
    if row.slot is None:
        row.slot = slot if level else None
    row.state = AUTO_ASSIGNED if row.slot is not None and level else UNASSIGNED
    row.confidence = probability
    row.margin = margin
    row.assignment_version = version
    row.updated_at = now
    await session.flush()
    await _log(session, beatmap_id, None, "propose", before, _view(row), level or "below_threshold", now)
    return _view(row)

async def reconsider(session, beatmap_id: int, slot: Optional[str], probability: float, margin: float, version: str,
                     why: Optional[str], now: Optional[datetime] = None) -> Optional[str]:
    now = now or utcnow()
    row = await _row(session, beatmap_id)
    if row is None or row.state not in (UNASSIGNED, AUTO_ASSIGNED):
        return None
    before = _view(row)
    level = confidence_level(probability, margin) if why is None and slot in SLOTS else None
    if level:
        outcome = "moved" if row.slot not in (None, slot) else ("kept" if row.state == AUTO_ASSIGNED else "proposed")
        row.slot, row.state = slot, AUTO_ASSIGNED
    elif row.slot is not None:
        outcome = "revoked"
        row.slot, row.state = None, UNASSIGNED
    else:
        outcome = why or "below_threshold"
        row.state = UNASSIGNED
    row.confidence, row.margin, row.assignment_version, row.updated_at = probability, margin, version, now
    await session.flush()
    await _log(session, beatmap_id, None, {"moved": "move", "revoked": "revoke"}.get(outcome, "propose"), before, _view(row),
               level or why or "below_threshold", now)
    return outcome

def _decide(row, decision: str, slot: Optional[str]) -> None:
    if decision in ("APPROVE", "MOVE") and row.state == REJECTED:
        raise CatalogRefusal("REJECTED_STAYS")
    if decision == "APPROVE":
        wanted = slot or row.slot
        if wanted not in SLOTS and not reserved(wanted or ""):
            raise CatalogRefusal("UNKNOWN_SLOT")
        if row.slot is not None and wanted != row.slot:
            raise CatalogRefusal("SLOT_FIXED")
        row.slot = wanted
        row.state = HUMAN_APPROVED
    elif decision == "MOVE":
        if slot not in SLOTS and not reserved(slot or ""):
            raise CatalogRefusal("UNKNOWN_SLOT")
        row.slot = slot
        row.state = HUMAN_APPROVED
    elif decision == "REJECT":
        row.state = REJECTED
    elif decision == "QUARANTINE":
        row.state = QUARANTINED
    else:
        raise CatalogRefusal("UNKNOWN_DECISION")

def _second(row, decision: str, secondary: Any) -> None:
    if decision not in ("APPROVE", "MOVE") or secondary is KEEP:
        if secondary_of(row) == row.slot:
            row.secondary_slots = None
        return
    if secondary not in (None, "") and (secondary == row.slot or (secondary not in SLOTS and not reserved(secondary))):
        raise CatalogRefusal("UNKNOWN_SECONDARY")
    row.secondary_slots = [secondary] if secondary else None

def _grade(row, decision: str, tier: Any, reasons: Any) -> None:
    if decision not in ("APPROVE", "MOVE"):
        row.tier, row.reasons = None, None
        return
    if tier is not KEEP and tier not in TIERS:
        raise CatalogRefusal("UNKNOWN_TIER")
    if reasons is not KEEP:
        if not isinstance(reasons, list) or any(reason not in REASONS for reason in reasons):
            raise CatalogRefusal("UNKNOWN_REASON")
        reasons = list(dict.fromkeys(reasons))
        if len(reasons) > MOST_REASONS:
            raise CatalogRefusal("TOO_MANY_REASONS")
        row.reasons = reasons or None
    row.tier = (row.tier or FITS) if tier is KEEP else tier

async def _state_before_rejection(session, beatmap_id: int) -> str:
    log = await session.scalar(select(DuelAssignmentLog).where(DuelAssignmentLog.beatmap_id == beatmap_id, DuelAssignmentLog.action == "reject")
                               .order_by(DuelAssignmentLog.id.desc()).limit(1))
    was = ((log.before or {}).get("state") if log is not None else None)
    return was if was in (UNASSIGNED, AUTO_ASSIGNED, HUMAN_APPROVED) else UNASSIGNED

async def review(session, beatmap_id: int, decision: str, reviewer_id: int, note: str, slot: Optional[str] = None,
                 now: Optional[datetime] = None, secondary: Any = KEEP, tier: Any = KEEP, reasons: Any = KEEP) -> dict[str, Any]:
    now = now or utcnow()
    row = await _row(session, beatmap_id)
    if row is None:
        raise CatalogRefusal("NOT_FOUND")
    before = _view(row)
    if decision == "RESTORE":
        if row.state != REJECTED:
            raise CatalogRefusal("NOT_REJECTED")
        row.state = await _state_before_rejection(session, beatmap_id)
        if row.state == UNASSIGNED and row.slot is not None and row.confidence is None:
            row.slot = None
        row.reviewer_id, row.reviewed_at, row.note, row.updated_at = reviewer_id, now, note, now
        await session.flush()
        await _log(session, beatmap_id, reviewer_id, "restore", before, _view(row), note, now)
        return _view(row)
    _decide(row, decision, slot)
    _second(row, decision, secondary)
    _grade(row, decision, tier, reasons)
    row.reviewer_id = reviewer_id
    row.reviewed_at = now
    row.note = note
    row.updated_at = now
    await session.flush()
    await _log(session, beatmap_id, reviewer_id, decision.lower(), before, _view(row), note, now)
    return _view(row)

async def quarantine(session, beatmap_id: int, reason: str, now: Optional[datetime] = None) -> Optional[dict[str, Any]]:
    now = now or utcnow()
    row = await _row(session, beatmap_id)
    if row is None or row.state in (REJECTED, QUARANTINED):
        return _view(row)
    before = _view(row)
    row.state = QUARANTINED
    row.note = reason
    row.updated_at = now
    await session.flush()
    await _log(session, beatmap_id, None, "quarantine", before, _view(row), reason, now)
    return _view(row)

async def lock(session, beatmap_ids: list[int], now: Optional[datetime] = None) -> None:
    now = now or utcnow()
    rows = (await session.scalars(
        select(DuelMapAssignment).where(DuelMapAssignment.beatmap_id.in_(beatmap_ids)).with_for_update()
    )).all()
    for row in rows:
        if row.locked_at is None:
            row.locked_at = now
            await _log(session, row.beatmap_id, None, "lock", None, _view(row), None, now)
    await session.flush()

async def revision(session, beatmap_id: int, digest: str, *, beatmapset_id: Optional[int] = None, ranked_status: Optional[str] = None,
                   mapper: Optional[str] = None, source: Optional[str] = None, object_count: Optional[int] = None,
                   format_version: Optional[int] = None, now: Optional[datetime] = None) -> tuple[DuelMapRevision, bool]:
    now = now or utcnow()
    held = await session.scalar(select(DuelMapRevision).where(DuelMapRevision.beatmap_id == beatmap_id,
                                                             DuelMapRevision.hash == digest))
    if held is not None:
        if await _row(session, beatmap_id) is None:
            session.add(DuelMapAssignment(beatmap_id=beatmap_id, state=UNASSIGNED, revision_hash=digest, admitted=False, updated_at=now))
            await session.flush()
        return held, False
    made = DuelMapRevision(beatmap_id=beatmap_id, beatmapset_id=beatmapset_id, hash=digest, ranked_status=ranked_status,
                           mapper=mapper, source=source, object_count=object_count, format_version=format_version,
                           status="pending", downloaded_at=now)
    session.add(made)
    row = await _row(session, beatmap_id)
    if row is not None and row.revision_hash != digest:
        before = _view(row)
        row.revision_hash = digest
        row.admitted = False
        row.updated_at = now
        await _log(session, beatmap_id, None, "revision", before, _view(row), "map_revision_changed", now)
    elif row is None:
        session.add(DuelMapAssignment(beatmap_id=beatmap_id, state=UNASSIGNED, revision_hash=digest, admitted=False, updated_at=now))
    await session.flush()
    return made, True

async def admit(session, beatmap_id: int, digest: str, ok: bool, reason: Optional[str] = None,
                now: Optional[datetime] = None) -> None:
    now = now or utcnow()
    made = await session.scalar(select(DuelMapRevision).where(DuelMapRevision.beatmap_id == beatmap_id,
                                                             DuelMapRevision.hash == digest).with_for_update())
    if made is None:
        raise CatalogRefusal("NOT_FOUND")
    made.status = "ok" if ok else "quarantined"
    made.reason = reason
    row = await _row(session, beatmap_id)
    if row is not None and row.revision_hash == digest:
        row.admitted = ok
        row.updated_at = now
    if not ok:
        await quarantine(session, beatmap_id, reason or "parse_failed", now)
    await session.flush()

def barred(revision_row: DuelMapRevision, length: Optional[float] = None) -> bool:
    return tags.trimmed(revision_row.title, revision_row.version, length=length)

def doubted(revision_row: DuelMapRevision, length: Optional[float] = None) -> bool:
    return tags.doubted(revision_row.title, revision_row.version, length=length) or tags.tagged_short(revision_row.tags, length=length)

def playable(row: DuelMapAssignment, revision_row: Optional[DuelMapRevision], trusted: Optional[frozenset[str]] = None,
             length: Optional[float] = None) -> Optional[str]:
    if row.slot not in SLOTS or not row.admitted or revision_row is None or revision_row.status != "ok" or barred(revision_row, length=length):
        return None
    if revision_row.ranked_status != "ranked" and row.state != HUMAN_APPROVED:
        return None
    if row.state == HUMAN_APPROVED:
        return "human"
    if row.state == AUTO_ASSIGNED and (trusted is None or row.slot in trusted) and not doubted(revision_row, length=length):
        return confidence_level(row.confidence, row.margin)
    return None


def slot_warnings(slot: Optional[str], revision: Optional[DuelMapRevision], plain: Optional[dict[str, Any]],
                  hr: Optional[dict[str, Any]], *, stars: Optional[float] = None,
                  settings: Optional[dict[str, Any]] = None, length_override: Optional[float] = None,
                  check_short_min: float = 0.0) -> list[str]:
    """Return deterministic slot-rule violations (excluding reviewer/player feedback)."""
    from services.duels.slot_model import hd2_ar_limit

    warnings: list[str] = []
    raw_length = length_override if isinstance(length_override, (int, float)) and float(length_override) > 0 else (plain or {}).get("length_seconds")
    length_val = float(raw_length) if isinstance(raw_length, (int, float)) and float(raw_length) > 0 else None
    if revision is not None and (barred(revision, length=length_val) or doubted(revision, length=length_val)):
        warnings.append("trimmed")
    plain_eff = (plain or {}).get("effective") or {}
    hr_eff = (hr or {}).get("effective") or {}
    ar = plain_eff.get("ar")
    if ar is None and settings is not None:
        ar = settings.get("ar")
    if slot == "HD2" and isinstance(ar, (int, float)) and float(ar) > hd2_ar_limit(stars):
        warnings.append("ar_high")
    hr_cs = hr_eff.get("cs")
    if hr_cs is None:
        base_cs = plain_eff.get("cs")
        if base_cs is None and settings is not None:
            base_cs = settings.get("cs")
        if isinstance(base_cs, (int, float)):
            hr_cs = min(10.0, float(base_cs) * 1.3)
    if slot == "HR2" and isinstance(hr_cs, (int, float)) and float(hr_cs) < HR2_CS_LIMIT - 1e-6:
        warnings.append("cs_low")
    min_len = min_length_for(slot)
    if length_val is not None and length_val >= check_short_min and length_val < min_len:
        warnings.append("short")
    peak = ((plain or {}).get("strain") or {}).get("peak_concentration")
    if isinstance(peak, (int, float)) and float(peak) > PEAK_LIMIT:
        warnings.append("spiky")
    return warnings
