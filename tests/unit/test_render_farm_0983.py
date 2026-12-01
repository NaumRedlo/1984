import json
import lzma
import struct
from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest
from aiohttp import web
from aiohttp.test_utils import TestClient, TestServer

from bot.handlers import farm as farm_handler
from bot.handlers.profile.settings_menu import skin as skin_menu
from services.render_farm import http as farm_http
from services.render_farm import invites, orders, rivals, skins, verify
from services.render_farm.queue import RenderQueue, Serves, State
from services.render_farm.roster import Roster
from utils import osr

pytestmark = pytest.mark.usefixtures("spare_database")

TOKEN = "s3cret"
HASH_A = "a" * 32
HASH_B = "b" * 32
HASH_C = "c" * 32
HASH_D = "d" * 32


def _uleb_str(words: str) -> bytes:
    raw = words.encode()
    return b"\x0b" + bytes([len(raw)]) + raw


def make_osr(
    duration_ms: int,
    *,
    mods: int = 0,
    beatmap: str = HASH_A,
    lazer_mods: list[dict] | None = None,
) -> bytes:
    frames_text = f"0|256|192|0,{duration_ms}|256|192|0,-12345|0|0|12345,"
    compressed = lzma.compress(frames_text.encode("utf-8"), format=lzma.FORMAT_ALONE)
    body = (
        struct.pack("<B", 0)
        + struct.pack("<i", 20260924)
        + _uleb_str(beatmap)
        + _uleb_str("NaumRedlo")
        + _uleb_str("f" * 32)
        + struct.pack("<6H", 500, 5, 0, 100, 2, 0)
        + struct.pack("<i", 1_000_000)
        + struct.pack("<H", 500)
        + b"\x01"
        + struct.pack("<i", mods)
        + _uleb_str("")
        + struct.pack("<q", 639_000_000_000_000_000)
        + struct.pack("<i", len(compressed))
        + compressed
        + struct.pack("<q", 0)
    )
    if lazer_mods is not None:
        info_blob = lzma.compress(json.dumps({"mods": lazer_mods}).encode("utf-8"), format=lzma.FORMAT_ALONE)
        body += struct.pack("<i", len(info_blob)) + info_blob
    return body


def make_mp4(duration_s: float, *, version: int = 0, timescale: int = 1000) -> bytes:
    ftyp = struct.pack(">I4s4sI", 16, b"ftyp", b"isom", 0)
    if version == 0:
        mvhd_body = struct.pack(">B3sIIII", 0, b"\x00\x00\x00", 0, 0, timescale, int(round(duration_s * timescale)))
    else:
        mvhd_body = struct.pack(">B3sQQIQ", 1, b"\x00\x00\x00", 0, 0, timescale, int(round(duration_s * timescale)))
    mvhd = struct.pack(">I4s", 8 + len(mvhd_body), b"mvhd") + mvhd_body
    moov = struct.pack(">I4s", 8 + len(mvhd), b"moov") + mvhd
    mdat = struct.pack(">I4s", 16, b"mdat") + b"\x00" * 8
    return ftyp + mdat + moov


def test_sts_hud_switches_and_board_off_persist_and_apply_to_orders(tmp_path, monkeypatch):
    monkeypatch.setattr(skins, "folder", lambda: str(tmp_path))
    assert skins.hud_for(42) == {"pp_counter": True, "strain_graph": True}
    assert skins.board_for(42) == "global"

    assert skins.toggle_hud(42, "pp_counter") is False
    assert skins.toggle_hud(42, "strain_graph") is False
    skins.choose_board(42, "off")
    assert skins.hud_for(42) == {"pp_counter": False, "strain_graph": False}
    assert skins.board_for(42) == "off"
    assert skins.hud_for(99) == {"pp_counter": True, "strain_graph": True}

    built = orders.render_settings(None, 42)
    assert built["play"]["pp_counter"] is False
    assert built["play"]["strain_graph"] is False
    assert built["play"]["leaderboard"] is False

    default_built = orders.render_settings(None, 99)
    assert default_built["play"]["pp_counter"] is True
    assert default_built["play"]["strain_graph"] is True
    assert default_built["play"]["leaderboard"] is True


@pytest.mark.asyncio
async def test_rivals_are_skipped_when_leaderboard_is_off(tmp_path, monkeypatch):
    monkeypatch.setattr(skins, "folder", lambda: str(tmp_path))
    skins.choose_board(7, "off")
    api = SimpleNamespace(get_beatmap_scores=AsyncMock(return_value=[{"user": {"username": "mrekk"}, "legacy_total_score": 10}]))
    head = SimpleNamespace(mode=0, beatmap_md5=HASH_A)
    found = await rivals.rivals_for(api, {"id": 5}, head, 7, -100)
    assert found == []
    api.get_beatmap_scores.assert_not_awaited()


@pytest.mark.asyncio
async def test_sts_skin_menu_renders_and_toggles_hud_switches(tmp_path, monkeypatch):
    monkeypatch.setattr(skins, "folder", lambda: str(tmp_path))
    monkeypatch.setattr(skins, "chosen_name", AsyncMock(return_value=None))
    msg = SimpleNamespace(edit_text=AsyncMock())
    cb = SimpleNamespace(
        data="st:hud:pp_counter",
        from_user=SimpleNamespace(id=55),
        message=msg,
        answer=AsyncMock(),
    )
    await skin_menu.cb_hud(cb, lang="ru")
    assert skins.hud_for(55)["pp_counter"] is False
    markup = msg.edit_text.await_args.kwargs["reply_markup"]
    all_callbacks = [btn.callback_data for row in markup.inline_keyboard for btn in row]
    assert "st:board:off" in all_callbacks
    assert "st:hud:pp_counter" in all_callbacks
    assert "st:hud:strain_graph" in all_callbacks


@pytest.mark.asyncio
async def test_replay_file_requires_owner_confirmation_before_queuing(monkeypatch):
    farm_handler._pending.clear()
    take = AsyncMock()
    monkeypatch.setattr(orders, "take", take)
    monkeypatch.setattr(farm_handler, "get_language", AsyncMock(return_value="RU"))

    prompt = SimpleNamespace(delete=AsyncMock(), edit_text=AsyncMock(), edit_reply_markup=AsyncMock())
    original = SimpleNamespace(
        from_user=SimpleNamespace(id=10),
        document=SimpleNamespace(file_name="play.osr", file_size=500),
        chat=SimpleNamespace(id=-100, type="supergroup"),
        reply=AsyncMock(return_value=prompt),
        bot=object(),
    )
    await farm_handler.on_replay(original, osu_api_client="osu")
    take.assert_not_awaited()
    markup = original.reply.await_args.kwargs["reply_markup"]
    go_data = markup.inline_keyboard[0][0].callback_data
    no_data = markup.inline_keyboard[0][1].callback_data
    assert go_data.startswith("farm:go:") and no_data.startswith("farm:no:")

    # Stranger cannot confirm or cancel another player's replay.
    stranger = SimpleNamespace(
        data=go_data,
        from_user=SimpleNamespace(id=999),
        message=prompt,
        bot=original.bot,
        answer=AsyncMock(),
    )
    await farm_handler.on_replay_confirm(stranger, osu_api_client="osu")
    take.assert_not_awaited()
    assert stranger.answer.await_args.kwargs["show_alert"] is True

    # Owner confirming starts orders.take with original message.
    owner_go = SimpleNamespace(
        data=go_data,
        from_user=SimpleNamespace(id=10),
        message=prompt,
        bot=original.bot,
        answer=AsyncMock(),
    )
    await farm_handler.on_replay_confirm(owner_go, osu_api_client="osu")
    prompt.delete.assert_awaited_once()
    take.assert_awaited_once_with(original.bot, original, "ru", "osu")

    # Clicking again says confirmation expired.
    again = SimpleNamespace(
        data=go_data,
        from_user=SimpleNamespace(id=10),
        message=prompt,
        bot=original.bot,
        answer=AsyncMock(),
    )
    await farm_handler.on_replay_confirm(again, osu_api_client="osu")
    assert again.answer.await_args.kwargs["show_alert"] is True


@pytest.mark.asyncio
async def test_replay_file_cancel_button_discards_without_queuing(monkeypatch):
    farm_handler._pending.clear()
    take = AsyncMock()
    monkeypatch.setattr(orders, "take", take)
    monkeypatch.setattr(farm_handler, "get_language", AsyncMock(return_value="EN"))

    prompt = SimpleNamespace(delete=AsyncMock(), edit_text=AsyncMock(), edit_reply_markup=AsyncMock())
    original = SimpleNamespace(
        from_user=SimpleNamespace(id=10),
        document=SimpleNamespace(file_name="wrong.osr", file_size=500),
        chat=SimpleNamespace(id=-100, type="supergroup"),
        reply=AsyncMock(return_value=prompt),
        bot=object(),
    )
    await farm_handler.on_replay(original)
    no_data = original.reply.await_args.kwargs["reply_markup"].inline_keyboard[0][1].callback_data
    owner_no = SimpleNamespace(
        data=no_data,
        from_user=SimpleNamespace(id=10),
        message=prompt,
        bot=original.bot,
        answer=AsyncMock(),
    )
    await farm_handler.on_replay_confirm(owner_no)
    prompt.delete.assert_awaited_once()
    take.assert_not_awaited()


@pytest.mark.asyncio
async def test_upcoming_respects_chat_isolation_and_rides_in_hello_farm_claim(monkeypatch):
    monkeypatch.setattr(farm_http, "RENDER_WORKER_TOKEN", TOKEN)
    line = RenderQueue()
    who = Roster()
    await line.offer("1.osr", "One", beatmap_md5=HASH_A, beatmapset_id=101, requester=1, chat_id=-10)
    await line.offer("2.osr", "Two", beatmap_md5=HASH_B, beatmapset_id=102, requester=2, chat_id=-10)
    await line.offer("3.osr", "SecretChat", beatmap_md5=HASH_C, beatmapset_id=103, requester=3, chat_id=-20)
    await line.offer("4.osr", "Four", beatmap_md5=HASH_D, beatmapset_id=104, requester=1, chat_id=-10)

    # Personal worker in chat -10 must never see chat -20's map.
    scoped = await line.upcoming_for(only_for=Serves(telegram_id=1, chats=frozenset({-10})))
    assert [m["beatmap_md5"] for m in scoped] == [HASH_A, HASH_B, HASH_D]

    app = web.Application()
    app.add_routes(farm_http.make_routes(line, who))
    served = TestClient(TestServer(app))
    await served.start_server()
    headers = {"Authorization": f"Bearer {TOKEN}", "X-Render-Worker": "MacBook"}
    try:
        hello = await (await served.get("/render/hello", headers=headers)).json()
        assert [m["beatmap_md5"] for m in hello["upcoming"]] == [HASH_A, HASH_B, HASH_C]

        farm_resp = await (await served.get("/render/farm", headers=headers)).json()
        assert [m["beatmap_md5"] for m in farm_resp["upcoming"]] == [HASH_A, HASH_B, HASH_C]

        claimed = await (await served.post("/render/claim", json={"take": True}, headers=headers)).json()
        assert claimed["beatmap_md5"] == HASH_A
        assert [m["beatmap_md5"] for m in claimed["upcoming"]] == [HASH_B, HASH_C, HASH_D]
    finally:
        await served.close()


@pytest.mark.asyncio
async def test_polishing_stage_has_its_own_status_message(monkeypatch):
    line = RenderQueue()
    who = Roster()
    monkeypatch.setattr(orders, "queue", line)
    monkeypatch.setattr(orders, "roster", who)
    job = await line.offer("a.osr", "Player — Song", beatmap_md5=HASH_A)
    await line.claim("w1", "MacBook")
    await line.heartbeat(job.id, "w1", {"stage": "polishing"})
    assert "Обработка звука" in await orders.status_of(job, "ru")
    assert "Normalising audio" in await orders.status_of(job, "en")


def test_osr_real_duration_adjusts_for_legacy_and_lazer_speed_mods():
    assert osr.real_duration_seconds(make_osr(120_000)) == pytest.approx(120.0)
    assert osr.real_duration_seconds(make_osr(120_000, mods=1 << 6)) == pytest.approx(80.0)  # DT
    assert osr.real_duration_seconds(make_osr(120_000, mods=1 << 8)) == pytest.approx(160.0)  # HT
    lazer = make_osr(125_000, lazer_mods=[{"acronym": "DT", "settings": {"speed_change": 1.25}}])
    assert osr.real_duration_seconds(lazer) == pytest.approx(100.0)


def test_mp4_duration_reads_v0_and_v1_mvhd_boxes(tmp_path):
    v0 = tmp_path / "v0.mp4"
    v0.write_bytes(make_mp4(123.5, version=0))
    assert verify.mp4_duration_seconds(str(v0)) == pytest.approx(123.5, abs=0.01)

    v1 = tmp_path / "v1.mp4"
    v1.write_bytes(make_mp4(245.25, version=1))
    assert verify.mp4_duration_seconds(str(v1)) == pytest.approx(245.25, abs=0.01)


@pytest.mark.asyncio
async def test_server_rejects_broken_or_mismatched_duration_videos_s1(monkeypatch, tmp_path):
    monkeypatch.setattr(farm_http, "RENDER_WORKER_TOKEN", TOKEN)
    replay = tmp_path / "real.osr"
    replay.write_bytes(make_osr(120_000))
    line = RenderQueue()
    who = Roster()
    job = await line.offer(str(replay), "Player — Real Map", beatmap_md5=HASH_A, requester=1, chat_id=-5)
    app = web.Application()
    app.add_routes(farm_http.make_routes(line, who))
    served = TestClient(TestServer(app))
    await served.start_server()
    headers = {"Authorization": f"Bearer {TOKEN}", "X-Render-Worker": "MacBook"}
    try:
        # 1. Non-MP4 payload is rejected with 400 and handed back.
        assert (await served.post("/render/claim", json={}, headers=headers)).status == 200
        bad = await served.post(f"/render/job/{job.id}/result", data=b"not an mp4 at all", headers=headers)
        assert bad.status == 400
        assert job.state is State.WAITING and job.attempts == 1

        # 2. Way-too-short MP4 (10s for 120s replay) is rejected with 422 and handed back.
        assert (await served.post("/render/claim", json={}, headers=headers)).status == 200
        short = await served.post(
            f"/render/job/{job.id}/result",
            data=make_mp4(10.0),
            headers={**headers, "X-Render-Meta": '{"duration": 120}'},
        )
        assert short.status == 422
        assert job.state is State.WAITING and job.attempts == 2

        # 3. Valid 122s MP4 succeeds and records the real probed duration (not spoofed meta).
        assert (await served.post("/render/claim", json={}, headers=headers)).status == 200
        ok = await served.post(
            f"/render/job/{job.id}/result",
            data=make_mp4(122.0),
            headers={**headers, "X-Render-Meta": '{"duration": 999}'},
        )
        assert ok.status == 200
        assert job.settled.is_set()
        assert job.payload["meta"]["duration"] == 122
    finally:
        await served.close()
