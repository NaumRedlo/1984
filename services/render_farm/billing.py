import asyncio
import json
import os
import time
from dataclasses import asdict

import aiohttp
from aiohttp import web

from db.database import AsyncSessionFactory
from services.lava_top import MAX_BODY, LavaClient, LavaConfig, LavaError, catalogue_prices, email_address, identifier, webhook_event
from services.render_farm import subscriptions
from services.render_farm.videos import player_of

from utils.logger import get_logger

log = get_logger("services.render_farm.billing")

NO_STORE = {"Cache-Control": "no-store"}


class Catalogue:
    def __init__(self, config: LavaConfig, product_ids: frozenset[str]):
        self.config = config
        self.product_ids = frozenset(identifier(value) for value in product_ids)
        self._lock = asyncio.Lock()
        self._prices = ()
        self._expires = 0.0
        self._retry_at = 0.0

    async def _fetch(self):
        async with aiohttp.ClientSession() as session:
            return await LavaClient(session, self.config).products()

    async def prices(self):
        if not self.config.enabled or not self.product_ids:
            raise LavaError("Billing catalogue is not configured")
        async with self._lock:
            now = time.monotonic()
            if now < self._expires:
                return self._prices
            if now < self._retry_at:
                raise LavaError("Billing catalogue is temporarily unavailable")
            try:
                products = await asyncio.wait_for(self._fetch(), timeout=30)
                prices = catalogue_prices(products, self.product_ids)
            except (LavaError, asyncio.TimeoutError):
                self._retry_at = time.monotonic() + 10
                raise LavaError("Billing catalogue is temporarily unavailable") from None
            self._prices = tuple(prices)
            self._expires = time.monotonic() + 60
            return self._prices


_shared: Catalogue | None = None

CREATORS = (17_397_924,)
CREATOR_MARK = {"rank": 2, "stage": 4}
TIER_NAMES_EN = {
    "сторонник": "Supporter",
    "делегат": "Delegate",
    "комиссар": "Commissar",
    "советник": "Counselor",
    "член президиума": "Presidium Member",
    "создатель": "Creator",
}
TIER_NAMES_RU = {en.lower(): ru for ru, en in (
    ("Сторонник", "Supporter"),
    ("Делегат", "Delegate"),
    ("Комиссар", "Commissar"),
    ("Советник", "Counselor"),
    ("Член Президиума", "Presidium Member"),
    ("Создатель", "Creator"),
)}


def tier_name(name: str, lang: str = "ru") -> str:
    clean = (name or "").strip()
    if not clean:
        return ""
    low = clean.lower()
    if (lang or "ru").lower().startswith("en"):
        return TIER_NAMES_EN.get(low, clean)
    return TIER_NAMES_RU.get(low, clean)


def shared_catalogue() -> Catalogue:
    global _shared
    if _shared is None:
        selected = frozenset(value.strip() for value in os.getenv("LAVA_TOP_PRODUCT_IDS", "").split(",") if value.strip())
        _shared = Catalogue(LavaConfig.from_env(), selected)
    return _shared


async def worn_mark(player_id, osu_id=None) -> dict | None:
    if osu_id in CREATORS and not player_id:
        from sqlalchemy.exc import OperationalError
        try:
            player_id = await player_of_osu(osu_id)
        except OperationalError:
            player_id = None
    if not player_id and osu_id not in CREATORS:
        return None
    shown = await public_badges_of({player_id: osu_id}, await _prices())
    badge = shown.get(player_id)
    if badge and badge["rank"] is not None:
        return {"rank": badge["rank"], "stage": badge["stage"]}
    return None


async def _prices():
    try:
        return await shared_catalogue().prices()
    except LavaError:
        return ()


async def held_of(player_id, osu_id=None) -> dict | None:
    creator = osu_id in CREATORS
    if not player_id and not creator:
        return None
    made = await subscriptions.badge(int(player_id), await _prices()) if player_id else None
    async with AsyncSessionFactory() as session:
        choice = await session.get(subscriptions.BillingBadge, int(player_id)) if player_id else None
    if made is None and not creator:
        return None
    rank, stage = (CREATOR_MARK["rank"], CREATOR_MARK["stage"]) if creator else (made["tier"]["rank"], made["stage"])
    return {
        "rank": rank,
        "stage": stage,
        "name": "" if made is None else made["tier"]["name"],
        "active": True if made is None else made["active"],
        "tint_cards": subscriptions.tints(choice),
        "tint_titles": subscriptions.tints(choice, "tint_titles"),
    }


async def players_for(telegram_id, player_id=None, osu_id=None, owns_osu: bool = False) -> list[int]:
    from sqlalchemy import or_, select

    from db.models.player import Player

    found: list[int] = []
    async with AsyncSessionFactory() as session:
        if telegram_id:
            found += (await session.execute(select(Player.id).where(Player.telegram_id == int(telegram_id)).order_by(Player.id))).scalars().all()
        if player_id:
            found.append(int(player_id))
        if osu_id:
            wanted = select(Player.id).where(Player.osu_user_id == int(osu_id)).order_by(Player.id)
            if not owns_osu:
                wanted = wanted.where(or_(Player.telegram_id.is_(None), Player.telegram_id == int(telegram_id)) if telegram_id else Player.telegram_id.is_(None))
            found += (await session.execute(wanted)).scalars().all()
    return list(dict.fromkeys(found))


async def held_for(telegram_id, player_id=None, osu_id=None, owns_osu: bool = False) -> tuple[int | None, dict | None]:
    candidates = await players_for(telegram_id, player_id, osu_id, owns_osu)
    first = None
    for candidate in candidates:
        held = await held_of(candidate, osu_id)
        if held is not None and held["active"]:
            return candidate, held
        if held is not None and first is None:
            first = (candidate, held)
    if first is not None:
        return first
    chosen = candidates[0] if candidates else None
    return chosen, await held_of(chosen, osu_id)


async def palette_of(player_id, osu_id=None, what: str = "tint_cards") -> dict | None:
    held = await held_of(player_id, osu_id)
    if held is None or held["rank"] is None or not held[what]:
        return None
    if what != "tint_cards" and not held["active"]:
        return None
    return {"rank": held["rank"], "stage": held["stage"]}


async def title_palettes_of(players: dict) -> dict:
    from sqlalchemy import select

    wanted = {int(player) for player in players if player}
    paying: set[int] = set()
    if wanted:
        async with AsyncSessionFactory() as session:
            found = await session.execute(select(subscriptions.BillingSubscription.player_id).where(subscriptions.BillingSubscription.player_id.in_(wanted)).distinct())
            paying = set(found.scalars().all())
    chosen = [(player, osu_id) for player, osu_id in players.items() if (player and int(player) in paying) or osu_id in CREATORS]
    found = await asyncio.gather(*(palette_of(player, osu_id, "tint_titles") for player, osu_id in chosen))
    return {player: palette for (player, _), palette in zip(chosen, found) if palette}


async def player_of_osu(osu_id) -> int | None:
    if not osu_id:
        return None
    from sqlalchemy import select

    from db.models.player import Player

    async with AsyncSessionFactory() as session:
        return (await session.execute(select(Player.id).where(Player.osu_user_id == int(osu_id)))).scalars().first()


async def card_palette(osu_id=None, name=None) -> dict | None:
    try:
        from sqlalchemy import func, select

        from db.models.player import Player

        player_id = await player_of_osu(osu_id) if osu_id else None
        if player_id is None and name:
            async with AsyncSessionFactory() as session:
                found = (await session.execute(select(Player.id, Player.osu_user_id).where(func.lower(Player.osu_username) == str(name).lower()))).first()
            if found is not None:
                player_id, osu_id = found
        return await palette_of(player_id, int(osu_id) if osu_id else None)
    except Exception:
        return None


def _shown_title(title, stage: int) -> dict | None:
    if not isinstance(title, dict) or not (title.get("name") or "").strip():
        return None
    return {**title, "stage": stage}


async def worn_title(player_id, osu_id=None) -> dict | None:
    pid = int(player_id) if player_id else await player_of_osu(osu_id)
    if not pid and osu_id not in CREATORS:
        return None
    prices = await _prices()
    if osu_id in CREATORS:
        badge = await subscriptions.creator_badge(pid, prices, CREATOR_MARK)
    else:
        badge = await subscriptions.badge(pid, prices)
    return _shown_title(badge["title"], badge["stage"]) if badge and badge.get("active") and badge["show_title"] else None


async def public_badges_of(players: dict, prices) -> dict:
    wanted = sorted({int(pid) for pid, osu_id in players.items() if pid and osu_id not in CREATORS})
    shown = {}
    for start in range(0, len(wanted), 200):
        shown.update(await subscriptions.badges(wanted[start:start + 200], prices))
    for pid, osu_id in players.items():
        if osu_id in CREATORS:
            badge = await subscriptions.creator_badge(pid, prices, CREATOR_MARK)
            shown[pid] = {
                "rank": badge["tier"]["rank"] if badge["show_badge"] else None,
                "name_rank": badge["tier"]["rank"] if badge["show_badge"] else None,
                "stage": badge["stage"],
                "title": badge["title"] if badge["show_title"] else None,
                "active": True,
            }
    return shown


async def badge_for(player) -> tuple[dict | None, bool]:
    if player is None:
        return None, False
    prices = await _prices()
    if player.osu_user_id in CREATORS:
        return await subscriptions.creator_badge(player.id, prices, CREATOR_MARK), True
    return await subscriptions.badge(player.id, prices), False


async def worn_mark_of_osu(osu_id) -> dict | None:
    if not osu_id:
        return None
    from sqlalchemy.exc import OperationalError
    try:
        player_id = await player_of_osu(osu_id)
    except OperationalError:
        player_id = None
    return await worn_mark(player_id, osu_id)


def routes(guard, who, catalogue=None, provider=None):
    if catalogue is None:
        catalogue = shared_catalogue()
    provider = provider or subscriptions.Provider(catalogue.config)

    async def account(request):
        denied = await guard(request)
        if denied is not None:
            return None, None, denied
        owner = await who(request)
        if owner is None:
            return None, None, web.json_response({"error": "sign in required"}, status=401)
        async with AsyncSessionFactory() as session:
            player = await player_of(session, owner)
        if player is None:
            return None, None, web.json_response({"error": "link your osu! account first"}, status=403)
        return player.id, getattr(player, "osu_user_id", None), None

    async def plans(request):
        denied = await guard(request)
        if denied is not None:
            return denied
        if await who(request) is None:
            return web.json_response({"error": "sign in required"}, status=401)
        try:
            prices = await catalogue.prices()
        except LavaError:
            return web.json_response({"error": "billing catalogue unavailable"}, status=503, headers={"Retry-After": "10", **NO_STORE})
        return web.json_response({"plans": [{"id": price.key, **asdict(price)} for price in prices]}, headers=NO_STORE)

    async def current(request):
        player_id, osu_id, denied = await account(request)
        if denied is not None:
            return denied
        prices = await listed()
        shown = await subscriptions.status(player_id, provider)
        badge = await subscriptions.badge(player_id, prices)
        if osu_id in CREATORS:
            if shown is None or not shown.get("access"):
                shown = subscriptions.creator_subscription()
            badge = await subscriptions.creator_badge(player_id, prices, CREATOR_MARK)
        return web.json_response({"subscription": shown, "badge": badge}, headers=NO_STORE)

    async def listed():
        try:
            return await catalogue.prices()
        except LavaError:
            return ()

    async def worn(request):
        player_id, osu_id, denied = await account(request)
        if denied is not None:
            return denied
        try:
            raw = await request.content.read(1025)
            value = json.loads(raw) if 0 < len(raw) <= 1024 else None
            show_badge, show_title, title = value.get("show_badge"), value.get("show_title"), value.get("title")
            if any(flag is not None and not isinstance(flag, bool) for flag in (show_badge, show_title)):
                raise ValueError("invalid switch")
            if title is not None:
                if isinstance(title, str) and (title == "creator" or (title.startswith("grant-tier") and title[10:].isdigit())):
                    title = title
                else:
                    title = identifier(title)
        except (ValueError, TypeError, AttributeError):
            return web.json_response({"error": "invalid badge settings"}, status=400)
        try:
            shown = await subscriptions.wear(
                player_id, show_badge, show_title, title, await listed(),
                creator=(osu_id in CREATORS), creator_mark=CREATOR_MARK,
            )
        except subscriptions.Refused as refused:
            return web.json_response({"error": refused.reason}, status=409, headers=NO_STORE)
        return web.json_response({"badge": shown}, headers=NO_STORE)

    async def seen(request):
        denied = await guard(request)
        if denied is not None:
            return denied
        if await who(request) is None:
            return web.json_response({"error": "sign in required"}, status=401)
        try:
            wanted = [int(value) for value in request.query.get("players", "").split(",") if value.strip()][:200]
        except ValueError:
            return web.json_response({"error": "invalid players"}, status=400)
        prices = await listed()
        osu_by_player: dict[int, int | None] = {}
        if wanted:
            from sqlalchemy import select
            from db.models.player import Player

            async with AsyncSessionFactory() as session:
                rows = (await session.execute(select(Player.id, Player.osu_user_id).where(Player.id.in_(wanted)))).all()
            osu_by_player = {int(pid): int(osu_id) if osu_id else None for pid, osu_id in rows}
        shown = await public_badges_of(osu_by_player, prices)
        tints = await title_palettes_of(osu_by_player) if osu_by_player else {}
        return web.json_response(
            {
                "badges": {str(player): badge for player, badge in shown.items()},
                "title_tints": {str(player): palette for player, palette in tints.items()},
            },
            headers=NO_STORE,
        )

    async def checkout(request):
        player_id, _, denied = await account(request)
        if denied is not None:
            return denied
        try:
            raw = await request.content.read(4097)
            value = json.loads(raw) if 0 < len(raw) <= 4096 else None
            plan, email, change = value["plan"], email_address(value["email"]), value.get("change") is True
            if not isinstance(plan, str) or not 0 < len(plan) <= 120:
                raise ValueError("invalid plan")
        except (ValueError, TypeError, KeyError):
            return web.json_response({"error": "plan and a valid email are required"}, status=400)
        try:
            prices = await catalogue.prices()
        except LavaError as error:
            log.warning("lava.top checkout for plan %s stopped at the catalogue: %s", plan, error)
            return web.json_response({"error": "billing catalogue unavailable"}, status=503, headers={"Retry-After": "10", **NO_STORE})
        price = next((price for price in prices if price.key == plan), None)
        if price is None:
            return web.json_response({"error": "unknown plan"}, status=404)
        try:
            shown = await subscriptions.start(player_id, price, email, provider, change, prices)
        except subscriptions.Refused as refused:
            return web.json_response({"error": refused.reason, "subscription": refused.shown}, status=409, headers=NO_STORE)
        except LavaError as error:
            log.warning("lava.top checkout for plan %s failed: %s, status %s, said: %s", plan, error, error.status, error.detail or "nothing")
            return web.json_response({"error": "payment provider unavailable"}, status=502, headers=NO_STORE)
        except Exception:
            log.exception("lava.top checkout for plan %s broke on our side", plan)
            return web.json_response({"error": "checkout failed"}, status=500, headers=NO_STORE)
        return web.json_response({"subscription": shown}, status=201, headers=NO_STORE)

    async def cancelled(request):
        player_id, _, denied = await account(request)
        if denied is not None:
            return denied
        try:
            shown = await subscriptions.cancel(player_id, provider)
        except subscriptions.Refused as refused:
            return web.json_response({"error": refused.reason}, status=409, headers=NO_STORE)
        except LavaError:
            return web.json_response({"error": "payment provider unavailable"}, status=502, headers=NO_STORE)
        return web.json_response({"subscription": shown}, headers=NO_STORE)

    async def webhook(request):
        raw = bytearray()
        async for chunk in request.content.iter_chunked(8192):
            raw.extend(chunk)
            if len(raw) > MAX_BODY:
                return web.Response(status=413)
        try:
            event = webhook_event(bytes(raw), request.headers.get("X-Api-Key"), catalogue.config)
        except PermissionError:
            return web.Response(status=401)
        except (ValueError, UnicodeError):
            return web.Response(status=400)
        if event is not None:
            await subscriptions.receive(event, provider)
        return web.Response(status=204)

    return [
        web.get("/render/billing/plans", plans),
        web.get("/render/billing/status", current),
        web.post("/render/billing/checkout", checkout),
        web.post("/render/billing/cancel", cancelled),
        web.post("/render/billing/webhook", webhook),
        web.post("/render/billing/badge", worn),
        web.get("/render/billing/badges", seen),
    ]
