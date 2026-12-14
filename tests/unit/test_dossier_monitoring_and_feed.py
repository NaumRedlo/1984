from datetime import datetime, timedelta
from unittest.mock import AsyncMock

import pytest_asyncio
from aiohttp import web
from aiohttp.test_utils import TestClient, TestServer
from sqlalchemy import select
from sqlalchemy.ext.asyncio import async_sessionmaker, create_async_engine

import db.models
from db import player_sync
from db.database import Base
from db.models.best_score import UserBestScore
from db.models.map_attempt import UserMapAttempt
from db.models.player import Player
from db.models.player_snapshot import PlayerSnapshot
from db.models.render_worker_token import RenderWorkerToken
from db.models.title_progress import UserTitleProgress
from db.models.user import User
from services.leaderboard.snapshots import ensure_player_snapshots
from services.render_farm import billing, community, events, http, invites, players, subscriptions
from tasks.live_tracker import HOT_SECONDS, LiveTracker
from utils.timeutils import utcnow


@pytest_asyncio.fixture
async def factory(monkeypatch):
    import db.database

    player_sync.switch_on()
    engine = create_async_engine("sqlite+aiosqlite:///:memory:")
    async with engine.begin() as conn:
        await conn.run_sync(Base.metadata.create_all)
    maker = async_sessionmaker(engine, expire_on_commit=False)
    monkeypatch.setattr(db.database, "AsyncSessionFactory", maker)
    monkeypatch.setattr(billing, "AsyncSessionFactory", maker)
    monkeypatch.setattr(subscriptions, "AsyncSessionFactory", maker)
    yield maker
    community.forget_gathered()
    community.forget_holders()
    players.forget_everyone()
    http._card_cache.clear()
    await engine.dispose()


class _FakeOsu:
    def __init__(self):
        self.asked = []

    async def get_user_extended_data(self, osu_id):
        self.asked.append(osu_id)
        return {
            "rank_history": [22000, 21500, 21000],
            "level": 90,
            "level_progress": 50,
            "country_rank": 800,
            "maximum_combo": 1200,
            "replays_watched": 10,
            "total_maps": 500,
            "is_online": True,
            "grade_counts": {"a": 10, "s": 20, "sh": 5, "ss": 2, "ssh": 1},
            "join_date": "2020-01-01T00:00:00+00:00",
            "last_visit": (utcnow() - timedelta(hours=1)).strftime("%Y-%m-%dT%H:%M:%S+00:00"),
            "country_name": "Russia",
            "total_score": 123456789,
        }

    async def get_beatmap(self, beatmap_id):
        return None


async def test_osu_only_player_gets_snapshots_history_card_and_server_feed(factory, monkeypatch):
    now = utcnow().replace(microsecond=0)
    monkeypatch.setattr(http, "RENDER_WORKER_TOKEN", "shared-secret")
    osu = _FakeOsu()
    monkeypatch.setattr(http, "_osu", osu)

    async with factory() as s:
        tg_user = User(
            chat_id=-1001, telegram_id=7, osu_username="tg_player", osu_user_id=700,
            player_pp=8000, global_rank=15000, country="RU", accuracy=98.1, play_count=5000,
            play_time=36000, ranked_score=5_000_000, total_hits=1_000_000,
            best_scores_baseline_at=now - timedelta(days=20),
        )
        osu_only = Player(
            osu_user_id=800, telegram_id=None, osu_username="dossier_only",
            player_pp=6500, global_rank=21000, country="DE", accuracy=97.5, play_count=3000,
            play_time=18000, ranked_score=2_000_000, total_hits=600_000,
            best_scores_baseline_at=now - timedelta(days=20),
        )
        other_osu = Player(
            osu_user_id=900, telegram_id=None, osu_username="second_dossier",
            player_pp=4000, global_rank=50000, country="JP", accuracy=96.0, play_count=1500,
            play_time=7200, ranked_score=1_000_000, total_hits=300_000,
        )
        s.add_all([tg_user, osu_only, other_osu])
        await s.flush()
        s.add_all([
            RenderWorkerToken(digest="1" * 64, player_id=osu_only.id),
            RenderWorkerToken(digest="2" * 64, player_id=other_osu.id),
            UserTitleProgress(player_id=osu_only.id, title_code="wysi", current_value=1, unlocked=True, unlocked_at=now - timedelta(hours=2)),
            UserMapAttempt(player_id=osu_only.id, score_id=901, beatmap_id=55, pp=340.0, accuracy=99.1, rank="S",
                           mods="HD", artist="Camellia", title="Exit", version="Extra",
                           played_at=now - timedelta(minutes=5), passed=True),
            UserBestScore(player_id=osu_only.id, score_id=902, beatmap_id=56, pp=380.0, accuracy=98.9, rank="S",
                          mods="HD", artist="xi", title="Blue Zenith", version="Four Dimensions",
                          created_at=now - timedelta(hours=1)),
        ])
        await s.commit()
        osu_only_id, other_osu_id = osu_only.id, other_osu.id

        # Daily player snapshots cover both Telegram and osu!-only players
        captured = await ensure_player_snapshots(s, now=now - timedelta(days=2))
        assert captured == 3
        osu_only.player_pp = 6700
        osu_only.global_rank = 20100
        captured_today = await ensure_player_snapshots(s, now=now)
        assert captured_today == 3
        await s.commit()

        snaps = (await s.execute(select(PlayerSnapshot).where(PlayerSnapshot.player_id == osu_only_id))).scalars().all()
        assert len(snaps) == 2

        # title_holders counts osu!-only Dossier players too
        holders = await community.title_holders(s)
        assert holders["players"] == 3 and holders["held"]["wysi"] == 1

    tok_a = "tok-a-" + "a" * 58
    tok_b = "tok-b-" + "b" * 58
    invites.remember(tok_a, invites.Owner(0, "dossier_only", osu_only_id))
    invites.remember(tok_b, invites.Owner(0, "second_dossier", other_osu_id))
    app = web.Application()
    app.add_routes(http.make_routes())
    client = TestClient(TestServer(app))
    await client.start_server()
    try:
        headers_a = {"Authorization": f"Bearer {tok_a}", "X-Render-Worker": "mac"}
        headers_b = {"Authorization": f"Bearer {tok_b}", "X-Render-Worker": "win"}

        # /render/me/card works for osu!-only players and cache keys do not collide
        card_a = await client.get("/render/me/card", headers=headers_a)
        assert card_a.status == 200
        assert (await card_a.json())["username"] == "dossier_only"
        card_b = await client.get("/render/me/card", headers=headers_b)
        assert card_b.status == 200
        assert (await card_b.json())["username"] == "second_dossier"

        # Server-wide community feed includes osu!-only and Telegram players, live plays, happenings, and history
        body = await (await client.get("/render/community?scope=server", headers=headers_a)).json()
        names = [p["name"] for p in body["people"]]
        assert set(names) == {"tg_player", "dossier_only", "second_dossier"}
        me_card = next(p for p in body["people"] if p["name"] == "dossier_only")
        assert me_card["you"] is True and me_card["id"] == -osu_only_id
        assert len(body["live"]) == 1 and body["live"][0]["who"] == -osu_only_id
        assert {h["kind"] for h in body["happened"]} == {"top_play", "title"}
        assert len(body["me"]["history"]) == 2
        assert body["me"]["history"][-1]["rank"] == 20100
    finally:
        await client.close()
        invites.forget(invites.digest(tok_a))
        invites.forget(invites.digest(tok_b))


async def test_guest_feed_is_public_and_contains_only_event_authors(factory, monkeypatch):
    snapshot = {"at": 1, "week": 1, "week_began": 0, "live": [{"who": 4}], "happened": [], "titles": [],
                "people": [{"id": 4, "name": "author", "osu_id": 12, "avatar": "avatar", "you": True},
                           {"id": 8, "name": "bystander"}]}
    gather = AsyncMock(return_value=snapshot)
    monkeypatch.setattr(community, "gather_server_shared", gather)
    app = web.Application()
    app.add_routes(http.make_routes())
    async with TestClient(TestServer(app)) as client:
        response = await client.get("/render/community/feed?chat=-100")
        assert response.status == 200
        data = await response.json()
        assert data["live"] == [{"who": 4}]
        assert data["people"] == [{"id": 4, "name": "author", "osu_id": 12, "avatar": "avatar"}]
        assert "chat" not in data and "me" not in data
        assert gather.await_args.args[1:] == (0,) and not gather.await_args.kwargs
        again = await client.get("/render/community/feed", headers={"If-None-Match": response.headers["ETag"]})
        assert again.status == 304


async def test_wearing_a_title_syncs_across_player_and_all_chat_rows(factory):
    async with factory() as s:
        u1 = User(chat_id=-1001, telegram_id=7, osu_username="Naum", osu_user_id=70)
        u2 = User(chat_id=-2002, telegram_id=7, osu_username="Naum", osu_user_id=70)
        s.add_all([u1, u2])
        await s.flush()
        pid = u1.player_id
        s.add(UserTitleProgress(player_id=pid, title_code="wysi", current_value=1, unlocked=True, unlocked_at=utcnow()))
        await s.commit()

        assert await community.wear(s, 0, None, "wysi", player_id=pid) == community.WORN
        rows = (await s.execute(select(User).where(User.player_id == pid))).scalars().all()
        player = await s.get(Player, pid)
        assert player.active_title_code == "wysi"
        assert [r.active_title_code for r in rows] == ["wysi", "wysi"]

        # Direct Player update also propagates via player_sync
        player.active_title_code = None
        await s.commit()
        rows = (await s.execute(select(User).where(User.player_id == pid))).scalars().all()
        assert [r.active_title_code for r in rows] == [None, None]


async def test_live_tracker_promotes_active_players_and_broadcasts_live_event(factory, monkeypatch):
    import utils.title_progress

    monkeypatch.setattr(utils.title_progress, "evaluate_recent_plays", AsyncMock(return_value=[]))
    told = []

    async def fake_tell(target, topic):
        told.append((target, topic))
        return 1

    monkeypatch.setattr(events.hub, "tell", fake_tell)

    class _Client:
        async def get_user_recent_scores(self, osu_user_id, limit=20, mode="osu"):
            return [{"id": 123, "beatmap": {"id": 10}, "statistics": {}, "passed": True}]

        async def sync_user_map_attempts(self, user, session, scores):
            return len(scores)

    async with factory() as s:
        s.add(User(chat_id=-1, telegram_id=7, osu_username="Naum", osu_user_id=70))
        await s.commit()

    now = [1000.0]
    tracker = LiveTracker(_Client(), clock=lambda: now[0])
    assert await tracker.catch(70) == 1
    assert told == [(None, "live")]
    assert 70 in tracker.hot
    now[0] += HOT_SECONDS + 1
    assert tracker.due([70]) == [70]


async def test_billing_badges_exposes_title_tints_for_creators(factory, monkeypatch):
    async with factory() as s:
        creator = Player(osu_user_id=billing.CREATORS[0], osu_username="NaumRedlo")
        s.add(creator)
        await s.commit()
        pid = creator.id

    async def _guard(req):
        return None

    async def _who(req):
        return invites.Owner(1, "viewer", pid)

    app = web.Application()
    app.add_routes(billing.routes(_guard, _who))
    async with TestClient(TestServer(app)) as client:
        resp = await client.get(f"/render/billing/badges?players={pid}")
        assert resp.status == 200
        body = await resp.json()
        assert body["title_tints"] == {str(pid): billing.CREATOR_MARK}


async def test_gather_server_with_chat_keeps_chat_membership_and_server_feed(factory):
    now = datetime(2026, 12, 2, 12, 0, 0)
    chat_id = -100777
    async with factory() as db_session:
        p_chat = Player(osu_user_id=701, osu_username="ChatMember", player_pp=4500.0, telegram_id=1001)
        p_out = Player(osu_user_id=702, osu_username="DossierOnly", player_pp=6200.0, app_profile='{"username":"DossierOnly"}')
        db_session.add_all([p_chat, p_out])
        await db_session.flush()
        u_chat = User(telegram_id=1001, chat_id=chat_id, player_id=p_chat.id, osu_user_id=701, osu_username="ChatMember", player_pp=4500.0)
        db_session.add(u_chat)
        db_session.add(RenderWorkerToken(digest="9" * 64, player_id=p_out.id))
        db_session.add(UserMapAttempt(player_id=p_out.id, score_id=9901, beatmap_id=11, beatmapset_id=1, title="ServerMap", version="Insane", pp=320.0, accuracy=99.1, rank="S", passed=True, played_at=now - timedelta(minutes=5)))
        await db_session.commit()

        body = await community.gather_server(db_session, viewer=1001, me=p_chat.id, now=now, chat_id=chat_id)
    assert body["chat"] == chat_id
    by_name = {p["name"]: p for p in body["people"]}
    assert by_name["ChatMember"]["outside"] is False
    assert by_name["ChatMember"]["you"] is True
    assert by_name["DossierOnly"]["outside"] is True
    assert len(body["live"]) == 1
    assert body["live"][0]["who"] == by_name["DossierOnly"]["id"]


def test_billing_tier_name_translates_between_ru_and_en():
    from services.render_farm.billing import tier_name

    pairs = [
        ("Сторонник", "Supporter"),
        ("Делегат", "Delegate"),
        ("Комиссар", "Commissar"),
        ("Советник", "Counselor"),
        ("Член Президиума", "Presidium Member"),
    ]
    for ru, en in pairs:
        assert tier_name(ru, "en") == en
        assert tier_name(en, "ru") == ru
        assert tier_name(ru, "ru") == ru
        assert tier_name(en, "en") == en
    assert tier_name("Custom Tier", "en") == "Custom Tier"
    assert tier_name("", "en") == ""


async def test_osu_only_player_id_matches_across_endpoints_and_oauth_fallback_accumulates_snapshots(factory, monkeypatch):
    from db.models.oauth_token import OAuthToken
    from services.refresh.prepared import PreparedProfile
    from tasks.profile_updater import ProfileUpdater

    now = datetime(2026, 12, 14, 12, 0, 0)

    class _FallbackApi:
        def __init__(self):
            self.calls = []

        async def get_user_data(self, osu_id, oauth_token=None):
            self.calls.append(("data", osu_id, oauth_token))
            if oauth_token:
                return None  # simulated 401 from revoked/stale OAuth token
            return {
                "id": osu_id,
                "username": "Mindee",
                "country_code": "RU",
                "pp": 5210,
                "global_rank": 105000,
                "country_rank": 4500,
                "accuracy": 97.45,
                "play_count": 6720,
                "play_time": 230 * 3600,
                "ranked_score": 10_000_000,
                "total_hits": 2_000_000,
                "total_score": 50_000_000,
                "is_supporter": False,
                "support_level": 0,
                "has_supported": False,
                "avatar_url": "https://a.ppy.sh/888",
                "cover_url": "",
                "level": 92,
                "join_date": "2020-01-01T00:00:00+00:00",
                "grade_counts": {"s": 10, "ss": 2},
                "team": None,
            }

        async def get_user_best_scores(self, osu_id, limit=100, oauth_token=None):
            self.calls.append(("best", osu_id, oauth_token))
            if oauth_token:
                raise ValueError("401 with oauth token")
            return []

        async def ranked_dates(self, beatmap_ids):
            return {}

    async with factory() as s:
        player = await players.signed_in(s, {
            "id": 888,
            "username": "Mindee",
            "country_code": "RU",
            "statistics": {
                "pp": 5086,
                "global_rank": 110368,
                "country_rank": 4634,
                "hit_accuracy": 97.26,
                "play_count": 6665,
                "play_time": 227 * 3600,
                "ranked_score": 9_500_000,
                "total_hits": 1_900_000,
                "total_score": 49_000_000,
            },
        })
        assert player is not None
        assert player.country_rank == 4634
        assert player.active_streak == 1
        s.add(OAuthToken(player_id=player.id, access_token_enc=b"stale"))
        # Add an older daily snapshot inside the same week to check weekly gained
        s.add(PlayerSnapshot(
            player_id=player.id,
            period_key="2026-12-10",
            captured_at=now - timedelta(days=4),
            player_pp=5000.0,
            global_rank=112000,
            country_rank=4700,
            accuracy=97.10,
            play_count=6600,
            play_time=225 * 3600,
            ranked_score=9_000_000,
            total_hits=1_850_000,
        ))
        await s.commit()
        pid = player.id

    import tasks.profile_updater as pu
    monkeypatch.setattr(pu, "AsyncSessionFactory", factory)

    async def _stale_token(_player):
        return "stale-oauth-token"

    import services.oauth.token_manager as tm
    monkeypatch.setattr(tm, "token_of", _stale_token)

    api = _FallbackApi()
    updater = ProfileUpdater(api)
    assert await updater.run_job(pid, "stats_only") == "updated"
    assert ("data", 888, "stale-oauth-token") in api.calls
    assert ("data", 888, None) in api.calls

    async with factory() as s:
        refreshed = await s.get(Player, pid)
        assert refreshed.player_pp == 5210
        assert refreshed.country_rank == 4500

        # players.one succeeds via authenticated_player() even with empty signed set,
        # and uses the same -player_id as gather_server so Dossier's cache accepts it.
        one_body = await players.one(s, pid, viewer=0, signed=(), now=now)
        assert one_body is not None
        assert one_body["id"] == -pid
        assert one_body["player"] == pid
        assert len(one_body["history"]) >= 2
        assert one_body["history"][0]["country_rank"] == 4700

        server_body = await community.gather_server(s, viewer=0, me=None, now=now)
        card = next(p for p in server_body["people"] if p["player"] == pid)
        assert card["id"] == -pid
        # 2026-12-14 is Monday, so this week's anchor is today's signed_in snapshot (5086 -> 5210 = +124 pp)
        assert card["gained"][0] == 124.0

        all_body = await players.everyone(s, viewer=0, now=now)
        listed = next(p for p in all_body["people"] if p["player"] == pid)
        assert listed["id"] == -pid and listed["app"] is True

    # Direct PreparedProfile.fetch fallback for best scores as well
    async with factory() as s:
        p = await s.get(Player, pid)
        p.last_api_update = None
        prepared = await PreparedProfile.fetch(api, p, "background_full", "stale-oauth-token", {}, set(), {"avatar": [], "cover": []})
        assert prepared.scores == []
        assert ("best", 888, None) in api.calls
