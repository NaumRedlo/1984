import json
import uuid
from datetime import datetime, timedelta, timezone

import pytest
import pytest_asyncio
from aiohttp import web
from aiohttp.test_utils import TestClient, TestServer
from sqlalchemy import select
from sqlalchemy.ext.asyncio import async_sessionmaker, create_async_engine

import db.models
from db.database import Base
from db.models.billing import BillingEvent, BillingSubscription
from db.models.player import Player
from services.lava_top import Checkout, LavaConfig, LavaError
from services.render_farm import billing, subscriptions
from services.render_farm.invites import Owner


PRODUCT = "c5a0cacc-3453-44b0-9532-aa492f1ba191"
OFFER = "836b9fc5-7ae9-4a27-9642-592bc44072b7"
FIRST = "7ea82675-4ded-4133-95a7-a6efbaf165cc"
RENEWAL = "d41db415-ad71-4f2a-8d8c-27eefee91e66"
SECOND = "04f152b7-63ec-46ff-958e-8a6f5869acd6"
HIGH = "9d0b1c8e-5f0a-4c50-8a57-0d5f3b0c7a11"
PLAN = f"{OFFER}:RUB:MONTHLY"
PRO = f"{HIGH}:RUB:MONTHLY"
CONFIG = LavaConfig(True, "outgoing-test", "incoming-test")
HOOK = {"X-Api-Key": "incoming-test"}


def later(**delta):
    return (datetime.now(timezone.utc) + timedelta(**delta)).strftime("%Y-%m-%dT%H:%M:%SZ")


def catalogue_rows():
    plus = [{"amount": 199, "currency": "RUB", "periodicity": "MONTHLY"}, {"amount": 2, "currency": "USD", "periodicity": "MONTHLY"}, {"amount": 540, "currency": "RUB", "periodicity": "PERIOD_90_DAYS"}]
    pro = [{"amount": 398, "currency": "RUB", "periodicity": "MONTHLY"}, {"amount": 4, "currency": "USD", "periodicity": "MONTHLY"}]
    return [{"id": PRODUCT, "type": "SUBSCRIPTION", "title": "Dossier", "offers": [{"id": OFFER, "name": "Plus", "prices": plus}, {"id": HIGH, "name": "Pro", "prices": pro}]}]


def invoice(status="COMPLETED", sub="ACTIVE", expires=None, **extra):
    return {"id": FIRST, "status": status, "subscriptionStatus": sub, "subscriptionDetails": {"expiredAt": expires or later(days=30)}, **extra}


class Fake:
    def __init__(self):
        self.created = []
        self.cancelled = []
        self.checked = []
        self.invoices = {FIRST: invoice("NEW", None, None)}
        self.failure = None
        self.broken = False

    async def create(self, offer, email, ref):
        self.created.append((offer, email, ref))
        if self.failure is not None:
            raise self.failure
        number = len(self.created)
        invoice_id = FIRST if number == 1 else str(uuid.uuid4())
        return Checkout(invoice_id, f"https://pay.example/checkout/{number}")

    async def invoice(self, invoice_id):
        self.checked.append(invoice_id)
        if self.broken:
            raise LavaError("lava.top connection failed")
        if invoice_id not in self.invoices:
            raise LavaError("lava.top request failed", 404)
        return self.invoices[invoice_id]

    async def cancel(self, invoice_id, email):
        self.cancelled.append((invoice_id, email))


@pytest_asyncio.fixture
async def setup(monkeypatch):
    engine = create_async_engine("sqlite+aiosqlite:///:memory:")
    async with engine.begin() as conn:
        await conn.run_sync(Base.metadata.create_all)
    factory = async_sessionmaker(engine, expire_on_commit=False)
    monkeypatch.setattr(subscriptions, "AsyncSessionFactory", factory)
    monkeypatch.setattr(billing, "AsyncSessionFactory", factory)
    async with factory() as session:
        session.add_all([Player(id=1, telegram_id=1234, osu_user_id=100, osu_username="One"), Player(id=2, osu_user_id=200, osu_username="Two")])
        await session.commit()
    catalogue = billing.Catalogue(CONFIG, frozenset({PRODUCT}))

    async def fetch():
        return catalogue_rows()

    monkeypatch.setattr(catalogue, "_fetch", fetch)
    monkeypatch.setattr(billing, "_prices", catalogue.prices)
    provider = Fake()

    async def guard(request):
        return None

    async def who(request):
        if request.headers.get("X-Test-Telegram"):
            return Owner(int(request.headers["X-Test-Telegram"]), "Player", None)
        said = request.headers.get("X-Test-Owner")
        return Owner(0, "Player", int(said)) if said else None

    app = web.Application()
    app.add_routes(billing.routes(guard, who, catalogue, provider))
    async with TestClient(TestServer(app)) as client:
        yield client, provider, factory
    await engine.dispose()


ONE = {"X-Test-Owner": "1"}


async def pay(client, headers=ONE, **body):
    return await client.post("/render/billing/checkout", json={"plan": PLAN, "email": "buyer@example.org", **body}, headers=headers)


def event(kind, contract=FIRST, **extra):
    return {"eventType": kind, "contractId": contract, "timestamp": later(minutes=-1), "product": {"id": PRODUCT, "title": "Dossier"}, "buyer": {"email": "buyer@example.org"}, "status": "subscription-active", **extra}


async def hook(client, body, headers=HOOK):
    return await client.post("/render/billing/webhook", data=json.dumps(body), headers=headers)


async def rows(factory, table=BillingSubscription):
    async with factory() as session:
        return list((await session.execute(select(table))).scalars().all())


async def test_checkout_resolves_the_plan_on_the_server_and_keeps_ownership(setup):
    client, provider, factory = setup
    response = await pay(client)
    assert response.status == 201
    shown = (await response.json())["subscription"]
    assert shown["state"] == "pending" and shown["access"] is False
    assert shown["payment_url"] == "https://pay.example/checkout/1"
    assert shown["plan"] == {"id": PLAN, "title": "Dossier", "name": "Plus", "amount": "199", "currency": "RUB", "periodicity": "MONTHLY"}
    assert "email" not in json.dumps(shown)
    offer, email, ref = provider.created[0]
    assert (offer.offer_id, offer.currency, offer.periodicity, email) == (OFFER, "RUB", "MONTHLY", "buyer@example.org")
    [row] = await rows(factory)
    assert (row.player_id, row.invoice_id, row.id, row.state) == (1, FIRST, ref, "pending")


@pytest.mark.parametrize("headers,body,status", [
    ({}, {"plan": PLAN, "email": "a@b.c"}, 401),
    ({"X-Test-Owner": "99"}, {"plan": PLAN, "email": "a@b.c"}, 403),
    (ONE, {"plan": PLAN}, 400),
    (ONE, {"plan": PLAN, "email": "not an email"}, 400),
    (ONE, {"plan": 7, "email": "a@b.c"}, 400),
    (ONE, {"plan": "x" * 200, "email": "a@b.c"}, 400),
    (ONE, {"plan": f"{OFFER}:RUB:PERIOD_YEAR", "email": "a@b.c"}, 404),
    (ONE, {"plan": "free", "email": "a@b.c", "amount": 0}, 404),
])
async def test_checkout_refuses_unknown_people_plans_and_emails_before_calling_the_provider(setup, headers, body, status):
    client, provider, factory = setup
    response = await client.post("/render/billing/checkout", json=body, headers=headers)
    assert response.status == status
    assert provider.created == [] and await rows(factory) == []


async def test_a_telegram_sign_in_without_a_player_id_is_still_a_buyer(setup):
    client, provider, factory = setup
    assert (await pay(client, {"X-Test-Telegram": "1234"})).status == 201
    assert (await rows(factory))[0].player_id == 1


async def test_a_second_checkout_while_one_is_open_returns_the_open_one_and_calls_nothing(setup):
    client, provider, factory = setup
    await pay(client)
    response = await pay(client)
    assert response.status == 409
    body = await response.json()
    assert body["error"] == "busy" and body["subscription"]["payment_url"] == "https://pay.example/checkout/1"
    assert len(provider.created) == 1 and len(await rows(factory)) == 1
    assert (await pay(client, {"X-Test-Owner": "2"})).status == 201


async def test_a_lost_answer_blocks_a_blind_retry_and_a_late_webhook_still_finds_its_owner(setup):
    client, provider, factory = setup
    provider.failure = LavaError("lava.top connection failed; request outcome may be unknown")
    assert (await pay(client)).status == 502
    [row] = await rows(factory)
    assert (row.state, row.invoice_id) == ("unknown", None)
    provider.failure = None
    again = await pay(client)
    assert again.status == 409 and (await again.json())["error"] == "busy"
    assert len(provider.created) == 1
    provider.invoices[FIRST] = invoice()
    paid = event("payment.success", clientUtm={"utm_source": "dossier", "utm_content": row.id})
    assert (await hook(client, paid)).status == 204
    [row] = await rows(factory)
    assert (row.invoice_id, row.state) == (FIRST, "active")
    shown = (await (await client.get("/render/billing/status", headers=ONE)).json())["subscription"]
    assert shown["state"] == "active" and shown["access"] is True


async def test_a_rejected_checkout_is_a_known_failure_and_may_be_tried_again(setup):
    client, provider, factory = setup
    provider.failure = LavaError("lava.top request failed", 422)
    assert (await pay(client)).status == 502
    assert (await rows(factory))[0].state == "failed"
    provider.failure = None
    assert (await pay(client)).status == 201


async def test_status_follows_the_provider_and_asks_it_no_more_than_every_few_seconds(setup):
    client, provider, factory = setup
    assert (await (await client.get("/render/billing/status", headers=ONE)).json()) == {"subscription": None, "badge": None}
    await pay(client)
    provider.checked.clear()
    first = (await (await client.get("/render/billing/status", headers=ONE)).json())["subscription"]
    assert first["state"] == "pending" and provider.checked == [FIRST]
    await client.get("/render/billing/status", headers=ONE)
    assert provider.checked == [FIRST]
    provider.invoices[FIRST] = invoice(expires=later(days=30))
    async with factory() as session:
        row = (await session.execute(select(BillingSubscription))).scalars().one()
        row.checked_at = datetime.now(timezone.utc).replace(tzinfo=None) - timedelta(seconds=10)
        await session.commit()
    shown = (await (await client.get("/render/billing/status", headers=ONE)).json())["subscription"]
    assert shown["state"] == "active" and shown["access"] is True and shown["paid_until"].endswith("Z")
    assert shown["payment_url"] is None


async def test_status_belongs_to_the_account_that_asks(setup):
    client, provider, factory = setup
    await pay(client)
    other = await client.get("/render/billing/status", headers={"X-Test-Owner": "2"})
    assert await other.json() == {"subscription": None, "badge": None}
    assert (await client.get("/render/billing/status")).status == 401


@pytest.mark.parametrize("headers,status", [({}, 401), ({"X-Api-Key": "wrong"}, 401), ({"X-Api-Key": "outgoing-test"}, 401)])
async def test_the_webhook_needs_its_own_key_and_reads_nothing_before_it(setup, headers, status):
    client, provider, factory = setup
    response = await client.post("/render/billing/webhook", data="not json at all", headers=headers)
    assert response.status == status
    assert await rows(factory, BillingEvent) == []


async def test_the_webhook_rejects_damaged_known_events_and_oversize_bodies(setup):
    client, provider, factory = setup
    assert (await client.post("/render/billing/webhook", data="{", headers=HOOK)).status == 400
    assert (await hook(client, {"eventType": "payment.success", "contractId": "nope"})).status == 400
    assert (await client.post("/render/billing/webhook", data=b" " * (300 * 1024), headers=HOOK)).status == 413
    assert await rows(factory, BillingEvent) == []


async def test_an_unknown_but_authenticated_event_is_acknowledged_and_not_kept(setup):
    client, provider, factory = setup
    assert (await hook(client, {"eventType": "something.new"})).status == 204
    assert await rows(factory, BillingEvent) == []


async def test_a_payment_event_is_stored_once_and_reconciled_with_the_provider(setup):
    client, provider, factory = setup
    await pay(client)
    provider.invoices[FIRST] = invoice(expires=later(days=30))
    body = event("payment.success")
    assert (await hook(client, body)).status == 204
    assert (await hook(client, body)).status == 204
    events = await rows(factory, BillingEvent)
    assert [item.deduplication_key for item in events] == [f"payment.success:{FIRST}"]
    assert "buyer@example.org" not in json.dumps(events[0].payload) and "buyer" not in events[0].payload
    [row] = await rows(factory)
    assert row.state == "active" and row.paid_until is not None


async def test_a_renewal_reaches_the_first_invoice_through_its_parent_even_out_of_order(setup):
    client, provider, factory = setup
    await pay(client)
    provider.invoices[FIRST] = invoice(expires=later(days=60))
    renewal = event("subscription.recurring.payment.success", RENEWAL, parentContractId=FIRST)
    assert (await hook(client, renewal)).status == 204
    [row] = await rows(factory)
    assert row.state == "active"
    assert abs((row.paid_until - (datetime.now(timezone.utc).replace(tzinfo=None) + timedelta(days=60))).total_seconds()) < 5


async def test_a_cancellation_keeps_access_until_the_paid_through_date(setup):
    client, provider, factory = setup
    await pay(client)
    end = later(days=12)
    provider.invoices[FIRST] = invoice(sub="CANCELLED", expires=end, subscriptionDetails={"expiredAt": end, "cancelledAt": later(minutes=-1)})
    cancelled = {"eventType": "subscription.cancelled", "contractId": FIRST, "cancelledAt": later(minutes=-1), "willExpireAt": end}
    assert (await hook(client, cancelled)).status == 204
    shown = (await (await client.get("/render/billing/status", headers=ONE)).json())["subscription"]
    assert shown["state"] == "cancelled" and shown["access"] is True and shown["cancelled_at"]


async def test_a_cancellation_found_through_a_renewal_id_reaches_the_first_invoice(setup):
    client, provider, factory = setup
    await pay(client)
    provider.invoices[SECOND] = {"id": SECOND, "status": "COMPLETED", "type": "SUBSCRIPTION_RENEWAL", "parentInvoice": {"id": FIRST}}
    provider.invoices[FIRST] = invoice(sub="CANCELLED", expires=later(days=5))
    cancelled = {"eventType": "subscription.cancelled", "contractId": SECOND, "cancelledAt": later(minutes=-1), "willExpireAt": later(days=5)}
    assert (await hook(client, cancelled)).status == 204
    assert (await rows(factory))[0].state == "cancelled"


async def test_a_failed_recurring_payment_stops_a_subscription_that_has_run_out(setup):
    client, provider, factory = setup
    await pay(client)
    provider.invoices[FIRST] = invoice(sub="FAILED", expires=later(days=-1))
    assert (await hook(client, event("subscription.recurring.payment.failed", RENEWAL, parentContractId=FIRST, status="subscription-failed"))).status == 204
    shown = (await (await client.get("/render/billing/status", headers=ONE)).json())["subscription"]
    assert shown["state"] == "failed" and shown["access"] is False


async def test_an_event_for_an_unknown_checkout_is_kept_and_changes_nothing(setup):
    client, provider, factory = setup
    assert (await hook(client, event("payment.success", "11111111-2222-3333-4444-555555555555"))).status == 204
    assert len(await rows(factory, BillingEvent)) == 1 and await rows(factory) == []


async def test_a_provider_outage_still_stores_the_event_and_a_later_status_check_catches_up(setup):
    client, provider, factory = setup
    await pay(client)
    provider.broken = True
    assert (await hook(client, event("payment.success"))).status == 204
    assert len(await rows(factory, BillingEvent)) == 1
    assert (await rows(factory))[0].state == "pending"
    provider.broken = False
    provider.invoices[FIRST] = invoice()
    async with factory() as session:
        row = (await session.execute(select(BillingSubscription))).scalars().one()
        row.checked_at = None
        await session.commit()
    shown = (await (await client.get("/render/billing/status", headers=ONE)).json())["subscription"]
    assert shown["state"] == "active"


@pytest.mark.parametrize("kind", ["refund.success", "chargeback.initiated"])
async def test_refunds_and_chargebacks_are_stored_but_never_revoke_access_by_guess(setup, kind):
    client, provider, factory = setup
    await pay(client)
    provider.invoices[FIRST] = invoice()
    await hook(client, event("payment.success"))
    provider.checked.clear()
    body = {"eventType": kind, "event_id": "22222222-3333-4444-5555-666666666666", "created_at": later(minutes=-1), "data": {"buyer": {"email": "buyer@example.org"}, "amount": 199}}
    assert (await hook(client, body)).status == 204
    assert provider.checked == []
    assert (await rows(factory))[0].state == "active"
    stored = [item for item in await rows(factory, BillingEvent) if item.kind == kind]
    assert len(stored) == 1 and "buyer@example.org" not in json.dumps(stored[0].payload)


async def test_cancelling_uses_the_first_invoice_and_the_saved_email_and_keeps_the_paid_period(setup):
    client, provider, factory = setup
    assert (await client.post("/render/billing/cancel", headers=ONE)).status == 409
    await pay(client)
    provider.invoices[FIRST] = invoice(expires=later(days=20))
    await hook(client, event("payment.success"))
    end = later(days=20)
    provider.invoices[FIRST] = invoice(sub="CANCELLED", expires=end)
    response = await client.post("/render/billing/cancel", headers=ONE)
    assert response.status == 200
    shown = (await response.json())["subscription"]
    assert shown["state"] == "cancelled" and shown["access"] is True
    assert (await client.post("/render/billing/cancel", headers=ONE)).status == 200
    assert provider.cancelled == [(FIRST, "buyer@example.org")]
    assert (await client.post("/render/billing/cancel", headers={"X-Test-Owner": "2"})).status == 409
    assert (await client.post("/render/billing/cancel")).status == 401


async def test_a_cancel_the_provider_cannot_take_changes_nothing(setup):
    client, provider, factory = setup
    await pay(client)
    provider.invoices[FIRST] = invoice()
    await hook(client, event("payment.success"))

    async def broken(invoice_id, email):
        raise LavaError("lava.top connection failed")

    provider.cancel = broken
    response = await client.post("/render/billing/cancel", headers=ONE)
    assert response.status == 502 and await response.json() == {"error": "payment provider unavailable"}
    assert (await rows(factory))[0].state == "active"


async def test_cancellation_reconciles_a_lost_reply(setup):
    client, provider, _ = setup
    await pay(client)
    provider.invoices[FIRST] = invoice()
    await hook(client, event("payment.success"))

    async def lost_reply(invoice_id, email):
        provider.invoices[invoice_id] = invoice(sub="CANCELLED")
        raise LavaError("connection closed")

    provider.cancel = lost_reply
    response = await client.post("/render/billing/cancel", headers=ONE)
    assert response.status == 200
    shown = (await response.json())["subscription"]
    assert shown["state"] == "cancelled" and shown["access"]


async def test_a_paid_subscription_blocks_a_second_one_until_it_ends(setup):
    client, provider, factory = setup
    await pay(client)
    provider.invoices[FIRST] = invoice()
    await hook(client, event("payment.success"))
    response = await pay(client)
    assert response.status == 409 and (await response.json())["error"] == "exists"
    async with factory() as session:
        row = (await session.execute(select(BillingSubscription))).scalars().one()
        row.paid_until = datetime.now(timezone.utc).replace(tzinfo=None) - timedelta(days=1)
        row.checked_at = datetime.now(timezone.utc).replace(tzinfo=None)
        await session.commit()
    shown = (await (await client.get("/render/billing/status", headers=ONE)).json())["subscription"]
    assert shown["state"] == "expired" and shown["access"] is False


STATUS = "/render/billing/status"
DAY = 86400


async def subscribed(client, provider, plan=PLAN, days=30):
    assert (await pay(client, plan=plan)).status == 201
    provider.invoices[FIRST] = invoice(expires=later(days=days))
    assert (await hook(client, event("payment.success"))).status == 204


async def shown_to(client, headers=ONE):
    return (await (await client.get(STATUS, headers=headers)).json())["subscription"]


async def paid_change(client, provider, factory, plan, days=30):
    row = next(row for row in await rows(factory) if row.plan_key == plan)
    provider.invoices[row.invoice_id] = {**invoice(expires=later(days=days)), "id": row.invoice_id}
    assert (await hook(client, event("payment.success", contract=row.invoice_id))).status == 204
    return row.id


async def test_a_higher_tier_replaces_the_held_one_and_carries_its_unused_days_over(setup):
    client, provider, factory = setup
    await subscribed(client, provider, days=20)
    plain = await pay(client, plan=PRO)
    assert plain.status == 409 and (await plain.json())["error"] == "exists"
    response = await pay(client, plan=PRO, change=True)
    assert response.status == 201
    asked = (await response.json())["subscription"]
    assert (asked["state"], asked["plan"]["id"], asked["payment_url"]) == ("pending", PRO, "https://pay.example/checkout/2")
    held = await shown_to(client)
    assert (held["plan"]["id"], held["state"], held["access"]) == (PLAN, "active", True)
    assert (held["change"]["state"], held["change"]["plan"]["id"], held["change"]["payment_url"]) == ("pending", PRO, "https://pay.example/checkout/2")
    assert provider.cancelled == [] and held["carried_seconds"] == 0
    await paid_change(client, provider, factory, PRO)
    now = await shown_to(client)
    assert (now["plan"]["id"], now["state"], now["access"], now["change"]) == (PRO, "active", True, None)
    assert provider.cancelled == [(FIRST, "buyer@example.org")]
    assert abs(now["carried_seconds"] - 10 * DAY) < 300
    old = next(row for row in await rows(factory) if row.plan_key == PLAN)
    assert old.state == "replaced" and old.cancelled_at is not None
    assert (await shown_to(client))["carried_seconds"] == now["carried_seconds"]
    assert provider.cancelled == [(FIRST, "buyer@example.org")]


async def test_a_lower_tier_and_the_plan_already_held_are_not_a_change(setup):
    client, provider, factory = setup
    await subscribed(client, provider, plan=PRO)
    same = await pay(client, plan=PRO, change=True)
    assert same.status == 409 and (await same.json())["error"] == "same"
    lower = await pay(client, plan=PLAN, change=True)
    body = await lower.json()
    assert lower.status == 409 and body["error"] == "lower" and body["subscription"]["plan"]["id"] == PRO
    assert len(provider.created) == 1 and len(await rows(factory)) == 1 and provider.cancelled == []


@pytest.mark.parametrize("wanted,rate", [
    (f"{OFFER}:RUB:PERIOD_90_DAYS", (199 / 30) / (540 / 90)),
    (f"{OFFER}:USD:MONTHLY", 1.0),
    (f"{HIGH}:USD:MONTHLY", 0.5),
])
async def test_another_period_or_currency_is_a_change_weighed_by_the_price_of_a_day(setup, wanted, rate):
    client, provider, factory = setup
    await subscribed(client, provider, days=30)
    assert (await pay(client, plan=wanted, change=True)).status == 201
    await paid_change(client, provider, factory, wanted)
    now = await shown_to(client)
    assert now["plan"]["id"] == wanted and now["state"] == "active"
    assert abs(now["carried_seconds"] - 30 * DAY * rate) < 300
    assert provider.cancelled == [(FIRST, "buyer@example.org")]


async def test_an_unpaid_change_leaves_the_held_subscription_alone_and_blocks_another_try(setup):
    client, provider, factory = setup
    await subscribed(client, provider)
    assert (await pay(client, plan=PRO, change=True)).status == 201
    again = await pay(client, plan=f"{HIGH}:USD:MONTHLY", change=True)
    body = await again.json()
    assert again.status == 409 and body["error"] == "busy" and body["subscription"]["plan"]["id"] == PRO
    assert len(provider.created) == 2 and provider.cancelled == []
    async with factory() as session:
        row = (await session.execute(select(BillingSubscription).where(BillingSubscription.plan_key == PRO))).scalars().one()
        row.created_at = row.created_at - timedelta(hours=1)
        await session.commit()
    held = await shown_to(client)
    assert (held["plan"]["id"], held["state"], held["change"]) == (PLAN, "active", None)
    assert next(row for row in await rows(factory) if row.plan_key == PLAN).state == "active"


async def test_a_change_the_provider_cannot_cancel_yet_is_shown_and_finished_later(setup):
    client, provider, factory = setup
    await subscribed(client, provider, days=20)
    await pay(client, plan=PRO, change=True)
    cancel = provider.cancel

    async def broken(invoice_id, email):
        raise LavaError("lava.top connection failed")

    provider.cancel = broken
    await paid_change(client, provider, factory, PRO)
    now = await shown_to(client)
    assert (now["plan"]["id"], now["state"]) == (PRO, "active")
    carried = now["carried_seconds"]
    assert abs(carried - 10 * DAY) < 300
    assert next(row for row in await rows(factory) if row.plan_key == PLAN).state == "active"
    provider.cancel = cancel
    later_on = await shown_to(client)
    assert later_on["plan"]["id"] == PRO and later_on["carried_seconds"] == carried
    assert provider.cancelled == [(FIRST, "buyer@example.org")]
    assert next(row for row in await rows(factory) if row.plan_key == PLAN).state == "replaced"
    await shown_to(client)
    assert provider.cancelled == [(FIRST, "buyer@example.org")]


async def test_a_cancelled_subscription_that_still_runs_is_carried_over_without_another_cancel(setup):
    client, provider, factory = setup
    await subscribed(client, provider, days=20)
    provider.invoices[FIRST] = invoice(sub="CANCELLED", expires=later(days=20))
    assert (await client.post("/render/billing/cancel", headers=ONE)).status == 200
    assert (await pay(client, plan=PRO, change=True)).status == 201
    await paid_change(client, provider, factory, PRO)
    now = await shown_to(client)
    assert now["plan"]["id"] == PRO and abs(now["carried_seconds"] - 10 * DAY) < 300
    assert provider.cancelled == [(FIRST, "buyer@example.org")]
    assert next(row for row in await rows(factory) if row.plan_key == PLAN).state == "replaced"


def held_row(at, **fields):
    base = dict(state="cancelled", paid_until=at - timedelta(days=1), bonus_seconds=3 * DAY, created_at=at - timedelta(days=40), plan_key=PLAN, title="Dossier", name="Plus", amount="199", currency="RUB", periodicity="MONTHLY")
    return BillingSubscription(**{**base, **fields})


@pytest.mark.parametrize("state", ["cancelled", "active", "expired", "failed"])
def test_carried_days_keep_access_after_the_paid_period_and_then_run_out(state):
    at = datetime(2026, 10, 9, 12, 0)
    row = held_row(at, state=state)
    assert subscriptions.has_access(row, at)
    shown = subscriptions.view(row, at)
    assert (shown["state"], shown["access"], shown["paid_until"], shown["carried_seconds"]) == ("cancelled", True, "2026-10-11T12:00:00Z", 3 * DAY)
    after = at + timedelta(days=2, seconds=1)
    assert not subscriptions.has_access(row, after)
    assert subscriptions.view(row, after)["state"] == ("expired" if state in ("cancelled", "active") else state)


def test_a_renewing_subscription_shows_its_next_payment_and_not_the_carried_end():
    at = datetime(2026, 10, 9, 12, 0)
    row = held_row(at, state="active", paid_until=at + timedelta(days=5))
    shown = subscriptions.view(row, at)
    assert (shown["state"], shown["paid_until"], shown["carried_seconds"]) == ("active", "2026-10-14T12:00:00Z", 3 * DAY)
    assert not subscriptions.has_access(held_row(at, state="failed", bonus_seconds=0), at)
    assert not subscriptions.has_access(held_row(at, state="pending"), at)


def test_a_paid_plan_without_a_date_is_asked_about_again_within_a_minute():
    at = datetime(2026, 11, 6, 12, 0)
    undated = held_row(at, state="active", paid_until=None, checked_at=at - timedelta(minutes=2))
    dated = held_row(at, state="active", paid_until=at + timedelta(days=5), checked_at=at - timedelta(minutes=2))
    assert subscriptions.due(undated, at)
    assert not subscriptions.due(dated, at)
    assert not subscriptions.due(held_row(at, state="active", paid_until=None, checked_at=at - timedelta(seconds=30)), at)


def test_a_replaced_subscription_stays_replaced_whatever_the_provider_says():
    at = datetime(2026, 10, 9, 12, 0)
    row = held_row(at, state="replaced", paid_until=at + timedelta(days=9))
    subscriptions.apply_invoice(row, {"status": "COMPLETED", "subscriptionStatus": "ACTIVE", "subscriptionDetails": {"expiredAt": "2999-01-01T00:00:00Z"}}, at)
    assert row.state == "replaced" and row.checked_at == at
    assert not subscriptions.has_access(row, at) and not subscriptions.blocks(row, at)


async def test_the_change_columns_are_added_to_a_table_made_before_them():
    from sqlalchemy import text

    from db.migrations._utils import existing_columns
    from db.migrations.add_billing_change import run_billing_change_migration

    engine = create_async_engine("sqlite+aiosqlite:///:memory:")
    await run_billing_change_migration(engine)
    async with engine.begin() as conn:
        await conn.execute(text("CREATE TABLE billing_subscriptions (id VARCHAR(32) PRIMARY KEY, state VARCHAR(16) NOT NULL)"))
        await conn.execute(text("INSERT INTO billing_subscriptions (id, state) VALUES ('a', 'active')"))
    await run_billing_change_migration(engine)
    await run_billing_change_migration(engine)
    async with engine.begin() as conn:
        assert {"replaces_id", "credit_rate", "bonus_seconds", "settled_at"} <= await existing_columns(conn, "billing_subscriptions")
        assert (await conn.execute(text("SELECT bonus_seconds, replaces_id FROM billing_subscriptions"))).all() == [(None, None)]
    await engine.dispose()


@pytest.mark.parametrize("invoice_body,start,state", [
    ({"status": "NEW"}, "pending", "pending"),
    ({"status": "IN_PROGRESS"}, "creating", "pending"),
    ({"status": "FAILED"}, "pending", "failed"),
    ({"status": "COMPLETED", "subscriptionStatus": "ACTIVE", "subscriptionDetails": {"expiredAt": "2999-01-01T00:00:00Z"}}, "pending", "active"),
    ({"status": "COMPLETED", "subscriptionStatus": "CANCELLED", "subscriptionDetails": {"expiredAt": "2999-01-01T00:00:00Z", "cancelledAt": "2026-01-01T00:00:00Z"}}, "active", "cancelled"),
    ({"status": "COMPLETED", "subscriptionStatus": "FAILED"}, "active", "failed"),
    ({"status": "COMPLETED", "subscriptionStatus": "ACTIVE", "subscriptionDetails": {"terminatedAt": "2020-01-01T00:00:00Z"}}, "active", "expired"),
    ({"status": "FAILED", "subscriptionStatus": "ACTIVE"}, "active", "active"),
    ({"status": "NEW"}, "active", "active"),
    ({"status": "SOMETHING"}, "pending", "pending"),
    ({}, "pending", "pending"),
])
def test_the_provider_invoice_decides_the_state(invoice_body, start, state):
    at = datetime(2026, 10, 9, 12, 0)
    row = BillingSubscription(state=start, created_at=at - timedelta(minutes=1), paid_until=None, cancelled_at=None)
    subscriptions.apply_invoice(row, invoice_body, at)
    assert row.state == state
    assert row.checked_at == at


def test_an_unpaid_invoice_that_is_old_enough_expires():
    at = datetime(2026, 10, 9, 12, 0)
    row = BillingSubscription(state="pending", created_at=at - timedelta(hours=1))
    subscriptions.apply_invoice(row, {"status": "NEW"}, at)
    assert row.state == "expired"


@pytest.mark.parametrize("value,expected", [
    ("2024-02-05T09:38:27.33277Z", datetime(2024, 2, 5, 9, 38, 27, 332770)),
    ("2024-02-05T12:38:27+03:00", datetime(2024, 2, 5, 9, 38, 27)),
    ("2024-02-05T09:38:27", datetime(2024, 2, 5, 9, 38, 27)),
    ("yesterday", None), (None, None), (5, None),
])
def test_provider_times_become_utc_wall_clock(value, expected):
    assert subscriptions.moment(value) == expected


async def test_a_long_payment_link_is_kept_whole(setup):
    client, provider, factory = setup
    link = "https://pay.example/checkout/" + "t" * 1500

    async def create(offer, email, ref):
        return Checkout(FIRST, link)

    provider.create = create
    response = await pay(client)
    assert response.status == 201 and (await response.json())["subscription"]["payment_url"] == link
    assert BillingSubscription.__table__.c.payment_url.type.__class__.__name__ == "Text"


async def test_a_fault_of_our_own_is_answered_as_ours_and_logged(setup, caplog):
    client, provider, factory = setup

    async def create(offer, email, ref):
        raise RuntimeError("storage broke")

    provider.create = create
    response = await pay(client)
    assert response.status == 500 and await response.json() == {"error": "checkout failed"}
    assert "broke on our side" in caplog.text


def served_row(at, plan=PLAN, name="Plus", days_ago=0, days=30, **fields):
    base = dict(id=uuid.uuid4().hex, player_id=1, state="active", plan_key=plan, title="Dossier", name=name, amount="199", currency="RUB", periodicity="MONTHLY", email="a@b.c", created_at=at - timedelta(days=days_ago), paid_until=at - timedelta(days=days_ago) + timedelta(days=days), bonus_seconds=0)
    return BillingSubscription(**{**base, **fields})


@pytest.mark.parametrize("days,stage", [(0, 1), (89, 1), (90, 2), (364, 2), (365, 3), (729, 3), (730, 4), (5000, 4)])
def test_the_stage_follows_the_time_of_paid_subscription(days, stage):
    assert subscriptions.stage_of(timedelta(days=days), True) == stage
    assert subscriptions.stage_of(timedelta(days=days), False) == 0


def test_tenure_counts_lived_paid_time_across_breaks_and_stops_at_a_replacement():
    at = datetime(2026, 10, 9, 12, 0)
    year_bought_ten_days_ago = served_row(at, days_ago=10, days=365)
    assert subscriptions.lived(year_bought_ten_days_ago, at) == timedelta(days=10), "a year bought ahead counts as it is lived"
    ended = served_row(at, days_ago=200, days=60, state="expired")
    assert subscriptions.lived(ended, at) == timedelta(days=60)
    replaced = served_row(at, days_ago=100, days=90, state="replaced", cancelled_at=at - timedelta(days=80))
    assert subscriptions.lived(replaced, at) == timedelta(days=20), "what was carried over is lived on the new subscription"
    carried = served_row(at, days_ago=80, days=30, state="cancelled", bonus_seconds=10 * DAY)
    assert subscriptions.lived(carried, at) == timedelta(days=40)
    unpaid = served_row(at, days_ago=5, state="pending", paid_until=None)
    assert subscriptions.lived(unpaid, at) == timedelta()
    assert subscriptions.tenure([year_bought_ten_days_ago, ended, replaced, carried, unpaid], at) == timedelta(days=130)


async def test_a_badge_tells_the_tier_the_stage_and_the_tiers_once_bought(setup):
    client, provider, factory = setup
    empty = await (await client.get(STATUS, headers=ONE)).json()
    assert empty["badge"] is None
    await subscribed(client, provider, days=20)
    await pay(client, plan=PRO, change=True)
    await paid_change(client, provider, factory, PRO)
    async with factory() as session:
        for row in (await session.execute(select(BillingSubscription))).scalars().all():
            row.created_at = row.created_at - timedelta(days=100 if row.plan_key == PLAN else 95)
            if row.cancelled_at is not None:
                row.cancelled_at = row.cancelled_at - timedelta(days=95)
        await session.commit()
    badge = (await (await client.get(STATUS, headers=ONE)).json())["badge"]
    assert badge["tier"] == {"offer": HIGH, "name": "Pro", "rank": 1} and badge["title"] == badge["tier"]
    assert badge["owned"] == [{"offer": OFFER, "name": "Plus", "rank": 0}, {"offer": HIGH, "name": "Pro", "rank": 1}]
    assert (badge["stage"], badge["show_badge"], badge["show_title"], badge["active"]) == (2, True, True, True)
    assert 99 <= badge["served_days"] <= 101


async def test_the_title_is_chosen_among_bought_tiers_and_both_marks_can_be_hidden(setup):
    client, provider, factory = setup
    wear = lambda body, headers=ONE: client.post("/render/billing/badge", json=body, headers=headers)
    assert (await wear({"show_title": False})).status == 409, "nothing was bought yet"
    await subscribed(client, provider)
    await pay(client, plan=PRO, change=True)
    await paid_change(client, provider, factory, PRO)
    worn = await wear({"title": OFFER})
    assert worn.status == 200 and (await worn.json())["badge"]["title"] == {"offer": OFFER, "name": "Plus", "rank": 0}
    assert (await (await client.get(STATUS, headers=ONE)).json())["badge"]["tier"]["offer"] == HIGH, "the colour stays with the held tier"
    assert (await wear({"title": PRODUCT})).status == 409
    for body in ({"title": "not an id"}, {"show_badge": "yes"}, []):
        assert (await wear(body)).status == 400
    assert (await client.post("/render/billing/badge", json={"show_badge": False})).status == 401
    seen = lambda: client.get("/render/billing/badges?players=1,2,77", headers={"X-Test-Owner": "2"})
    shown = (await (await seen()).json())["badges"]
    assert shown == {"1": {"rank": 1, "name_rank": 1, "stage": 1, "title": {"offer": OFFER, "name": "Plus", "rank": 0}, "active": True}}
    assert (await wear({"show_title": False})).status == 200
    assert (await (await seen()).json())["badges"] == {"1": {"rank": 1, "name_rank": 1, "stage": 1, "title": None, "active": True}}
    assert (await wear({"show_badge": False})).status == 200
    assert (await (await seen()).json())["badges"] == {}, "with both hidden nobody is told anything"
    assert (await client.get("/render/billing/badges?players=x", headers=ONE)).status == 400
    assert (await client.get("/render/billing/badges?players=1")).status == 401


async def test_former_subscriber_keeps_name_and_profile_colour_without_badge_or_sub_title(setup):
    client, provider, factory = setup
    await subscribed(client, provider)
    async with factory() as session:
        row = (await session.execute(select(BillingSubscription))).scalars().one()
        row.created_at = row.created_at - timedelta(days=400)
        row.paid_until = datetime.now(timezone.utc).replace(tzinfo=None) - timedelta(days=5)
        row.state, row.checked_at = "expired", datetime.now(timezone.utc).replace(tzinfo=None)
        await session.commit()
    body = await (await client.get(STATUS, headers=ONE)).json()
    assert body["subscription"]["access"] is False
    assert (body["badge"]["stage"], body["badge"]["active"], body["badge"]["tier"]["offer"]) == (3, False, OFFER)
    shown = (await (await client.get("/render/billing/badges?players=1", headers=ONE)).json())["badges"]
    assert shown["1"] == {"rank": None, "name_rank": 0, "stage": 3, "title": None, "active": False}
    assert await billing.worn_mark(1) is None
    assert await billing.worn_title(1) is None
    assert await billing.palette_of(1, what="tint_cards") == {"rank": 0, "stage": 3}
    assert await billing.palette_of(1, what="tint_titles") is None


async def test_an_active_plan_without_an_end_from_lava_gets_one_and_counts_as_paid(setup):
    client, provider, factory = setup
    await pay(client)
    provider.invoices[FIRST] = {"id": FIRST, "status": "COMPLETED", "subscriptionStatus": "ACTIVE", "subscriptionDetails": {}}
    async with factory() as session:
        row = (await session.execute(select(BillingSubscription))).scalars().one()
        row.created_at = datetime.now(timezone.utc).replace(tzinfo=None) - timedelta(days=40)
        row.checked_at = None
        await session.commit()
    shown = (await (await client.get("/render/billing/status", headers=ONE)).json())["subscription"]
    end = datetime.fromisoformat(shown["paid_until"].replace("Z", "+00:00"))
    left = end - datetime.now(timezone.utc)
    assert shown["state"] == "active" and timedelta(days=19) < left < timedelta(days=21)
    from services import incidents
    noted, = await incidents.recent("billing")
    assert noted.stage == "lava" and '"reckoned"' in noted.detail
    held = await subscriptions.badge(1, ())
    assert held is not None and held["active"]


async def test_the_webhook_end_is_taken_when_the_invoice_names_none(setup):
    _, provider, factory = setup
    provider.invoices[FIRST] = {"id": FIRST, "status": "COMPLETED", "subscriptionStatus": "ACTIVE"}
    row = BillingSubscription(id="x", player_id=1, invoice_id=FIRST, plan_key=PLAN, amount="199", currency="RUB", periodicity="MONTHLY",
                              email="a@b.c", state="pending", created_at=datetime.now(timezone.utc).replace(tzinfo=None))
    hint = datetime.now(timezone.utc).replace(tzinfo=None) + timedelta(days=12)
    await subscriptions.refresh(row, provider, hint)
    assert row.state == "active" and row.paid_until == hint


def test_a_stamp_of_an_aware_moment_is_still_one_timestamp():
    aware = datetime(2026, 12, 1, 10, 0, tzinfo=timezone.utc)
    assert subscriptions.stamp(aware) == "2026-12-01T10:00:00Z"
