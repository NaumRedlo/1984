import math
import secrets
from dataclasses import dataclass
from datetime import datetime, timedelta
from typing import Callable, Optional

from sqlalchemy import case, func, select

from db.models.duel import Duel, DuelEvent, DuelGlicko, DuelLease, DuelModelVersion, DuelParticipant, DuelQueueEntry
from db.models.duel_catalog import DuelMapAnalysis, DuelMapAssignment, DuelMapRevision
from db.models.player import Player
from services.duels import catalog, generator, glicko, kamerton, portfolio, states
from services.duels.features import FEATURE_VERSION
from services.duels.generator import SLOT_MODS, Skill
from services.duels.rating import VERSION, as_rating, is_uninitialized, period_of
from services.duels.rules import PARAMETERS, RULES_VERSION, SLOTS, in_catalogue
from services.duels.service import Step
from utils.timeutils import utcnow

WINDOWS = (
    (60, 0.40, 0.60, 0.6),
    (180, 0.35, 0.65, 0.8),
    (600, 0.30, 0.70, 1.0),
    (900, 0.20, 0.80, 1.5),
    (None, 0.10, 0.90, 2.5),
)
REPEAT_COOLDOWN = timedelta(minutes=30)
REPEAT_WITHIN = timedelta(minutes=60)
REPEAT_RELAX_SECONDS = 180
MEETINGS_WITHIN = timedelta(hours=24)
MEETINGS_MOST = 2
OVER_MEETINGS_PENALTY = 0.65
UNKNOWN_PENALTY = 0.5
CALIBRATION_PAIR_BONUS = 0.05
NEAR_BEST = 0.04
MAX_RATING_GAP = 400 * math.log10(WINDOWS[-1][2] / WINDOWS[-1][1])
STALE_QUEUE_SECONDS = 120
NO_POOL = ("range_declined",)
NO_POOL_REST = timedelta(minutes=10)
DODGE_WINDOW = timedelta(hours=1)
DODGE_COOLDOWNS = (60, 180, 600)
DODGE_REASONS = ("offer_declined", "offer_expired")
EXACT_PAIRING_LIMIT = 12

@dataclass(frozen=True)
class Seeker:
    entry_id: int
    player_id: int
    enqueued_at: datetime
    rating: float
    theta: Optional[float]
    client: str = "stable"
    calibrating: bool = False
    rd: float = 0.0
    skills: Optional[dict[str, Skill]] = None

def window(waited: float) -> tuple[float, float, float]:
    for limit, low, high, spread in WINDOWS:
        if limit is None or waited < limit:
            return low, high, spread
    raise AssertionError

def price(first: Seeker, second: Seeker, waited: float, repeat: bool, over_meetings: int = 0) -> Optional[float]:
    low, high, spread = window(waited)
    # Uncertainty helps placements, but never expand beyond the final rating window.
    if abs(first.rating - second.rating) > MAX_RATING_GAP:
        return None
    p = glicko.closeness(first.rating, second.rating, first.rd, second.rd)
    if not low <= p <= high:
        return None
    known = [s.theta for s in (first, second) if s.theta is not None]
    if len(known) == 2:
        distance, extra = abs(known[0] - known[1]), 0.0
    elif len(known) == 1:
        distance, extra = 0.0, UNKNOWN_PENALTY
    else:
        distance, extra = 0.0, 0.0
    if distance > spread:
        return None
    bonus = CALIBRATION_PAIR_BONUS if (first.calibrating and second.calibrating) else 0.0
    repeat_extra = OVER_MEETINGS_PENALTY * max(0, over_meetings)
    return max(0.0, 2 * abs(p - 0.5) + 0.5 * min(distance, 2.0) + 0.2 * (1.0 if repeat else 0.0) + extra + repeat_extra - bonus)

async def _seekers(session, now: datetime, present: Callable[[int], bool]) -> list[Seeker]:
    entries = (await session.scalars(select(DuelQueueEntry).join(DuelLease, DuelLease.player_id == DuelQueueEntry.player_id)
                                     .where(DuelQueueEntry.status == "waiting", DuelQueueEntry.mode == "rated", DuelLease.kind == "queue")
                                     .order_by(DuelQueueEntry.enqueued_at, DuelQueueEntry.id))).all()
    entries = [entry for entry in entries if present(entry.player_id)
               or (now - entry.heartbeat_at).total_seconds() <= PARAMETERS["app_absence_seconds"]]
    if len(entries) < 2:
        return []
    ratings = {row.player_id: row for row in (await session.scalars(select(DuelGlicko).where(
        DuelGlicko.player_id.in_([entry.player_id for entry in entries]), DuelGlicko.version == VERSION))).all()}
    found = []
    for entry in entries:
        held = ratings.get(entry.player_id)
        seen = await portfolio.observations_of(session, entry.player_id)
        shift = await portfolio.difficulty_shift_of(session, entry.player_id, now)
        est = portfolio.estimate(seen, now) if seen else None
        theta = est.theta + shift if est is not None else None
        skills, _ = portfolio.profile(seen, now, shift=shift)
        if held is None or is_uninitialized(held):
            current = glicko.seed_from_theta(est.theta, est.u) if est is not None else glicko.Rating()
        else:
            current = as_rating(held, period_of(now))
        calibrating = held is None or held.calibration_count < PARAMETERS["calibration_series"]
        found.append(Seeker(entry.id, entry.player_id, entry.enqueued_at, current.rating, theta, entry.client, calibrating, current.rd, skills))
    return found

async def evict_stale(factory, present: Callable[[int], bool] = lambda player_id: True, now: Optional[datetime] = None,
                      max_absence_seconds: float = STALE_QUEUE_SECONDS) -> int:
    now = now or utcnow()
    removed = 0
    async with factory() as session:
        async with session.begin():
            entries = (await session.scalars(
                select(DuelQueueEntry).join(DuelLease, DuelLease.player_id == DuelQueueEntry.player_id)
                .where(DuelQueueEntry.status == "waiting", DuelLease.kind == "queue")
                .with_for_update()
            )).all()
            for entry in entries:
                if present(entry.player_id):
                    continue
                if (now - entry.heartbeat_at).total_seconds() <= max_absence_seconds:
                    continue
                entry.status = "left"
                entry.left_at = now
                lease = await session.get(DuelLease, entry.player_id)
                if lease is not None and lease.kind == "queue":
                    await session.delete(lease)
                removed += 1
    return removed

async def _met(session, first: int, second: int, since: datetime) -> tuple[int, Optional[datetime]]:
    rows = (await session.execute(
        select(Duel.created_at).join(DuelParticipant, DuelParticipant.duel_id == Duel.id)
        .where(Duel.mode == "rated", Duel.created_at >= since, Duel.state.notin_([states.CANCELLED, states.EXPIRED, states.DECLINED]),
               DuelParticipant.player_id.in_([first, second]))
        .group_by(Duel.id, Duel.created_at).having(func.count(DuelParticipant.id) == 2)
    )).all()
    return len(rows), max((row[0] for row in rows), default=None)

async def _no_pool(session, first: int, second: int, since: datetime) -> bool:
    found = await session.scalar(
        select(Duel.id).join(DuelParticipant, DuelParticipant.duel_id == Duel.id)
        .where(Duel.mode == "rated", Duel.state == states.CANCELLED, Duel.outcome_reason.in_(NO_POOL), Duel.created_at >= since,
               DuelParticipant.player_id.in_([first, second]))
        .group_by(Duel.id).having(func.count(DuelParticipant.id) == 2).limit(1))
    return found is not None

async def dodge_cooldown(session, player_id: int, now: datetime) -> Optional[int]:
    since = now - DODGE_WINDOW
    rows = (await session.execute(
        select(Duel.id, Duel.outcome_reason, Duel.finalized_at, Duel.updated_at, DuelParticipant.accepted_at)
        .join(DuelParticipant, DuelParticipant.duel_id == Duel.id)
        .where(
            Duel.mode == "rated",
            Duel.state == states.CANCELLED,
            Duel.outcome_reason.in_(DODGE_REASONS),
            Duel.updated_at >= since,
            DuelParticipant.player_id == player_id,
        )
    )).all()
    if not rows:
        return None
    declined_ids = [duel_id for duel_id, reason, *_ in rows if reason == "offer_declined"]
    actor_declined: set[str] = set()
    if declined_ids:
        actor_declined = set((await session.scalars(
            select(DuelEvent.duel_id).where(
                DuelEvent.duel_id.in_(declined_ids),
                DuelEvent.type == "state",
                DuelEvent.actor_id == player_id,
            )
        )).all())
    dodge_times: list[datetime] = []
    for duel_id, reason, finalized_at, updated_at, accepted_at in rows:
        at = finalized_at or updated_at
        if at is None or at < since or at > now:
            continue
        if reason == "offer_expired":
            if accepted_at is None:
                dodge_times.append(at)
        elif reason == "offer_declined" and duel_id in actor_declined:
            dodge_times.append(at)
    if not dodge_times:
        return None
    penalty = DODGE_COOLDOWNS[min(len(dodge_times) - 1, len(DODGE_COOLDOWNS) - 1)]
    remaining = int(math.ceil((max(dodge_times) + timedelta(seconds=penalty) - now).total_seconds()))
    return remaining if remaining > 0 else None


async def _catalogue_stars(session) -> tuple[dict[str, list[float]], frozenset[str]]:
    has_catalogue = await session.scalar(
        select(DuelMapAssignment.beatmap_id)
        .where(DuelMapAssignment.slot.in_(SLOTS), DuelMapAssignment.admitted.is_(True))
        .limit(1)
    )
    if has_catalogue is None:
        return {}, frozenset()
    published = await session.scalar(
        select(DuelModelVersion)
        .where(DuelModelVersion.state == "published")
        .order_by(DuelModelVersion.published_at.desc(), DuelModelVersion.created_at.desc())
        .limit(1)
    )
    trusted = kamerton.trusted(published.report if published is not None else None)
    rows = (await session.execute(
        select(DuelMapAssignment, DuelMapRevision)
        .join(
            DuelMapRevision,
            (DuelMapRevision.beatmap_id == DuelMapAssignment.beatmap_id)
            & (DuelMapRevision.hash == DuelMapAssignment.revision_hash),
        )
        .where(DuelMapAssignment.slot.in_(SLOTS), DuelMapAssignment.admitted.is_(True))
    )).all()
    by_slot: dict[str, list[float]] = {slot: [] for slot in SLOTS}
    for assignment, revision in rows:
        if catalog.playable(assignment, revision, trusted) is None:
            continue
        extra = catalog.secondary_of(assignment) if assignment.state == catalog.HUMAN_APPROVED else None
        for slot in (assignment.slot, extra):
            if slot not in SLOT_MODS:
                continue
            mods = "".join(SLOT_MODS[slot])
            stars = await session.scalar(
                select(DuelMapAnalysis.stars)
                .where(
                    DuelMapAnalysis.revision_hash == revision.hash,
                    DuelMapAnalysis.mods == mods,
                    DuelMapAnalysis.stars.is_not(None),
                )
                .order_by(case((DuelMapAnalysis.feature_version == FEATURE_VERSION, 0), else_=1),
                          DuelMapAnalysis.created_at.desc())
                .limit(1)
            )
            if stars is not None and in_catalogue(stars):
                by_slot[slot].append(float(stars))
    return by_slot, trusted


def pool_feasible(slot_stars: dict[str, list[float]], a: dict[str, Skill], b: dict[str, Skill],
                  trusted: frozenset[str] = frozenset()) -> bool:
    if not slot_stars:
        return True
    aims = generator.targets(a, b)
    for slot in SLOTS:
        needed = max(1, generator.LEAST_CANDIDATES - 2) if slot in trusted else generator.LEAST_CANDIDATES
        target = aims[slot]
        count = sum(1 for stars in slot_stars.get(slot, ()) if abs(stars - target) <= generator.WIDE_CORRIDOR + 1e-9)
        if count < needed:
            return False
    return True


def _default_skills() -> dict[str, Skill]:
    return {slot: portfolio.PRIOR for slot in SLOTS if slot != "TB"}


def _best_matching(n: int, edges: dict[tuple[int, int], float], anchor: int) -> tuple[Optional[tuple[int, float]], list[tuple[float, int]]]:
    """Compute global max-cardinality min-cost partner scores anchored on seekers[anchor]."""
    neighbors = [(j, edges[(min(anchor, j), max(anchor, j))])
                 for j in range(anchor + 1, n)
                 if (min(anchor, j), max(anchor, j)) in edges]
    if not neighbors:
        return None, []

    if n <= EXACT_PAIRING_LIMIT:
        memo: dict[int, tuple[int, float]] = {}

        def solve(mask: int) -> tuple[int, float]:
            if mask in memo:
                return memo[mask]
            # Pick the lowest-index free player.
            lsb = mask & -mask
            if lsb == 0:
                return 0, 0.0
            i = lsb.bit_length() - 1
            rest = mask ^ lsb
            best = solve(rest)
            rem = rest
            while rem:
                j_bit = rem & -rem
                j = j_bit.bit_length() - 1
                rem ^= j_bit
                c = edges.get((i, j))
                if c is None:
                    continue
                sub_cnt, sub_cost = solve(rest ^ j_bit)
                cand = (1 + sub_cnt, -(c + (-sub_cost)))
                if cand[0] > best[0] or (cand[0] == best[0] and cand[1] > best[1]):
                    best = cand
            memo[mask] = best
            return best

        full_mask = 0
        for idx in range(anchor + 1, n):
            full_mask |= (1 << idx)
        evaluated: list[tuple[int, float, float, int]] = []
        for j, pair_cost in neighbors:
            sub_cnt, sub_neg_cost = solve(full_mask ^ (1 << j))
            total_cost = round(pair_cost + (-sub_neg_cost), 6)
            evaluated.append((1 + sub_cnt, total_cost, pair_cost, j))
        max_cnt = max(item[0] for item in evaluated)
        min_total = min(item[1] for item in evaluated if item[0] == max_cnt)
        top_partners = [(pair_cost, j) for cnt, total, pair_cost, j in evaluated if cnt == max_cnt and total == min_total]
        return (max_cnt, min_total), top_partners

    # Greedy fallback for unusually large queues.
    top_partners = [(pair_cost, j) for j, pair_cost in neighbors]
    return (1, min(c for c, _ in top_partners)), top_partners


async def pair(session, now: datetime, present: Callable[[int], bool]) -> Optional[tuple[Seeker, Seeker]]:
    seekers = await _seekers(session, now, present)
    n = len(seekers)
    if n < 2:
        return None
    slot_stars, trusted = await _catalogue_stars(session)
    default_skills = _default_skills() if slot_stars else None
    edges: dict[tuple[int, int], float] = {}
    for i in range(n):
        first = seekers[i]
        waited_first = (now - first.enqueued_at).total_seconds()
        for j in range(i + 1, n):
            second = seekers[j]
            if second.player_id == first.player_id or second.client != first.client:
                continue
            waited = max(waited_first, (now - second.enqueued_at).total_seconds())
            if price(first, second, waited, False) is None:
                continue
            count, last = await _met(session, first.player_id, second.player_id, now - MEETINGS_WITHIN)
            if await _no_pool(session, first.player_id, second.player_id, now - NO_POOL_REST):
                continue
            if last is not None and now - last < REPEAT_COOLDOWN:
                continue
            if count >= MEETINGS_MOST and waited < REPEAT_RELAX_SECONDS:
                continue
            over_meetings = max(0, count - MEETINGS_MOST + 1) if count >= MEETINGS_MOST else 0
            cost = price(first, second, waited, last is not None and now - last < REPEAT_WITHIN, over_meetings=over_meetings)
            if cost is None:
                continue
            if slot_stars and not pool_feasible(
                slot_stars,
                first.skills or default_skills,
                second.skills or default_skills,
                trusted,
            ):
                continue
            edges[(i, j)] = cost
    for i in range(n):
        best_meta, partners = _best_matching(n, edges, i)
        if best_meta is not None and partners:
            cutoff = min(cost for cost, _ in partners) + NEAR_BEST
            chosen = secrets.choice([seekers[j] for cost, j in partners if cost <= cutoff])
            return seekers[i], chosen
    return None

async def offer(factory, present: Callable[[int], bool] = lambda player_id: True, now: Optional[datetime] = None) -> Optional[str]:
    now = now or utcnow()
    async with factory() as session:
        async with session.begin():
            found = await pair(session, now, present)
            if found is None:
                return None
            first, second = found
            entries = (await session.scalars(select(DuelQueueEntry).where(
                DuelQueueEntry.id.in_([first.entry_id, second.entry_id]), DuelQueueEntry.status == "waiting").with_for_update())).all()
            leases = (await session.scalars(select(DuelLease).where(
                DuelLease.player_id.in_([first.player_id, second.player_id]), DuelLease.kind == "queue").with_for_update())).all()
            if len(entries) != 2 or len(leases) != 2:
                return None
            players = {row.id: row for row in (await session.scalars(select(Player).where(
                Player.id.in_([first.player_id, second.player_id])))).all()}
            duel = Duel(mode="rated", client=first.client, state=states.MATCH_OFFERED, state_version=1, phase=1, rules_version=RULES_VERSION,
                        seed=secrets.token_hex(32), created_at=now, updated_at=now)
            session.add(duel)
            await session.flush()
            sides = ("A", "B") if secrets.randbelow(2) == 0 else ("B", "A")
            for seeker, side in zip((first, second), sides):
                session.add(DuelParticipant(duel_id=duel.id, player_id=seeker.player_id, osu_user_id=players[seeker.player_id].osu_user_id,
                                            side=side, invited=True))
            for entry in entries:
                entry.status = "offered"
            for lease in leases:
                lease.kind = "duel"
                lease.duel_id = duel.id
            await session.flush()
            step = Step(session, None, now)
            event = await step.emit(duel, "matched", {"players": [first.player_id, second.player_id]})
            step.deadline(duel, "pair_confirm", PARAMETERS["pair_confirm_seconds"])
            step.notify(event, [first.player_id, second.player_id], {"kind": "matched", "duel": duel.id})
            return duel.id

async def back_to_queue(step: Step, duel: Duel, people: list[DuelParticipant]) -> None:
    for person in people:
        entry = await step.session.scalar(select(DuelQueueEntry).where(DuelQueueEntry.player_id == person.player_id,
                                                                      DuelQueueEntry.status == "offered").with_for_update())
        if entry is None:
            continue
        if person.accepted_at is not None:
            entry.status = "waiting"
            entry.heartbeat_at = step.now
            step.session.add(DuelLease(player_id=person.player_id, kind="queue", duel_id=None, since=step.now))
        else:
            entry.status = "left"
            entry.left_at = step.now
    await step.session.flush()
