import asyncio
import struct
import shutil
from datetime import datetime, timezone
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import AsyncMock
from contextlib import asynccontextmanager

import pytest
import pytest_asyncio
from aiohttp import web
from aiohttp.test_utils import TestClient, TestServer
from aiogram import types
from aiogram.methods import SendVideo
from sqlalchemy.ext.asyncio import async_sessionmaker, create_async_engine

import db.models
from db.database import Base
from db.models.player import Player
from services.render_farm import http as farm_http
from services.render_farm import invites, orders, skins
from services.render_farm.queue import MAX_ATTEMPTS, RenderQueue, Serves, State
from services.render_farm.roster import Roster
from services.render_farm.telegram import Absent
from utils.osr import header

pytestmark = pytest.mark.usefixtures("spare_database")

TOKEN = "s3cret"
HASH = "0123456789abcdef0123456789abcdef"

def _string(words: str) -> bytes:
    raw = words.encode()
    return b"\x0b" + bytes([len(raw)]) + raw

def an_osr(mode: int = 0, player: str = "NaumRedlo", beatmap: str = HASH) -> bytes:
    return (
        struct.pack("<B", mode) + struct.pack("<i", 20260924)
        + _string(beatmap) + _string(player) + _string("f" * 32)
        + struct.pack("<6H", 1695, 9, 0, 120, 4, 0)
        + struct.pack("<i", 12345678) + struct.pack("<H", 1705) + b"\x01" + struct.pack("<i", 72)
        + b"the rest of the replay"
    )

def test_a_replay_header_names_its_map_player_and_mode():
    head = header(an_osr())
    assert head.mode == 0
    assert head.beatmap_md5 == HASH
    assert head.player == "NaumRedlo"
    assert (head.count300, head.count100, head.misses) == (1695, 9, 0)
    assert head.combo == 1705 and head.perfect and head.mods == 72

def test_what_is_not_a_replay_is_refused():
    assert header(b"not a replay at all") is None
    assert header(an_osr(beatmap="nope")) is None
    assert header(b"") is None

async def test_the_oldest_waiting_job_is_claimed_first_and_held_by_its_worker():
    line = RenderQueue()
    first = await line.offer("a.osr", "first", beatmap_md5=HASH, requester=1, now=0.0)
    second = await line.offer("b.osr", "second", beatmap_md5=HASH, requester=2, now=1.0)
    assert await line.ahead_of(second, now=1.5) == 1
    taken = await line.claim("w1", "MacBook", now=2.0)
    assert taken is first and taken.state is State.CLAIMED and taken.worker_name == "MacBook"
    assert await line.ahead_of(second, now=2.5) == 0
    assert not await line.heartbeat(first.id, "w2", now=3.0)
    assert await line.heartbeat(first.id, "w1", {"done": 10, "total": 100}, now=3.0)
    assert first.progress == {"done": 10, "total": 100}

async def test_a_quiet_worker_loses_its_job_and_it_goes_back_in_line():
    line = RenderQueue()
    job = await line.offer("a.osr", "t", beatmap_md5=HASH, now=0.0)
    await line.claim("w1", now=0.0)
    await line.sweep(now=200.0)
    assert job.state is State.WAITING and job.attempts == 1 and job.worker is None

async def test_a_job_handed_back_too_often_is_withdrawn():
    line = RenderQueue()
    job = await line.offer("a.osr", "t", beatmap_md5=HASH, now=0.0)
    for _ in range(MAX_ATTEMPTS):
        await line.claim("w1", now=1.0)
        await line.give_back(job.id, "w1", "the map is nowhere")
    assert job.withdrawn and job.settled.is_set() and job.reason == "the map is nowhere"
    assert await line.get(job.id) is None

async def test_a_finished_job_carries_its_video_and_leaves_the_queue():
    line = RenderQueue()
    job = await line.offer("a.osr", "t", beatmap_md5=HASH, requester=7, now=0.0)
    assert await line.open_for(7) == 1
    await line.claim("w1", now=1.0)
    assert await line.finish(job.id, "w1", {"path": "/tmp/v.mp4"})
    assert job.settled.is_set() and job.payload == {"path": "/tmp/v.mp4"}
    assert await line.open_for(7) == 0

def test_the_title_names_the_player_and_the_map():
    head = header(an_osr())
    beatmap = {"version": "Grace", "beatmapset_id": 39804, "beatmapset": {"artist": "yaseta", "title": "Bluenation"}}
    assert orders.title_of(head, beatmap) == ("NaumRedlo — yaseta - Bluenation [Grace]", 39804)
    assert orders.title_of(head, None) == ("NaumRedlo", None)

@pytest.mark.asyncio
@pytest.mark.parametrize("account", ["none", "bot", "legacy", "app", "revoked"])
async def test_replays_use_telegram_unless_the_sender_has_an_authorised_app(account, monkeypatch, tmp_path):
    engine = create_async_engine("sqlite+aiosqlite:///:memory:")
    async with engine.begin() as connection:
        await connection.run_sync(Base.metadata.create_all)
    factory = async_sessionmaker(engine, expire_on_commit=False)
    if account != "none":
        async with factory() as session:
            player = Player(osu_user_id=700, telegram_id=7, osu_username="NaumRedlo")
            session.add(player)
            await session.commit()
        if account in ("legacy", "app", "revoked"):
            owner = invites.Owner(7, "NaumRedlo") if account == "legacy" else invites.Owner(0, "NaumRedlo", player.id)
            invites.remember("sender-app", owner)
            if account == "revoked":
                invites.forget(invites.digest("sender-app"))
    invites.remember("another-app", invites.Owner(99, "Other", 999))
    line = RenderQueue()
    follow = AsyncMock()
    monkeypatch.setattr(orders, "AsyncSessionFactory", factory)
    monkeypatch.setattr(orders, "queue", line)
    monkeypatch.setattr(orders, "follow", follow)
    monkeypatch.setattr(orders.tempfile, "mkdtemp", lambda **kwargs: str(tmp_path))
    skin = {"name": "Personal", "hash": "ab" * 32, "path": "/skin.osk"}
    monkeypatch.setattr(skins, "chosen_for", AsyncMock(return_value=skin))
    async def download(document, destination):
        Path(destination).write_bytes(an_osr())
    bot = SimpleNamespace(download=download)
    status = SimpleNamespace(text="queued")
    message = SimpleNamespace(document=SimpleNamespace(file_size=100), from_user=SimpleNamespace(id=7),
                              chat=SimpleNamespace(id=-10055, type="supergroup"), reply=AsyncMock(return_value=status))
    try:
        await orders.take(bot, message, "ru")
        await asyncio.sleep(0)
        job, = await line.waiting()
        assert job.in_app is (account in ("legacy", "app"))
        assert (job.requester, job.chat_id, job.skin) == (7, -10055, skin)
        assert Path(job.replay_path).read_bytes() == an_osr()
        follow.assert_awaited_once_with(bot, job, message, status, "ru", str(tmp_path))
    finally:
        invites.forget(invites.digest("sender-app"))
        invites.forget(invites.digest("another-app"))
        await engine.dispose()

@pytest.mark.asyncio
async def test_telegram_video_replies_to_the_original_message_in_the_original_topic(tmp_path):
    bot = AsyncMock()
    asked = types.Message(message_id=81, date=datetime.now(timezone.utc),
                          chat=types.Chat(id=-10055, type="supergroup"),
                          message_thread_id=17, is_topic_message=True).as_(bot)
    status = SimpleNamespace(delete=AsyncMock(), edit_text=AsyncMock())
    path = tmp_path / "video.mp4"
    path.write_bytes(VIDEO)
    job = await RenderQueue().offer("replay.osr", "My play", beatmap_md5=HASH, requester=7, chat_id=-10055)
    job.payload = {"path": str(path), "meta": {"duration": 95}}
    await orders.deliver(bot, job, asked, status, "ru")
    sent = bot.await_args.args[0]
    assert isinstance(sent, SendVideo)
    assert (sent.chat_id, sent.message_thread_id, sent.reply_parameters.message_id) == (-10055, 17, 81)
    assert sent.duration == 95
    status.delete.assert_awaited_once()
    status.edit_text.assert_not_awaited()
    assert not path.exists()

@pytest.mark.asyncio
async def test_a_video_kept_in_the_app_is_also_sent_to_the_chat(tmp_path, monkeypatch):
    monkeypatch.setattr(orders.app_storage, "APP_VIDEOS_DIR", str(tmp_path))
    bot = AsyncMock()
    asked = types.Message(message_id=81, date=datetime.now(timezone.utc), chat=types.Chat(id=7, type="private")).as_(bot)
    status = SimpleNamespace(delete=AsyncMock(), edit_text=AsyncMock())
    kept = tmp_path / "42.mp4"
    kept.write_bytes(VIDEO)
    job = await RenderQueue().offer("replay.osr", "My play", beatmap_md5=HASH, requester=7, chat_id=7, in_app=True, ruleset=3)
    job.payload = {"bytes": len(VIDEO), "video": 42}
    await orders.deliver(bot, job, asked, status, "ru")
    sent = bot.await_args.args[0]
    assert isinstance(sent, SendVideo)
    assert "Dossier" in sent.caption and "osu!mania" in sent.caption
    status.delete.assert_awaited_once()
    assert kept.exists()

async def test_a_skin_on_the_server_is_described_by_its_hash(tmp_path, monkeypatch):
    monkeypatch.setattr(skins.settings, "RENDER_SKINS_DIR", str(tmp_path))
    (tmp_path / "Rafis.osk").write_bytes(b"a skin")
    (tmp_path / "notes.txt").write_text("ignored")
    assert skins.available() == ["Rafis"]
    found = skins.described("Rafis")
    assert found["name"] == "Rafis" and found["size"] == 6 and len(found["hash"]) == 64
    assert skins.described("Missing") is None
    assert skins.described(None) is None

REPLAY = an_osr() * 4
VIDEO = b"\x00\x00\x00\x18ftypmp42 a small video"

@pytest_asyncio.fixture
async def farm(monkeypatch, tmp_path):
    monkeypatch.setattr(farm_http, "RENDER_WORKER_TOKEN", TOKEN)
    replay = tmp_path / "replay.osr"
    replay.write_bytes(REPLAY)
    skin = tmp_path / "Rafis.osk"
    skin.write_bytes(b"skin bytes")
    line = RenderQueue()
    who = Roster()
    job = await line.offer(str(replay), "NaumRedlo — yaseta - Bluenation [Grace]", beatmap_md5=HASH, beatmapset_id=39804,
                     skin={"name": "Rafis", "hash": "ab" * 32, "size": 10, "path": str(skin)}, requester=1, chat_id=-5)
    app = web.Application()
    app.add_routes(farm_http.make_routes(line, who))
    served = TestClient(TestServer(app))
    await served.start_server()
    yield served, line, who, job
    await served.close()

def _as(name: str) -> dict:
    return {"Authorization": f"Bearer {TOKEN}", "X-Render-Worker": name}

@pytest.mark.asyncio
async def test_a_job_goes_to_a_worker_and_its_video_comes_back(farm):
    client, line, who, job = farm
    taken = await client.post("/render/claim", json={"build": "0.89.4", "take": True}, headers=_as("MacBook"))
    assert taken.status == 200
    handed = await taken.json()
    assert handed["id"] == job.id and handed["beatmap_md5"] == HASH and handed["beatmapset_id"] == 39804
    assert handed["settings"]["width"] == 1920 and handed["settings"]["height"] == 1080 and handed["settings"]["fps"] == 60
    assert handed["skin"]["name"] == "Rafis" and "path" not in handed["skin"]
    got = await client.get(f"/render/job/{job.id}/replay", headers=_as("MacBook"))
    assert await got.read() == REPLAY
    skin = await client.get(f"/render/job/{job.id}/skin", headers=_as("MacBook"))
    assert await skin.read() == b"skin bytes"
    beat = await client.post(f"/render/job/{job.id}/heartbeat", json={"progress": {"stage": "drawing", "done": 50, "total": 100}}, headers=_as("MacBook"))
    assert (await beat.json())["yours"]
    listed = await (await client.get("/render/farm", headers=_as("MacBook"))).json()
    assert listed["workers"][0]["state"] == "rendering" and listed["workers"][0]["mine"]
    sent = await client.post(f"/render/job/{job.id}/result", data=VIDEO, headers={**_as("MacBook"), "X-Render-Meta": '{"duration": 320}'})
    assert sent.status == 200
    assert job.settled.is_set() and job.payload["meta"]["duration"] == 320
    with open(job.payload["path"], "rb") as video:
        assert video.read() == VIDEO
    assert who.here()[0].delivered == 1

@pytest.mark.asyncio
async def test_another_worker_cannot_touch_a_job_it_did_not_take(farm):
    client, line, who, job = farm
    await client.post("/render/claim", json={}, headers=_as("MacBook"))
    other = await client.get(f"/render/job/{job.id}/replay", headers=_as("PC"))
    assert other.status == 409
    stolen = await client.post(f"/render/job/{job.id}/result", data=VIDEO, headers=_as("PC"))
    assert stolen.status == 409

@pytest.mark.asyncio
async def test_a_resting_worker_is_given_nothing(farm):
    client, line, who, job = farm
    rest = await client.post("/render/claim", json={"take": False}, headers=_as("MacBook"))
    assert rest.status == 204
    assert job.state is State.WAITING
    listed = await (await client.get("/render/farm", headers=_as("MacBook"))).json()
    assert listed["waiting"] == 1 and listed["workers"][0]["state"] == "resting"

@pytest.mark.asyncio
async def test_a_job_handed_back_waits_for_the_next_worker(farm):
    client, line, who, job = farm
    await client.post("/render/claim", json={}, headers=_as("MacBook"))
    back = await client.post(f"/render/job/{job.id}/give-back", json={"reason": "no ffmpeg"}, headers=_as("MacBook"))
    assert (await back.json())["ok"]
    assert job.state is State.WAITING and job.attempts == 1
    again = await client.post("/render/claim", json={}, headers=_as("PC"))
    assert (await again.json())["id"] == job.id

@pytest.mark.asyncio
async def test_a_stranger_gets_nothing(farm):
    client, line, who, job = farm
    refused = await client.post("/render/claim", json={}, headers={"Authorization": "Bearer nope", "X-Render-Worker": "x"})
    assert refused.status == 401

async def test_the_status_says_where_the_job_stands(monkeypatch):
    line = RenderQueue()
    who = Roster()
    monkeypatch.setattr(orders, "queue", line)
    monkeypatch.setattr(orders, "roster", who)
<<<<<<< upstream
    job = await line.offer("a.osr", "NaumRedlo — Bluenation", beatmap_md5=HASH)
    assert "подождёт" in await orders.status_of(job, "ru")
    who.hello("k", "MacBook")
    assert "впереди 0" in await orders.status_of(job, "ru")
    await line.claim("k", "MacBook")
    assert "Подготовка" in await orders.status_of(job, "ru")
    await line.heartbeat(job.id, "k", {"stage": "drawing", "done": 25, "total": 100, "seconds_left": 75})
    assert "25%" in await orders.status_of(job, "ru") and "1:15" in await orders.status_of(job, "ru")
=======
    job = line.offer("a.osr", "NaumRedlo — Bluenation", beatmap_md5=HASH)
    assert "подождёт" in await orders.status_of(job, "ru", None)
    who.hello("k", "MacBook")
    assert "впереди: 0" in await orders.status_of(job, "ru", None)
    line.claim("k", "MacBook")
    assert "готовит карту" in await orders.status_of(job, "ru", None)
    line.heartbeat(job.id, "k", {"stage": "drawing", "done": 25, "total": 100, "seconds_left": 75})
    assert "25%" in await orders.status_of(job, "ru", None) and "1:15" in await orders.status_of(job, "ru", None)
>>>>>>> changes


@pytest_asyncio.fixture
async def replay_sender(monkeypatch):
    @asynccontextmanager
    async def session():
        result = SimpleNamespace(scalar_one_or_none=lambda: None)
        yield SimpleNamespace(execute=AsyncMock(return_value=result))

    line = RenderQueue()
    paths = []

    async def download(document, destination):
        paths.append(destination)
        Path(destination).write_bytes(an_osr())

    monkeypatch.setattr(orders, "AsyncSessionFactory", session)
    monkeypatch.setattr(orders, "queue", line)
    monkeypatch.setattr(orders, "follow", AsyncMock())
    monkeypatch.setattr(orders.settings, "RENDER_ORDERS_EACH", 2)
    monkeypatch.setattr(skins, "chosen_for", AsyncMock(return_value=None))
    bot = SimpleNamespace(download=AsyncMock(side_effect=download))
    status = SimpleNamespace(text="queued")
    message = SimpleNamespace(document=SimpleNamespace(file_size=100), from_user=SimpleNamespace(id=777),
                              chat=SimpleNamespace(id=-10055, type="supergroup"), reply=AsyncMock(return_value=status))
    try:
        yield bot, message, line, paths
    finally:
        await asyncio.sleep(0)
        for path in paths:
            shutil.rmtree(Path(path).parent, ignore_errors=True)
        assert not orders._receiving


async def test_simultaneous_uploads_reserve_capacity_before_download(replay_sender):
    bot, message, line, paths = replay_sender
    started, release = asyncio.Event(), asyncio.Event()
    original = bot.download.side_effect

    async def download(document, destination):
        await original(document, destination)
        if len(paths) == 2:
            started.set()
        await release.wait()

    bot.download.side_effect = download
    first = asyncio.create_task(orders.take(bot, message, "ru"))
    second = asyncio.create_task(orders.take(bot, message, "ru"))
    await started.wait()
    try:
        await orders.take(bot, message, "ru")
        assert bot.download.await_count == 2
        assert orders._receiving[777] == 2
        assert "2" in message.reply.call_args.args[0]
    finally:
        release.set()
        await asyncio.gather(first, second)
    assert await line.open_for(777) == 2
    assert not orders._receiving


async def test_dm_upload_uses_selected_group_but_keeps_private_delivery(replay_sender, monkeypatch):
    from services.render_farm import members

    bot, message, line, paths = replay_sender
    bot.id = 1
    message.chat = SimpleNamespace(id=777, type="private")
    group = AsyncMock(side_effect=[None, -42])
    membership = AsyncMock(return_value=True)
    monkeypatch.setattr(orders, "get_dm_tenant", group)
    monkeypatch.setattr(members, "is_member", membership)

    await orders.take(bot, message, "ru")
    bot.download.assert_not_awaited()

    await orders.take(bot, message, "ru")
    job = line.waiting()[0]
    assert (job.worker_chat_id, job.chat_id) == (-42, 777)
    membership.assert_any_await(bot, -42, 1)
    membership.assert_any_await(bot, -42, 777)


@pytest.mark.parametrize("error", [OSError("failed"), asyncio.CancelledError()])
async def test_failed_download_frees_reservation_and_removes_temporary_file(replay_sender, error):
    bot, message, line, paths = replay_sender
    original = bot.download.side_effect

    async def broken(document, destination):
        await original(document, destination)
        raise error

    bot.download.side_effect = broken
    if isinstance(error, asyncio.CancelledError):
        with pytest.raises(asyncio.CancelledError):
            await orders.take(bot, message, "ru")
    else:
        await orders.take(bot, message, "ru")
    assert not orders._receiving and await line.open_for(777) == 0
    assert not Path(paths[0]).parent.exists()
    bot.download.side_effect = original
    await orders.take(bot, message, "ru")
    assert await line.open_for(777) == 1


async def test_failed_status_message_withdraws_job_and_cleans_up(replay_sender):
    bot, message, line, paths = replay_sender
    message.reply.side_effect = RuntimeError("Telegram unavailable")
    await orders.take(bot, message, "ru")
    from services import incidents
    noted, = await incidents.recent("farm")
    assert noted.stage == "order" and "Telegram unavailable" in noted.trace
    assert not orders._receiving and await line.open_for(777) == 0
    assert not Path(paths[0]).parent.exists()
    orders.follow.assert_not_awaited()


async def test_failure_after_download_frees_reservation_and_cleans_up(replay_sender, monkeypatch):
    bot, message, line, paths = replay_sender
    monkeypatch.setattr(skins, "chosen_for", AsyncMock(side_effect=RuntimeError("skin unavailable")))
    await orders.take(bot, message, "ru")
    from services import incidents
    noted, = await incidents.recent("farm")
    assert "skin unavailable" in noted.reason
    assert noted.code in message.reply.await_args.args[0]
    assert not orders._receiving and await line.open_for(777) == 0
    assert not Path(paths[0]).parent.exists()


async def test_a_mania_replay_waits_for_a_worker_that_draws_mania():
    from services.render_farm.queue import RenderQueue
    line = RenderQueue()
<<<<<<< upstream
    mania = await line.offer("mania.osr", "Keys", beatmap_md5="a" * 32, ruleset=3, now=1.0)
    osu = await line.offer("osu.osr", "Circles", beatmap_md5="b" * 32, now=2.0)
    assert await line.claim("old", now=3.0) is osu, "a worker that names no rulesets is given osu! only"
    assert await line.claim("old", now=3.0) is None
    assert await line.claim("new", now=3.0, rulesets=frozenset({0, 3})) is mania


def test_bot_renders_sound_at_four_fifths_of_the_old_level():
    from services.render_farm.queue import STANDARD

    assert round(10 ** ((STANDARD["loudness"] + 14.0) / 20.0), 2) == 0.79


async def test_the_maps_top_rides_with_the_job_in_classic_points():
    from services.render_farm.queue import RenderQueue, rivals_of

    scores = [
        {"user": {"username": "mrekk", "avatar_url": "https://a.ppy.sh/7562902"}, "legacy_total_score": 52_000_000, "total_score": 990_000,
         "accuracy": 0.9912, "mods": [{"acronym": "HD"}, {"acronym": "CL"}]},
        {"user": {"username": "lazer"}, "classic_total_score": 0, "total_score": 870_000, "accuracy": 0.97, "mods": []},
        {"user": {}, "total_score": 5},
        "noise",
    ]
    rivals = rivals_of(scores)
    assert rivals == [
        {"name": "mrekk", "score": 52_000_000, "stable": 52_000_000, "standard": 990_000, "accuracy": 99.12, "mods": "HD", "avatar": "https://a.ppy.sh/7562902"},
        {"name": "lazer", "score": 870_000, "stable": None, "standard": 870_000, "accuracy": 97.0, "mods": "", "avatar": ""},
    ]
    job = await RenderQueue().offer("a.osr", "t", beatmap_md5="a" * 32, leaderboard=rivals)
    assert job.handed()["leaderboard"] == rivals
    assert (await RenderQueue().offer("a.osr", "t", beatmap_md5="a" * 32)).handed()["leaderboard"] == []


def test_the_chat_board_turns_into_rivals_and_the_choice_is_kept_per_player(tmp_path, monkeypatch):
    from services.render_farm import skins
    from services.render_farm.queue import STANDARD, chat_rivals_of

    rows = [{"name": "kotofey", "score": 4_100_000, "standard": 4_100_000, "accuracy": 98.61, "mods": ["HD", "DT"], "avatar": "https://evil.example/x"},
            {"name": "", "score": 5}, {"name": "zero", "score": 0}]
    assert chat_rivals_of(rows) == [{"name": "kotofey", "score": 4_100_000, "standard": 4_100_000, "accuracy": 98.61, "mods": "HDDT", "avatar": ""}]
    monkeypatch.setattr(skins, "folder", lambda: str(tmp_path))
    assert skins.board_for(7) == "global"
    skins.choose_board(7, "chat")
    assert skins.board_for(7) == "chat" and skins.board_for(8) == "global"
    assert STANDARD["play"] == {"map_sounds": False, "storyboard": True, "map_video": True,
                                "pp_counter": True, "strain_graph": True}


def test_a_chat_without_plays_of_the_map_falls_back_to_the_global_top(monkeypatch):
    from types import SimpleNamespace

    from services.render_farm import maps, rivals, skins

    monkeypatch.setattr(skins, "board_for", lambda _: "chat")

    async def empty_board(*_args, **_kwargs):
        return {"rows": []}

    class Session:
        async def __aenter__(self):
            return self

        async def __aexit__(self, *_):
            return False

    async def same_chat(_telegram_id, chat_id):
        return chat_id

    monkeypatch.setattr(maps, "board", empty_board)
    monkeypatch.setattr(rivals, "board_chat", same_chat)
    monkeypatch.setattr(rivals, "AsyncSessionFactory", lambda: Session())
    api = SimpleNamespace(get_beatmap_scores=AsyncMock(return_value=[
        {"user": {"username": "mrekk"}, "legacy_total_score": 9, "accuracy": 1.0, "mods": []}]))
    head = SimpleNamespace(mode=0, beatmap_md5="a" * 32)
    rivals = asyncio.run(rivals.rivals_for(api, {"id": 5}, head, 7, -100))
    assert [rival["name"] for rival in rivals] == ["mrekk"]


def test_a_chat_leaderboard_comes_from_the_pinned_chat_only_while_the_player_is_in_it(monkeypatch):
    from sqlalchemy.ext.asyncio import async_sessionmaker, create_async_engine

    import db.models
    from db.database import Base
    from db.models.chat_member import ChatMember
    from db.models.player import Player
    from db.models.user import User
    from services.render_farm import rivals
    from sqlalchemy import select

    async def go():
        engine = create_async_engine("sqlite+aiosqlite:///:memory:")
        async with engine.begin() as connection:
            await connection.run_sync(Base.metadata.create_all)
        made = async_sessionmaker(engine, expire_on_commit=False)
        monkeypatch.setattr(rivals, "AsyncSessionFactory", made)
        async with made() as session:
            session.add(Player(id=1, osu_user_id=11, osu_username="a", telegram_id=7, pinned_chat_id=-500))
            session.add(Player(id=2, osu_user_id=12, osu_username="b", telegram_id=8, pinned_chat_id=-500))
            session.add(User(id=1, chat_id=-500, telegram_id=7, osu_user_id=11, osu_username="a"))
            await session.commit()
            assert await session.scalar(select(ChatMember.player_id).where(ChatMember.chat_id == -500)) == 1
        found = [await rivals.board_chat(7, 42), await rivals.board_chat(7, -100), await rivals.board_chat(8, -100), await rivals.board_chat(0, -100)]
        await engine.dispose()
        return found

    assert asyncio.run(go()) == [-500, -500, -100, -100]


def test_a_slow_refresh_of_chat_scores_holds_a_render_back_only_briefly(monkeypatch):
    from services.render_farm import rivals

    finished = []

    async def slow(_api, _beatmap, _chat):
        await asyncio.sleep(0.3)
        finished.append(True)

    monkeypatch.setattr(rivals, "_sync_scores", slow)

    async def go():
        started = asyncio.get_running_loop().time()
        await rivals._fresh_scores(object(), 5, -100, wait=0.05)
        waited = asyncio.get_running_loop().time() - started
        again = rivals._refreshing.get((5, -100))
        await asyncio.sleep(0.4)
        return waited, again, finished

    waited, again, done = asyncio.run(go())
    assert waited < 0.2 and again is not None and done == [True]
    assert (5, -100) not in rivals._refreshing


@pytest.mark.asyncio
async def test_a_waiting_worker_gets_a_new_job_as_soon_as_it_is_offered(farm, tmp_path):
    client, line, who, job = farm
    first = await client.post("/render/claim", json={"take": True, "wait": 5}, headers=_as("MacBook"))
    assert (await first.json())["id"] == job.id
    loop = asyncio.get_running_loop()
    started = loop.time()
    empty = await client.post("/render/claim", json={"take": True, "wait": 0.2}, headers=_as("PC"))
    assert empty.status == 204 and loop.time() - started >= 0.2
    plain = await client.post("/render/claim", json={"take": True}, headers=_as("PC"))
    assert plain.status == 204
    asked = asyncio.ensure_future(client.post("/render/claim", json={"take": True, "wait": 5}, headers=_as("PC")))
    await asyncio.sleep(0.1)
    replay = tmp_path / "second.osr"
    replay.write_bytes(REPLAY)
    second = await line.offer(str(replay), "second", beatmap_md5=HASH, requester=2, chat_id=-5)
    started = loop.time()
    taken = await asked
    assert (await taken.json())["id"] == second.id and loop.time() - started < 1.0


def test_the_house_skin_plays_the_maps_hitsounds_and_every_other_skin_its_own():
    from services.render_farm import orders
    from services.render_farm.queue import STANDARD

    assert orders.render_settings(None)["play"]["map_sounds"] is True
    assert orders.render_settings({"name": "1984"})["play"]["map_sounds"] is True
    picked = orders.render_settings({"name": "Rafis"})
    assert picked["play"]["map_sounds"] is False and picked["play"]["storyboard"] is True and picked["width"] == 1920
    assert STANDARD["play"]["map_sounds"] is False

async def test_a_worker_takes_its_owners_jobs_and_jobs_of_chats_its_owner_is_in():
    line = RenderQueue()
    group = await line.offer("a.osr", "group", beatmap_md5=HASH, requester=1, chat_id=-5, now=0.0)
    direct = await line.offer("b.osr", "direct", beatmap_md5=HASH, requester=1, chat_id=1, now=1.0)
    app_only = await line.offer("c.osr", "app", beatmap_md5=HASH, requester=0, requester_player=31, now=2.0)
    other_app = await line.offer("d.osr", "other app", beatmap_md5=HASH, requester=0, requester_player=32, now=3.0)
    assert await line.claim("nobody", only_for=Serves(-1), now=4.0) is None
    assert await line.claim("outsider", only_for=Serves(2, None, frozenset({-9})), now=4.0) is None
    assert await line.claim("unlinked", only_for=Serves(0, None), now=4.0) is None
    assert await line.claim("member", only_for=Serves(2, None, frozenset({-5})), now=4.0) is group
    assert await line.claim("member", only_for=Serves(2, None, frozenset({-5})), now=4.0) is None
    assert await line.claim("player", only_for=Serves(0, 31), now=4.0) is app_only
    assert await line.claim("sender", only_for=Serves(1, 7), now=4.0) is direct
    assert await line.claim("shared token", now=4.0) is other_app

@pytest.mark.asyncio
async def test_a_paired_device_renders_for_its_owners_chats_and_no_others(farm, monkeypatch):
    client, line, who, job = farm
    invites.remember("member-app", invites.Owner(77, "Member", 5))
    invites.remember("outsider-app", invites.Owner(88, "Outsider", 6))
    asked = []

    class Rosters(Absent):
        async def is_member(self, chat_id, telegram_id):
            asked.append((chat_id, telegram_id))
            return (chat_id, telegram_id) == (-5, 77)

    monkeypatch.setattr(farm_http, "_telegram", Rosters())
    try:
        outsider = {"Authorization": "Bearer outsider-app", "X-Render-Worker": "Laptop"}
        assert (await client.post("/render/claim", json={}, headers=outsider)).status == 204
        assert job.state is State.WAITING and (-5, 88) in asked
        own = await line.offer("own.osr", "own", beatmap_md5=HASH, requester=88, chat_id=88)
        taken = await client.post("/render/claim", json={}, headers=outsider)
        assert taken.status == 200 and (await taken.json())["id"] == own.id
        member = {"Authorization": "Bearer member-app", "X-Render-Worker": "Tower"}
        given = await client.post("/render/claim", json={}, headers=member)
        assert given.status == 200 and (await given.json())["id"] == job.id
    finally:
        invites.forget(invites.digest("member-app"))
        invites.forget(invites.digest("outsider-app"))
=======
    mania = line.offer("mania.osr", "Keys", beatmap_md5="a" * 32, ruleset=3, now=1.0)
    osu = line.offer("osu.osr", "Circles", beatmap_md5="b" * 32, now=2.0)
    assert line.claim("old", now=3.0) is osu, "a worker that names no rulesets is given osu! only"
    assert line.claim("old", now=3.0) is None
    assert line.claim("new", now=3.0, rulesets=frozenset({0, 3})) is mania


def test_private_replay_is_reserved_for_workers_from_selected_group():
    line = RenderQueue()
    private = line.offer("dm.osr", "Private", beatmap_md5=HASH, chat_id=777, worker_chat_id=-42, now=1)
    public = line.offer("group.osr", "Public", beatmap_md5=HASH, chat_id=-42, now=2)

    assert line.claim("worker-other", now=3, worker_chats=frozenset({-43})) is public
    assert line.claim("anonymous", now=3) is None
    assert line.claim("worker-in-group", now=3, worker_chats=frozenset({-42})) is private
    assert private.chat_id == 777


async def test_claim_checks_telegram_membership_for_private_replays(monkeypatch):
    from services.render_farm import members

    queue = RenderQueue()
    private = queue.offer("dm.osr", "Private", beatmap_md5=HASH, chat_id=777, worker_chat_id=-42)
    invites.remember("outside", invites.Owner(100, "Outside"))
    invites.remember("inside", invites.Owner(200, "Inside"))
    check = AsyncMock(side_effect=lambda bot, chat, user: chat == -42 and user == 200)
    monkeypatch.setattr(members, "is_member", check)
    app = web.Application()
    app.add_routes(farm_http.make_routes(queue, Roster()))

    async with TestClient(TestServer(app)) as client:
        outside = await client.post("/render/claim", headers={
            "Authorization": "Bearer outside", "X-Render-Worker": "other",
        })
        assert outside.status == 204
        inside = await client.post("/render/claim", headers={
            "Authorization": "Bearer inside", "X-Render-Worker": "member",
        })
        assert inside.status == 200
        assert (await inside.json())["id"] == private.id
        assert check.await_count == 2
>>>>>>> changes
