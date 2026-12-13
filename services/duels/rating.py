import hashlib
import json
from datetime import datetime, timedelta
from typing import Any, Optional

from sqlalchemy import select

from db.models.duel import Duel, DuelGlicko, DuelParticipant, DuelRatingChange, DuelRatingPeriod, DuelRatingResult
from services.duels import glicko
from services.duels.rules import PARAMETERS
from utils.logger import get_logger
from utils.timeutils import utcnow

logger = get_logger("duels.rating")

VERSION = "glicko2-v1"
PERIOD_SECONDS = PARAMETERS["rating_period_seconds"]
EPOCH = datetime(1970, 1, 1)
WEEK_EPOCH = datetime(1970, 1, 5)
WEEK_SECONDS = 7 * 24 * 3600
IDLE_PERIOD_SECONDS = WEEK_SECONDS

def period_of(moment: datetime) -> int:
    return int((moment - EPOCH).total_seconds()) // PERIOD_SECONDS

def period_end(period: int) -> datetime:
    return EPOCH + timedelta(seconds=(period + 1) * PERIOD_SECONDS)

def week_of(moment: datetime) -> int:
    return int((moment - WEEK_EPOCH).total_seconds()) // WEEK_SECONDS

def week_start(week: int) -> datetime:
    return WEEK_EPOCH + timedelta(seconds=week * WEEK_SECONDS)

def next_week_start(moment: datetime) -> datetime:
    return week_start(week_of(moment) + 1)

async def record(session, duel: Duel, people: list[DuelParticipant], reason: str, now: datetime, version: str = VERSION) -> int:
    if duel.mode != "rated" or duel.winner_id is None:
        return 0
    period = period_of(now)
    made = 0
    for person in people:
        other = next(p for p in people if p.player_id != person.player_id)
        session.add(DuelRatingResult(version=version, duel_id=duel.id, player_id=person.player_id, opponent_id=other.player_id,
                                     result=1.0 if duel.winner_id == person.player_id else 0.0, calibrates=reason == "played",
                                     reason=reason, period=period))
        made += 1
    return made

async def _held(session, player_id: int, version: str) -> DuelGlicko:
    row = await session.scalar(select(DuelGlicko).where(DuelGlicko.player_id == player_id, DuelGlicko.version == version))
    if row is None:
        row = DuelGlicko(player_id=player_id, version=version, rating=glicko.START_RATING, rd=glicko.START_RD,
                         sigma=glicko.START_SIGMA, calibration_count=0)
        session.add(row)
        await session.flush()
    return row

def as_rating(row: DuelGlicko, period: int) -> glicko.Rating:
    current = glicko.Rating(row.rating, row.rd, row.sigma)
    skipped = period - row.last_period - 1 if row.last_period is not None else 0
    if skipped <= 0:
        return current
    idle_units = (skipped * PERIOD_SECONDS) / IDLE_PERIOD_SECONDS
    return glicko.idle(current, idle_units)

async def process(factory, period: int, now: Optional[datetime] = None, version: str = VERSION) -> str:
    now = now or utcnow()
    if period_end(period) > now:
        return "open"
    async with factory() as session:
        async with session.begin():
            row = await session.scalar(select(DuelRatingPeriod).where(DuelRatingPeriod.version == version,
                                                                     DuelRatingPeriod.period == period).with_for_update())
            if row is not None and row.state == "done":
                return "done"
            if row is None:
                row = DuelRatingPeriod(version=version, period=period, state="running")
                session.add(row)
                await session.flush()
            results = list((await session.scalars(
                select(DuelRatingResult).where(DuelRatingResult.version == version, DuelRatingResult.period == period,
                                               DuelRatingResult.processed_at.is_(None))
                .order_by(DuelRatingResult.player_id, DuelRatingResult.duel_id)
            )).all())
            players = sorted({result.player_id for result in results} | {result.opponent_id for result in results})
            rows = {player: await _held(session, player, version) for player in players}
            start = {player: as_rating(rows[player], period) for player in players}
            digest = hashlib.sha256(json.dumps([[r.duel_id, r.player_id, r.opponent_id, r.result] for r in results],
                                               separators=(",", ":")).encode()).hexdigest()
            for player in sorted({result.player_id for result in results}):
                games = [glicko.Game(start[result.opponent_id], result.result) for result in results if result.player_id == player]
                after = glicko.update(start[player], games)
                held = rows[player]
                session.add(DuelRatingChange(version=version, period=period, player_id=player,
                                             before={"rating": held.rating, "rd": held.rd, "sigma": held.sigma},
                                             after={"rating": after.rating, "rd": after.rd, "sigma": after.sigma}, input_hash=digest))
                held.rating, held.rd, held.sigma = after.rating, after.rd, after.sigma
                held.last_period = period
                held.calibration_count += sum(1 for result in results if result.player_id == player and result.calibrates)
                held.updated_at = now
            for result in results:
                result.processed_at = now
            row.state = "done"
            row.input_hash = digest
            row.completed_at = now
            return "done"

async def sweep(factory, now: Optional[datetime] = None, version: str = VERSION) -> int:
    now = now or utcnow()
    async with factory() as session:
        waiting = sorted(set((await session.scalars(
            select(DuelRatingResult.period).where(DuelRatingResult.version == version, DuelRatingResult.processed_at.is_(None))
        )).all()))
    done = 0
    for period in waiting:
        if period_end(period) > now:
            break
        try:
            if await process(factory, period, now, version) == "done":
                done += 1
        except glicko.RatingFailure as failure:
            logger.error("rating period %s was not applied: %s", period, failure)
            break
    return done

async def projection(session, duel: Duel, viewer_id: Optional[int], version: str = VERSION) -> Optional[dict[str, int]]:
    if duel.mode != "rated" or duel.winner_id is None or viewer_id is None:
        return None
    people = (await session.scalars(select(DuelParticipant).where(DuelParticipant.duel_id == duel.id))).all()
    if viewer_id not in {person.player_id for person in people} or len(people) != 2:
        return None
    other = next(person.player_id for person in people if person.player_id != viewer_id)
    period = period_of(duel.finalized_at or utcnow())

    async def held(player_id: int) -> glicko.Rating:
        row = await session.scalar(select(DuelGlicko).where(DuelGlicko.player_id == player_id, DuelGlicko.version == version))
        return as_rating(row, period) if row is not None else glicko.Rating()

    before = await held(viewer_id)
    after = glicko.update(before, [glicko.Game(await held(other), 1.0 if duel.winner_id == viewer_id else 0.0)])
    return {"before": round(before.rating), "after": round(after.rating)}

async def _banners(session, people: list[DuelParticipant], now: datetime) -> dict[int, str]:
    ids = [person.player_id for person in people]
    if not ids:
        return {}
    from db.models.billing import BillingSubscription
    from db.models.player import Player
    from services.render_farm import billing, subscriptions

    rows = (await session.execute(select(Player.id, Player.osu_user_id, Player.cover_url).where(Player.id.in_(ids)))).all()
    covers = {pid: (osu_id, (cover or "").strip()) for pid, osu_id, cover in rows if (cover or "").strip()}
    if not covers:
        return {}
    try:
        subs = (await session.scalars(select(BillingSubscription).where(BillingSubscription.player_id.in_(list(covers.keys()))))).all()
    except Exception:
        subs = []
    by_player: dict[int, list] = {}
    for sub in subs:
        by_player.setdefault(sub.player_id, []).append(sub)
    allowed: dict[int, str] = {}
    for pid, (osu_id, cover) in covers.items():
        if osu_id in billing.CREATORS or any(subscriptions.counted(sub, now) for sub in by_player.get(pid, ())):
            allowed[pid] = cover
    return allowed


async def meeting(session, duel: Duel, version: str = VERSION) -> dict[str, Any]:
    people = (await session.scalars(select(DuelParticipant).where(DuelParticipant.duel_id == duel.id))).all()
    ids = [person.player_id for person in people]
    done = (await session.execute(
        select(Duel.id, Duel.winner_id, DuelParticipant.player_id).join(DuelParticipant, DuelParticipant.duel_id == Duel.id)
        .where(DuelParticipant.player_id.in_(ids or [0]), Duel.state == "COMPLETED", Duel.winner_id.is_not(None), Duel.id != duel.id)
    )).all()
    now = utcnow()
    period = period_of(now)
    banners = await _banners(session, people, now)
    found: dict[str, Any] = {"players": {}, "between": {}}
    for player in ids:
        row = await session.scalar(select(DuelGlicko).where(DuelGlicko.player_id == player, DuelGlicko.version == version))
        shown = as_rating(row, period) if row is not None else None
        calibrating = row is None or row.calibration_count < PARAMETERS["calibration_series"]
        mine = {duel_id: winner for duel_id, winner, who in done if who == player}
        entry: dict[str, Any] = {
            "rating": None if calibrating or shown is None else round(shown.rating), "rd": round(shown.rd) if shown is not None else None,
            "won": sum(1 for winner in mine.values() if winner == player), "lost": sum(1 for winner in mine.values() if winner != player),
        }
        if player in banners:
            entry["cover"] = banners[player]
        found["players"][str(player)] = entry
    if len(ids) == 2:
        first = {duel_id: winner for duel_id, winner, who in done if who == ids[0]}
        shared = {duel_id: winner for duel_id, winner, who in done if who == ids[1] and duel_id in first}
        found["between"] = {str(player): sum(1 for winner in shared.values() if winner == player) for player in ids}
    return found

async def standing(factory, player_id: int, now: Optional[datetime] = None, version: str = VERSION) -> dict[str, Any]:
    now = now or utcnow()
    async with factory() as session:
        row = await session.scalar(select(DuelGlicko).where(DuelGlicko.player_id == player_id, DuelGlicko.version == version))
    if row is None:
        return {"calibrating": True, "played": 0, "needed": PARAMETERS["calibration_series"], "rating": None, "rd": None,
                "next_update": period_end(period_of(now)).isoformat() + "Z"}
    shown = as_rating(row, period_of(now))
    calibrating = row.calibration_count < PARAMETERS["calibration_series"]
    return {"calibrating": calibrating, "played": row.calibration_count, "needed": PARAMETERS["calibration_series"],
            "rating": None if calibrating else round(shown.rating), "rd": round(shown.rd), "provisional": round(shown.rating),
            "next_update": period_end(period_of(now)).isoformat() + "Z"}


async def _apply_reset(session, now: datetime, version: str, audit_version: str, audit_period: int, reason: str) -> int:
    rows = (await session.scalars(select(DuelGlicko).where(DuelGlicko.version == version).with_for_update())).all()
    reset_count = 0
    for held in rows:
        unchanged = (
            held.rating == glicko.START_RATING
            and held.rd == glicko.START_RD
            and held.sigma == glicko.START_SIGMA
            and held.calibration_count == 0
            and held.last_period is None
        )
        if not unchanged:
            existing_audit = await session.scalar(
                select(DuelRatingChange.id).where(
                    DuelRatingChange.version == audit_version,
                    DuelRatingChange.period == audit_period,
                    DuelRatingChange.player_id == held.player_id,
                )
            )
            if existing_audit is None:
                session.add(DuelRatingChange(
                    version=audit_version,
                    period=audit_period,
                    player_id=held.player_id,
                    before={"rating": held.rating, "rd": held.rd, "sigma": held.sigma, "calibration_count": held.calibration_count},
                    after={"rating": glicko.START_RATING, "rd": glicko.START_RD, "sigma": glicko.START_SIGMA, "calibration_count": 0},
                    input_hash=reason[:64],
                ))
            held.rating = glicko.START_RATING
            held.rd = glicko.START_RD
            held.sigma = glicko.START_SIGMA
            held.calibration_count = 0
            held.last_period = None
            held.updated_at = now
            reset_count += 1
    pending = (await session.scalars(
        select(DuelRatingResult).where(DuelRatingResult.version == version, DuelRatingResult.processed_at.is_(None)).with_for_update()
    )).all()
    for result in pending:
        result.processed_at = now
    return reset_count


async def reset_all(factory, now: Optional[datetime] = None, version: str = VERSION, reason: str = "manual_reset") -> int:
    now = now or utcnow()
    audit_version = f"{version}:reset"[:32]
    audit_period = int((now - EPOCH).total_seconds())
    async with factory() as session:
        async with session.begin():
            count = await _apply_reset(session, now, version, audit_version, audit_period, reason)
    logger.info("duel rating reset (%s): reset %d players", reason, count)
    return count


async def reset_weekly(factory, now: Optional[datetime] = None, version: str = VERSION) -> int:
    now = now or utcnow()
    week = week_of(now)
    marker_version = f"{version}:weekly"[:32]
    async with factory() as session:
        async with session.begin():
            marker = await session.scalar(
                select(DuelRatingPeriod).where(DuelRatingPeriod.version == marker_version, DuelRatingPeriod.period == week).with_for_update()
            )
            if marker is not None and marker.state == "done":
                return 0
            had_previous = await session.scalar(
                select(DuelRatingPeriod.period).where(DuelRatingPeriod.version == marker_version, DuelRatingPeriod.period < week).limit(1)
            ) is not None
            cutoff = week_start(week)
            has_old_rating = await session.scalar(
                select(DuelGlicko.player_id).where(DuelGlicko.version == version, DuelGlicko.updated_at < cutoff).limit(1)
            ) is not None
            if had_previous or has_old_rating:
                count = await _apply_reset(session, now, version, marker_version, week, f"weekly_reset:{week}")
                tag = f"weekly_reset:{week}"
            else:
                count = 0
                tag = f"weekly_baseline:{week}"
            if marker is None:
                session.add(DuelRatingPeriod(version=marker_version, period=week, state="done", input_hash=tag, completed_at=now))
            else:
                marker.state = "done"
                marker.input_hash = tag
                marker.completed_at = now
    if count:
        logger.info("weekly duel rating reset for week %s: reset %d players", week, count)
    return count
