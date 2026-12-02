from datetime import datetime, timedelta
from types import SimpleNamespace

import pytest
from aiohttp import web
from aiohttp.test_utils import TestClient, TestServer
from sqlalchemy.ext.asyncio import async_sessionmaker, create_async_engine

from bot.handlers.admin.subscriptions import parse_days, parse_tier, resolve_player
from db.database import Base
from db.models.billing import BillingBadge, BillingSubscription
from db.models.player import Player
from services.render_farm import billing, invites, subscriptions


@pytest.fixture
async def factory(monkeypatch):
    engine = create_async_engine("sqlite+aiosqlite:///:memory:")
    async with engine.begin() as conn:
        await conn.run_sync(Base.metadata.create_all)
    made = async_sessionmaker(engine, expire_on_commit=False)
    monkeypatch.setattr(subscriptions, "AsyncSessionFactory", made)
    monkeypatch.setattr(billing, "AsyncSessionFactory", made)
    monkeypatch.setattr("bot.handlers.admin.subscriptions.get_db_session", made)
    try:
        yield made
    finally:
        await engine.dispose()


def test_stage_thresholds_and_overlap_merging():
    base = datetime(2025, 1, 1)

    def row(start_day: int, end_day: int, state: str = "active", cancelled_day: int | None = None):
        return SimpleNamespace(
            created_at=base + timedelta(days=start_day),
            paid_until=base + timedelta(days=end_day),
            bonus_seconds=0,
            state=state,
            cancelled_at=(base + timedelta(days=cancelled_day)) if cancelled_day is not None else None,
        )

    # Overlapping rows [0..60] and [30..90] must count as 90 days, not 120.
    assert subscriptions.tenure([row(0, 60), row(30, 90)], base + timedelta(days=100)) == timedelta(days=90)
    # Disjoint rows [0..40] and [100..150] sum to 90 days.
    assert subscriptions.tenure([row(0, 40), row(100, 150)], base + timedelta(days=200)) == timedelta(days=90)

    # Exact stage thresholds: 0..89 -> 1, 90..364 -> 2, 365..729 -> 3, 730+ -> 4.
    assert subscriptions.stage_of(timedelta(days=0), True) == 1
    assert subscriptions.stage_of(timedelta(days=89), True) == 1
    assert subscriptions.stage_of(timedelta(days=90), True) == 2
    assert subscriptions.stage_of(timedelta(days=364), True) == 2
    assert subscriptions.stage_of(timedelta(days=365), True) == 3
    assert subscriptions.stage_of(timedelta(days=729), True) == 3
    assert subscriptions.stage_of(timedelta(days=730), True) == 4
    assert subscriptions.stage_of(timedelta(days=100), False) == 0


def test_admin_tier_and_days_parsers():
    assert parse_tier("1") == 0
    assert parse_tier("сторонник") == 0
    assert parse_tier("Commissar") == 2
    assert parse_tier("Член Президиума") == 4
    assert parse_tier("5") == 4
    assert parse_tier("unknown") is None

    assert parse_days(None) == (True, 30)
    assert parse_days("45") == (True, 45)
    assert parse_days("3m") == (True, 90)
    assert parse_days("1y") == (True, 365)
    assert parse_days("навсегда") == (True, None)
    assert parse_days("forever") == (True, None)
    assert parse_days("-5")[0] is False
    assert parse_days("abc")[0] is False


async def test_grant_extend_upgrade_revoke_and_resolve(factory):
    async with factory() as s:
        p = Player(osu_user_id=555123, osu_username="GrantTarget", telegram_id=999888)
        s.add(p)
        await s.commit()
        pid = p.id

    assert (await resolve_player("granttarget")).id == pid
    assert (await resolve_player("555123")).id == pid
    assert (await resolve_player("999888")).id == pid

    t0 = datetime(2026, 1, 1, 12, 0, 0)
    # Grant rank 1 (Делегат) for 30 days without Lava catalogue -> still resolves rank=1
    res = await subscriptions.grant(pid, rank=1, days=30, prices=(), at=t0)
    assert res["subscription"]["access"] is True
    assert res["badge"]["tier"]["rank"] == 1
    assert res["badge"]["tier"]["name"] == "Делегат"
    assert res["badge"]["stage"] == 1

    # Extending same tier adds 60 days onto paid_until (total 90 days ahead)
    res2 = await subscriptions.grant(pid, rank=1, days=60, prices=(), at=t0 + timedelta(days=5))
    assert res2["subscription"]["paid_until"].startswith("2026-04-01")

    # Checking summary after 90 days shows stage 2!
    info = await subscriptions.summary(pid, prices=(), at=t0 + timedelta(days=90))
    assert info["served_days"] == 90
    assert info["stage"] == 2
    assert info["next_stage_days"] == 275

    # Upgrading to rank 4 (Член Президиума) forever replaces previous grant
    res3 = await subscriptions.grant(pid, rank=4, days=None, prices=(), at=t0 + timedelta(days=10))
    assert res3["subscription"]["paid_until"] is None
    assert res3["badge"]["tier"]["rank"] == 4
    assert res3["badge"]["tier"]["name"] == "Член Президиума"

    # Revoke removes active manual grant
    revoked = await subscriptions.revoke(pid, at=t0 + timedelta(days=11))
    assert revoked == 1
    info_after = await subscriptions.summary(pid, prices=(), at=t0 + timedelta(days=12))
    assert info_after["active"] is None


async def test_creator_gets_full_privileges_in_billing_routes(factory):
    async with factory() as s:
        creator = Player(osu_user_id=billing.CREATORS[0], osu_username="NaumRedlo")
        s.add(creator)
        await s.commit()
        pid = creator.id

    async def _guard(req):
        return None

    async def _who(req):
        return invites.Owner(1, "creator", pid)

    app = web.Application()
    app.add_routes(billing.routes(_guard, _who))
    async with TestClient(TestServer(app)) as client:
        # 1. Status returns active lifetime subscription + stage 4 badge with all tiers owned
        resp = await client.get("/render/billing/status")
        assert resp.status == 200
        data = await resp.json()
        assert data["subscription"]["state"] == "active"
        assert data["subscription"]["access"] is True
        assert data["subscription"]["plan"]["periodicity"] == "LIFETIME"
        assert data["badge"]["stage"] == 4
        assert data["badge"]["tier"]["rank"] == billing.CREATOR_MARK["rank"]
        assert len(data["badge"]["owned"]) >= 6

        # 2. Badges endpoint exposes creator in BOTH badges and title_tints
        resp2 = await client.get(f"/render/billing/badges?players={pid}")
        assert resp2.status == 200
        bdata = await resp2.json()
        assert bdata["badges"][str(pid)]["rank"] == billing.CREATOR_MARK["rank"]
        assert bdata["badges"][str(pid)]["stage"] == 4
        assert bdata["title_tints"] == {str(pid): billing.CREATOR_MARK}

        # 3. Wear endpoint works for creator without a paid row
        resp3 = await client.post("/render/billing/badge", json={"show_badge": True, "show_title": True, "title": "grant-tier4"})
        assert resp3.status == 200
        wdata = await resp3.json()
        assert wdata["badge"]["title"]["rank"] == 4
        assert wdata["badge"]["stage"] == 4
