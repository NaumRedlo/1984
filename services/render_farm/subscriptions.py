import asyncio
import uuid
from datetime import datetime, timedelta, timezone
from decimal import Decimal, InvalidOperation

import aiohttp
from sqlalchemy import select
from sqlalchemy.exc import IntegrityError

from db.database import AsyncSessionFactory
from db.models.billing import BillingBadge, BillingEvent, BillingSubscription
from db.models.player import Player
from services.lava_top import ADJUSTMENTS, LavaClient, LavaConfig, LavaError, identifier

from utils.logger import get_logger

log = get_logger("services.render_farm.subscriptions")

UNSURE_FOR = timedelta(minutes=2)
PENDING_FOR = timedelta(minutes=30)
POLL_EVERY = timedelta(seconds=4)
WATCH_EVERY = timedelta(minutes=1)
RECHECK_EVERY = timedelta(minutes=30)
WAITING = ("creating", "unknown", "pending")
PAID = ("active", "cancelled")
LAPSED = ("failed", "expired")
DAYS = {"MONTHLY": 30, "PERIOD_90_DAYS": 90, "PERIOD_180_DAYS": 180, "PERIOD_YEAR": 365}
MOST_CARRIED = timedelta(days=1095)
MOST_RATE = 50.0
STAGES = (timedelta(days=90), timedelta(days=365), timedelta(days=730))
CANONICAL_TIERS = (
    ("supporter", "Сторонник", 0),
    ("delegate", "Делегат", 1),
    ("commissar", "Комиссар", 2),
    ("counselor", "Советник", 3),
    ("presidium", "Член Президиума", 4),
)
TIER_RANK_BY_NAME = {
    "сторонник": 0, "supporter": 0,
    "делегат": 1, "delegate": 1,
    "комиссар": 2, "commissar": 2,
    "советник": 3, "counselor": 3, "councilor": 3, "advisor": 3,
    "член президиума": 4, "presidium member": 4, "presidium": 4, "президиум": 4,
    "создатель": 2, "creator": 2,
}


class Refused(Exception):
    def __init__(self, reason: str, shown: dict | None = None):
        self.reason = reason
        self.shown = shown
        super().__init__(reason)


class Provider:
    def __init__(self, config: LavaConfig):
        self.config = config

    async def _call(self, call):
        async with aiohttp.ClientSession() as session:
            return await call(LavaClient(session, self.config))

    async def create(self, offer, email, ref):
        return await self._call(lambda client: client.create_subscription(offer, email, ref=ref))

    async def invoice(self, invoice_id):
        return await self._call(lambda client: client.invoice(invoice_id))

    async def cancel(self, invoice_id, email):
        return await self._call(lambda client: client.cancel_subscription(invoice_id, email))


def now() -> datetime:
    return datetime.now(timezone.utc).replace(tzinfo=None)


def moment(value) -> datetime | None:
    if not isinstance(value, str):
        return None
    try:
        parsed = datetime.fromisoformat(value.replace("Z", "+00:00"))
    except ValueError:
        return None
    if parsed.tzinfo is not None:
        parsed = parsed.astimezone(timezone.utc).replace(tzinfo=None)
    return parsed


def naive(value: datetime | None) -> datetime | None:
    if value is None or value.tzinfo is None:
        return value
    return value.astimezone(timezone.utc).replace(tzinfo=None)


def stamp(value: datetime | None) -> str | None:
    return None if value is None else naive(value).isoformat() + "Z"


def until(row) -> datetime | None:
    if row.paid_until is None:
        return None
    return row.paid_until + timedelta(seconds=row.bonus_seconds or 0)


def has_access(row, at: datetime) -> bool:
    end = until(row)
    if row.state == "active":
        return end is None or end > at
    if row.state == "cancelled" or (row.state in LAPSED and row.bonus_seconds):
        return end is not None and end > at
    return False


def view(row, at: datetime, change: dict | None = None) -> dict:
    access = has_access(row, at)
    renewing = row.state == "active" and (row.paid_until is None or row.paid_until > at)
    if access and not renewing:
        state = "cancelled"
    elif row.state in PAID and not access:
        state = "expired"
    else:
        state = row.state
    return {
        "state": state,
        "access": access,
        "plan": {"id": row.plan_key, "title": row.title, "name": row.name, "amount": row.amount, "currency": row.currency, "periodicity": row.periodicity},
        "paid_until": stamp(row.paid_until if renewing else until(row)),
        "carried_seconds": row.bonus_seconds or 0,
        "cancelled_at": stamp(row.cancelled_at),
        "created_at": stamp(row.created_at),
        "payment_url": row.payment_url if state == "pending" else None,
        "change": change,
    }


def counted(row, at: datetime) -> bool:
    return row.paid_until is not None or has_access(row, at)


def span_of(row, at: datetime) -> tuple[datetime, datetime] | None:
    if not counted(row, at):
        return None
    end = row.cancelled_at if row.state == "replaced" and row.cancelled_at is not None else (until(row) or at)
    start = naive(row.created_at)
    stop = min(naive(end), at)
    return (start, stop) if stop > start else None


def lived(row, at: datetime) -> timedelta:
    span = span_of(row, at)
    return (span[1] - span[0]) if span is not None else timedelta()


def tenure(rows, at: datetime) -> timedelta:
    spans = sorted((span for row in rows if (span := span_of(row, at)) is not None), key=lambda pair: pair[0])
    if not spans:
        return timedelta()
    total = timedelta()
    cur_start, cur_end = spans[0]
    for start, end in spans[1:]:
        if start <= cur_end:
            if end > cur_end:
                cur_end = end
        else:
            total += cur_end - cur_start
            cur_start, cur_end = start, end
    return total + (cur_end - cur_start)


def stage_of(served: timedelta, paid: bool) -> int:
    if not paid:
        return 0
    return 1 + sum(1 for edge in STAGES if served >= edge)


def next_stage_days(served: timedelta) -> int | None:
    for edge in STAGES:
        if served < edge:
            return max(1, (edge - served).days + (1 if (edge - served).seconds else 0))
    return None


def offer_of(row) -> str:
    return row.plan_key.split(":")[0]


def rank_for_tier(offer: str, name: str, order: list[str]) -> int | None:
    if offer in order:
        return order.index(offer)
    if offer.startswith("grant-tier"):
        try:
            idx = int(offer[len("grant-tier"):])
            if 0 <= idx < len(CANONICAL_TIERS):
                return idx
        except ValueError:
            pass
    clean = (name or "").strip().lower()
    return TIER_RANK_BY_NAME.get(clean)


def tier_order(prices) -> list[str]:
    least: dict[str, Decimal] = {}
    for currency in ("RUB", "USD", "EUR"):
        for price in prices:
            cost = per_day(price.amount, price.periodicity) if price.currency == currency and price.periodicity == "MONTHLY" else None
            if cost is not None and price.offer_id not in least:
                least[price.offer_id] = cost
        if least:
            break
    return sorted(least, key=lambda offer: (least[offer], offer))


def badge_of(rows, choice, prices, at: datetime) -> dict | None:
    paid = [row for row in rows if counted(row, at)]
    if not paid:
        return None
    order = tier_order(prices)
    owned = {}
    for row in sorted(paid, key=lambda row: row.created_at):
        owned[offer_of(row)] = row.name or row.title
    latest = max(paid, key=lambda row: row.created_at)
    current = next((row for row in rows if has_access(row, at)), latest)
    worn = choice.title_offer if choice is not None and choice.title_offer in owned else offer_of(current)
    served = tenure(rows, at)

    def tier(offer: str) -> dict:
        name = owned.get(offer, "")
        return {"offer": offer, "name": name, "rank": rank_for_tier(offer, name, order)}

    def sort_key(offer: str):
        r = rank_for_tier(offer, owned.get(offer, ""), order)
        return (len(order) + 10 if r is None else r, offer)

    return {
        "tier": tier(offer_of(current)),
        "title": tier(worn),
        "owned": [tier(offer) for offer in sorted(owned, key=sort_key)],
        "stage": stage_of(served, True),
        "served_days": served.days,
        "show_badge": True if choice is None else bool(choice.show_badge),
        "show_title": True if choice is None else bool(choice.show_title),
        "tint_cards": tints(choice),
        "tint_titles": tints(choice, "tint_titles"),
        "active": any(has_access(row, at) for row in rows),
    }


def _all_tier_entries(prices) -> list[dict]:
    order = tier_order(prices)
    names_by_offer: dict[str, str] = {}
    for price in prices:
        if price.offer_id not in names_by_offer:
            names_by_offer[price.offer_id] = price.name or price.title
    entries = [{"offer": "creator", "name": "Создатель", "rank": 2}]
    if order:
        for idx, offer in enumerate(order):
            entries.append({"offer": offer, "name": names_by_offer.get(offer, ""), "rank": idx})
    else:
        for slug, ru_name, idx in CANONICAL_TIERS:
            entries.append({"offer": f"grant-tier{idx}", "name": ru_name, "rank": idx})
    return entries


def creator_subscription() -> dict:
    return {
        "state": "active",
        "access": True,
        "plan": {
            "id": "creator",
            "title": "Создатель",
            "name": "Создатель",
            "amount": "0",
            "currency": "RUB",
            "periodicity": "LIFETIME",
        },
        "paid_until": None,
        "carried_seconds": 0,
        "cancelled_at": None,
        "created_at": None,
        "payment_url": None,
        "change": None,
    }


async def creator_badge(player_id: int | None, prices, mark: dict) -> dict:
    from sqlalchemy.exc import OperationalError

    choice = None
    if player_id:
        try:
            async with AsyncSessionFactory() as session:
                choice = await session.get(BillingBadge, int(player_id))
        except OperationalError:
            choice = None
    entries = _all_tier_entries(prices)
    by_offer = {entry["offer"]: entry for entry in entries}
    base = {"offer": "creator", "name": "Создатель", "rank": int(mark["rank"])}
    worn_offer = choice.title_offer if choice is not None and choice.title_offer in by_offer else "creator"
    return {
        "tier": base,
        "title": by_offer.get(worn_offer, base),
        "owned": entries,
        "stage": int(mark["stage"]),
        "served_days": STAGES[-1].days,
        "show_badge": True if choice is None else bool(choice.show_badge),
        "show_title": True if choice is None else bool(choice.show_title),
        "tint_cards": tints(choice),
        "tint_titles": tints(choice, "tint_titles"),
        "active": True,
    }


async def badge(player_id: int, prices) -> dict | None:
    async with AsyncSessionFactory() as session:
        rows = await rows_of(session, player_id)
        choice = await session.get(BillingBadge, player_id)
        return badge_of(rows, choice, prices, now())


async def badges(player_ids, prices) -> dict[int, dict]:
    wanted = sorted({int(value) for value in player_ids})[:200]
    if not wanted:
        return {}
    async with AsyncSessionFactory() as session:
        found = await session.execute(select(BillingSubscription).where(BillingSubscription.player_id.in_(wanted)).order_by(BillingSubscription.created_at.desc(), BillingSubscription.id))
        by_player: dict[int, list] = {}
        for row in found.scalars().all():
            by_player.setdefault(row.player_id, []).append(row)
        choices = {row.player_id: row for row in (await session.execute(select(BillingBadge).where(BillingBadge.player_id.in_(wanted)))).scalars().all()}
        at = now()
        shown = {}
        for player_id, rows in by_player.items():
            made = badge_of(rows, choices.get(player_id), prices, at)
            if made is None:
                continue
            active = bool(made["active"])
            rank = made["tier"]["rank"] if (active and made["show_badge"]) else None
            name_rank = made["tier"]["rank"] if made["show_badge"] else None
            title = made["title"] if (active and made["show_title"]) else None
            if rank is not None or name_rank is not None or title is not None:
                shown[player_id] = {"rank": rank, "name_rank": name_rank, "stage": made["stage"], "title": title, "active": active}
        return shown


def tints(choice, what: str = "tint_cards") -> bool:
    value = None if choice is None else getattr(choice, what)
    return value is None or bool(value)


async def tint(player_id: int, what: str, on: bool) -> None:
    if what not in ("tint_cards", "tint_titles"):
        raise ValueError(what)
    async with AsyncSessionFactory() as session:
        choice = await session.get(BillingBadge, player_id)
        if choice is None:
            choice = BillingBadge(player_id=player_id, show_badge=True, show_title=True)
            session.add(choice)
        setattr(choice, what, bool(on))
        await session.commit()


async def hide_title(session, player_id: int, *, creator: bool = False) -> None:
    await session.execute(select(Player.id).where(Player.id == player_id).with_for_update())
    choice = await session.get(BillingBadge, player_id)
    if choice is not None:
        choice.show_title = False
        return
    if creator or any(counted(row, now()) for row in await rows_of(session, player_id)):
        session.add(BillingBadge(player_id=player_id, show_badge=True, show_title=False))


async def wear(player_id: int, show_badge, show_title, title_offer, prices, creator: bool = False, creator_mark: dict | None = None) -> dict:
    async with AsyncSessionFactory() as session:
        rows = await rows_of(session, player_id)
        owned = {offer_of(row) for row in rows if counted(row, now())}
        if creator:
            owned |= {entry["offer"] for entry in _all_tier_entries(prices)}
        if not owned:
            raise Refused("none")
        if title_offer is not None and title_offer not in owned:
            raise Refused("unowned")
        await session.execute(select(Player.id).where(Player.id == player_id).with_for_update())
        choice = await session.get(BillingBadge, player_id)
        if choice is None:
            choice = BillingBadge(player_id=player_id, show_badge=True, show_title=True)
            session.add(choice)
        if isinstance(show_badge, bool):
            choice.show_badge = show_badge
        if isinstance(show_title, bool):
            choice.show_title = show_title
        if title_offer is not None:
            choice.title_offer = title_offer
        await session.commit()
        if creator:
            return await creator_badge(player_id, prices, creator_mark or {"rank": 2, "stage": 4})
        return badge_of(rows, choice, prices, now())


def _offer_for_rank(rank: int, prices) -> tuple[str, str]:
    rank = max(0, min(len(CANONICAL_TIERS) - 1, int(rank)))
    _, canonical_name, _ = CANONICAL_TIERS[rank]
    order = tier_order(prices)
    if rank < len(order):
        offer = order[rank]
        found = next((p for p in prices if p.offer_id == offer), None)
        name = (found.name or found.title) if found is not None else canonical_name
        return offer, name or canonical_name
    return f"grant-tier{rank}", canonical_name


def _periodicity_for_days(days: int | None) -> str:
    if days is None:
        return "LIFETIME"
    if days == 30:
        return "MONTHLY"
    if days == 90:
        return "PERIOD_90_DAYS"
    if days == 180:
        return "PERIOD_180_DAYS"
    if days == 365:
        return "PERIOD_YEAR"
    return f"DAYS_{days}"


async def grant(player_id: int, rank: int, days: int | None = 30, prices=(), at: datetime | None = None) -> dict:
    """Grant or extend a manual subscription for a player."""
    if days is not None and days <= 0:
        days = None
    offer, tier_title = _offer_for_rank(rank, prices)
    periodicity = _periodicity_for_days(days)
    plan_key = f"{offer}:RUB:{periodicity}"
    async with lock_of(player_id):
        async with AsyncSessionFactory() as session:
            moment_now = naive(at) if at is not None else now()
            rows = await rows_of(session, player_id)
            active_grants = [r for r in rows if r.invoice_id is None and has_access(r, moment_now)]
            same_tier = next(
                (r for r in active_grants if rank_for_tier(offer_of(r), r.name or r.title, tier_order(prices)) == rank),
                None,
            )
            if same_tier is not None:
                if days is None:
                    same_tier.paid_until = None
                    same_tier.periodicity = "LIFETIME"
                elif same_tier.paid_until is not None:
                    same_tier.paid_until = max(same_tier.paid_until, moment_now) + timedelta(days=days)
                same_tier.state = "active"
                same_tier.cancelled_at = None
                same_tier.updated_at = moment_now
                row = same_tier
            else:
                for old in active_grants:
                    old.state = "replaced"
                    old.cancelled_at = old.cancelled_at or moment_now
                    old.updated_at = moment_now
                row = BillingSubscription(
                    id=uuid.uuid4().hex,
                    player_id=player_id,
                    invoice_id=None,
                    plan_key=plan_key,
                    title=tier_title,
                    name=tier_title,
                    amount="0",
                    currency="RUB",
                    periodicity=periodicity,
                    email="grant@local",
                    payment_url=None,
                    state="active",
                    paid_until=None if days is None else moment_now + timedelta(days=days),
                    cancelled_at=None,
                    checked_at=moment_now,
                    replaces_id=active_grants[0].id if active_grants else None,
                    credit_rate=None,
                    bonus_seconds=0,
                    settled_at=moment_now,
                    created_at=moment_now,
                    updated_at=moment_now,
                )
                session.add(row)
            await session.commit()
            rows = await rows_of(session, player_id)
            choice = await session.get(BillingBadge, player_id)
            return {"subscription": view(row, moment_now), "badge": badge_of(rows, choice, prices, moment_now)}


async def revoke(player_id: int, at: datetime | None = None) -> int:
    """Revoke active manually granted subscriptions for a player. Returns count revoked."""
    async with lock_of(player_id):
        async with AsyncSessionFactory() as session:
            moment_now = naive(at) if at is not None else now()
            rows = await rows_of(session, player_id)
            revoked = 0
            for row in rows:
                if row.invoice_id is None and has_access(row, moment_now):
                    row.state = "cancelled"
                    row.paid_until = moment_now
                    row.cancelled_at = moment_now
                    row.bonus_seconds = 0
                    row.updated_at = moment_now
                    revoked += 1
            if revoked:
                await session.commit()
            return revoked


async def summary(player_id: int, prices=(), at: datetime | None = None) -> dict:
    moment_now = naive(at) if at is not None else now()
    async with AsyncSessionFactory() as session:
        rows = await rows_of(session, player_id)
        choice = await session.get(BillingBadge, player_id)
    served = tenure(rows, moment_now)
    made = badge_of(rows, choice, prices, moment_now)
    active = next((row for row in rows if has_access(row, moment_now)), None)
    return {
        "active": view(active, moment_now) if active is not None else None,
        "badge": made,
        "served_days": served.days,
        "stage": made["stage"] if made is not None else 0,
        "next_stage_days": next_stage_days(served) if made is not None else STAGES[0].days,
        "manual": bool(active is not None and active.invoice_id is None),
    }


def per_day(amount, periodicity) -> Decimal | None:
    days = DAYS.get(periodicity)
    try:
        value = Decimal(str(amount))
    except InvalidOperation:
        return None
    if days is None or not value.is_finite() or value <= 0:
        return None
    return value / days


def listed(prices, offer_id: str, currency: str, periodicity: str) -> Decimal | None:
    found = next((price for price in prices if price.offer_id == offer_id and price.currency == currency and price.periodicity == periodicity), None)
    return None if found is None else per_day(found.amount, found.periodicity)


def weigh(row, price, prices) -> tuple[str, float | None]:
    held_offer = row.plan_key.split(":")[0]
    wanted = per_day(price.amount, price.periodicity)
    paid = per_day(row.amount, row.periodicity)
    if wanted is None or paid is None:
        return "unknown", None
    if row.currency != price.currency:
        there, here = listed(prices, held_offer, price.currency, row.periodicity), listed(prices, held_offer, row.currency, row.periodicity)
        if there is None or here is None:
            return "unknown", None
        paid = paid * there / here
    rate = min(float(paid / wanted), MOST_RATE)
    if held_offer == price.offer_id:
        return "same", rate
    pairs = [(price.currency, price.periodicity), (row.currency, row.periodicity)]
    pairs += [(other.currency, other.periodicity) for other in prices if other.offer_id == price.offer_id]
    for currency, periodicity in pairs:
        old, new = listed(prices, held_offer, currency, periodicity), listed(prices, price.offer_id, currency, periodicity)
        if old is not None and new is not None:
            return ("lower" if new < old else "higher"), rate
    return "unknown", None


def apply_invoice(row, invoice: dict, at: datetime) -> None:
    status, kind = invoice.get("status"), invoice.get("subscriptionStatus")
    details = invoice.get("subscriptionDetails") if isinstance(invoice.get("subscriptionDetails"), dict) else {}
    expires, cancelled, ended = moment(details.get("expiredAt")), moment(details.get("cancelledAt")), moment(details.get("terminatedAt"))
    row.checked_at = at
    if row.state == "replaced":
        return
    if status in ("NEW", "IN_PROGRESS"):
        if row.state in WAITING:
            row.state = "expired" if at - row.created_at > PENDING_FOR else "pending"
        return
    if status == "FAILED" and kind not in ("ACTIVE", "CANCELLED"):
        if row.state not in PAID:
            row.state = "failed"
        return
    if status != "COMPLETED":
        return
    if kind == "CANCELLED":
        row.state = "cancelled"
        row.cancelled_at = cancelled or row.cancelled_at or at
    elif kind == "FAILED":
        row.state = "failed"
    elif row.state != "cancelled":
        row.state = "active"
    if expires is not None:
        row.paid_until = expires
    if ended is not None and ended <= at:
        row.state = "expired"


def told_expiry(invoice: dict) -> bool:
    details = invoice.get("subscriptionDetails") if isinstance(invoice.get("subscriptionDetails"), dict) else {}
    return moment(details.get("expiredAt")) is not None


def reckoned(row, invoice: dict, at: datetime) -> datetime:
    details = invoice.get("subscriptionDetails") if isinstance(invoice.get("subscriptionDetails"), dict) else {}
    start = next((found for found in (moment(details.get("startedAt")), moment(details.get("createdAt")), moment(invoice.get("paidAt")),
                                      moment(invoice.get("createdAt"))) if found is not None), None) or naive(row.created_at)
    period = timedelta(days=DAYS.get(row.periodicity, 30))
    end = start + period
    for _ in range(400):
        if end > at:
            break
        end += period
    return end


async def refresh(row, provider, hint: datetime | None = None) -> None:
    if row.invoice_id is None:
        return
    invoice = await provider.invoice(row.invoice_id)
    at = now()
    apply_invoice(row, invoice, at)
    if row.state not in PAID or told_expiry(invoice):
        return
    if hint is not None and (row.paid_until is None or hint > row.paid_until):
        row.paid_until = hint
        return
    if row.paid_until is None or (row.state == "active" and row.paid_until <= at):
        first = row.paid_until is None
        row.paid_until = reckoned(row, invoice, at)
        log.warning("lava.top invoice %s names no end of the paid period; %s is reckoned from its start", row.invoice_id, row.paid_until)
        if first:
            from services import incidents

            await incidents.note("billing", "lava", "the invoice names no end of the paid period", detail={
                "subscription": row.id, "player": row.player_id, "state": row.state, "periodicity": row.periodicity,
                "reckoned": stamp(row.paid_until), "fields": sorted(invoice), "details": sorted(invoice.get("subscriptionDetails") or {}),
            })


def due(row, at: datetime) -> bool:
    waited = None if row.checked_at is None else at - row.checked_at
    if row.state == "pending":
        return waited is None or waited > POLL_EVERY
    if row.state in PAID:
        if row.paid_until is None or row.paid_until <= at:
            return waited is None or waited > WATCH_EVERY
        return waited is None or waited > RECHECK_EVERY
    return False


def blocks(row, at: datetime) -> bool:
    if has_access(row, at):
        return True
    if row.state in ("creating", "unknown"):
        return at - row.created_at < UNSURE_FOR
    return row.state == "pending" and at - row.created_at < PENDING_FOR


def rank(row, at: datetime) -> int:
    if has_access(row, at):
        return 0
    return 1 if blocks(row, at) else 2


async def rows_of(session, player_id: int) -> list:
    found = await session.execute(select(BillingSubscription).where(BillingSubscription.player_id == player_id).order_by(BillingSubscription.created_at.desc(), BillingSubscription.id))
    return list(found.scalars().all())


_locks: dict[int, asyncio.Lock] = {}


def lock_of(player_id: int) -> asyncio.Lock:
    return _locks.setdefault(player_id, asyncio.Lock())


async def settle(rows, provider, at: datetime) -> None:
    known = {row.id: row for row in rows}
    for row in rows:
        if row.replaces_id is None or row.state not in PAID:
            continue
        old = known.get(row.replaces_id)
        if row.settled_at is None:
            end = until(old) if old is not None and has_access(old, at) else None
            left = max((end - at).total_seconds(), 0.0) if end is not None else 0.0
            row.bonus_seconds = int(min(left * (row.credit_rate or 0.0), MOST_CARRIED.total_seconds()))
            row.settled_at = at
        if old is None or old.state == "replaced":
            continue
        if old.state == "active" and old.invoice_id:
            try:
                await provider.cancel(old.invoice_id, old.email)
            except LavaError:
                log.error("lava.top subscription %s gave way to checkout %s but could not be cancelled", old.invoice_id, row.id)
                continue
        old.state, old.cancelled_at = "replaced", old.cancelled_at or at


async def start(player_id: int, price, email: str, provider, change: bool = False, prices=()) -> dict:
    async with lock_of(player_id):
        async with AsyncSessionFactory() as session:
            at = now()
            rows = await rows_of(session, player_id)
            held = next((row for row in rows if has_access(row, at)), None)
            waiting = next((row for row in rows if not has_access(row, at) and blocks(row, at)), None)
            if held is not None and not change:
                raise Refused("exists", view(held, at))
            if waiting is not None:
                raise Refused("busy", view(waiting, at))
            rate = None
            if held is not None:
                if held.plan_key == price.key:
                    raise Refused("same", view(held, at))
                kind, rate = weigh(held, price, prices)
                if kind in ("lower", "unknown"):
                    raise Refused(kind, view(held, at))
            row = BillingSubscription(
                id=uuid.uuid4().hex, player_id=player_id, plan_key=price.key, title=price.title, name=price.name,
                amount=price.amount, currency=price.currency, periodicity=price.periodicity, email=email,
                state="creating", created_at=at, updated_at=at,
                replaces_id=None if held is None else held.id, credit_rate=rate, bonus_seconds=0,
            )
            session.add(row)
            await session.commit()
            try:
                checkout = await provider.create(price.offer(), email, row.id)
            except LavaError as error:
                row.state = "failed" if error.status is not None and 400 <= error.status < 500 else "unknown"
                await session.commit()
                raise
            row.invoice_id, row.payment_url, row.state = checkout.invoice_id, checkout.payment_url, "pending"
            try:
                await session.commit()
            except Exception:
                log.error("lava.top invoice %s was created but could not be saved for checkout %s", checkout.invoice_id, row.id)
                raise
            return view(row, at)


async def status(player_id: int, provider) -> dict | None:
    async with AsyncSessionFactory() as session:
        at = now()
        rows = await rows_of(session, player_id)
        if not rows:
            return None
        first = sorted(rows, key=lambda row: rank(row, at))[0]
        coming = next((row for row in rows if row is not first and row.replaces_id and row.state in WAITING and blocks(row, at)), None)
        for row in (first, coming):
            if row is None:
                continue
            if row.state in ("creating", "unknown") and at - row.created_at >= UNSURE_FOR:
                row.state = "failed"
            elif row.invoice_id and due(row, at):
                try:
                    await refresh(row, provider)
                except LavaError:
                    log.warning("lava.top invoice %s could not be checked", row.invoice_id)
        await settle(rows, provider, at)
        await session.commit()
        first = sorted(rows, key=lambda row: rank(row, at))[0]
        coming = next((row for row in rows if row.replaces_id == first.id and row.state == "pending" and blocks(row, at)), None)
        return view(first, at, None if coming is None else view(coming, at))


async def cancel(player_id: int, provider) -> dict:
    async with AsyncSessionFactory() as session:
        at = now()
        rows = await rows_of(session, player_id)
        row = next((row for row in rows if row.state == "active" and row.invoice_id and has_access(row, at)), None)
        if row is None:
            cancelled = next((item for item in rows if item.state == "cancelled" and has_access(item, at)), None)
            if cancelled is not None:
                return view(cancelled, at)
            raise Refused("none")
        try:
            await provider.cancel(row.invoice_id, row.email)
        except LavaError:
            await refresh(row, provider)
            if row.state != "cancelled":
                raise
            await session.commit()
            return view(row, at)
        row.state, row.cancelled_at = "cancelled", at
        await session.commit()
        try:
            await refresh(row, provider)
        except LavaError:
            log.warning("lava.top invoice %s could not be checked after cancelling", row.invoice_id)
        await session.commit()
        return view(row, at)


def scrubbed(value):
    if isinstance(value, dict):
        return {key: scrubbed(item) for key, item in value.items() if key not in ("email", "buyer")}
    if isinstance(value, list):
        return [scrubbed(item) for item in value]
    return value


async def owner_of(session, event, provider):
    ids = [value for value in (event.parent_invoice_id, event.invoice_id) if value]
    if not ids:
        return None
    found = await session.execute(select(BillingSubscription).where(BillingSubscription.invoice_id.in_(ids)))
    row = found.scalars().first()
    if row is not None:
        return row
    utm = event.payload.get("clientUtm")
    ref = utm.get("utm_content") if isinstance(utm, dict) else None
    if isinstance(ref, str) and event.invoice_id and event.parent_invoice_id is None and event.kind in ("payment.success", "payment.failed"):
        row = await session.get(BillingSubscription, ref[:32])
        if row is not None and row.invoice_id is None:
            row.invoice_id = event.invoice_id
            return row
    try:
        invoice = await provider.invoice(event.invoice_id)
    except LavaError:
        return None
    parent = invoice.get("parentInvoice")
    try:
        root = identifier(parent.get("id")) if isinstance(parent, dict) and parent.get("id") else None
    except ValueError:
        return None
    if root is None:
        return None
    found = await session.execute(select(BillingSubscription).where(BillingSubscription.invoice_id == root))
    return found.scalars().first()


async def receive(event, provider) -> bool:
    fresh = True
    async with AsyncSessionFactory() as session:
        session.add(BillingEvent(
            deduplication_key=event.deduplication_key, kind=event.kind, invoice_id=event.invoice_id,
            parent_invoice_id=event.parent_invoice_id, occurred_at=naive(event.occurred_at),
            received_at=now(), payload=scrubbed(event.payload),
        ))
        try:
            await session.commit()
        except IntegrityError:
            await session.rollback()
            fresh = False
    if event.kind in ADJUSTMENTS:
        log.warning("lava.top %s %s needs a manual look: it names no invoice", event.kind, event.deduplication_key)
        return fresh
    try:
        async with AsyncSessionFactory() as session:
            row = await owner_of(session, event, provider)
            if row is None:
                log.warning("lava.top %s %s belongs to no known checkout", event.kind, event.deduplication_key)
                return fresh
            await refresh(row, provider, naive(event.expires_at))
            await settle(await rows_of(session, row.player_id), provider, now())
            await session.commit()
    except LavaError:
        log.warning("lava.top %s %s was stored but the invoice could not be checked", event.kind, event.deduplication_key)
    return fresh
