from datetime import datetime

import pytest_asyncio
from sqlalchemy.ext.asyncio import async_sessionmaker, create_async_engine

from db.database import Base
import db.models
from db.models.user import User
from db.models.map_attempt import UserMapAttempt
from services.image.render.map_leaderboard import (
    _MLB_STRINGS, MapLeaderboardCardMixin,
)
from services.leaderboard.service import (
    LBM_ROWS_PER_PAGE, _map_average, _map_record_history, _map_titles,
)

CHAT = -1001
MAP = 4242

def row(name, *, pp=0.0, acc=0.0, combo=0, score=0, mods=""):
    return {"username": name, "pp": pp, "accuracy": acc, "combo": combo,
            "score": score, "mods": mods}

def test_each_title_names_whoever_actually_holds_it():
    rows = [
        row("Top", pp=400, acc=97.0, combo=1200, score=900_000),
        row("Sharp", pp=380, acc=99.5, combo=1100, score=850_000),
        row("Long", pp=370, acc=96.0, combo=1900, score=800_000),
        row("Heavy", pp=360, acc=95.0, combo=900, score=1_400_000),
    ]
    by_kind = {t["kind"]: t for t in _map_titles(rows, rank_by_score=False)}
    assert by_kind["best"]["who"] == "Top"
    assert by_kind["accuracy"]["who"] == "Sharp"
    assert by_kind["combo"]["who"] == "Long"
    assert by_kind["score"]["who"] == "Heavy"

def test_the_best_result_is_stated_in_the_currency_the_board_ranks_by():
    rows = [row("A", pp=0.0, score=1_200_000)]
    assert "PP" in _map_titles(rows, rank_by_score=False)[0]["value"]
    assert _map_titles(rows, rank_by_score=True)[0]["value"] == "1,200,000"

def test_the_hardest_mods_win_over_a_bigger_score():
    rows = [row("Plain", pp=500, mods=""), row("Brave", pp=100, mods="HDHR")]
    mods = [t for t in _map_titles(rows, rank_by_score=False) if t["kind"] == "mods"]
    assert mods and mods[0]["who"] == "Brave" and mods[0]["value"] == "HDHR"

def test_mods_written_with_commas_are_all_counted():
    rows = [row("Light", pp=500, mods="FL"), row("Double", pp=100, mods="CL,HD,DT"), row("Hidden", pp=90, mods="HD,HR")]
    mods = [t for t in _map_titles(rows, rank_by_score=False) if t["kind"] == "mods"]
    assert mods[0]["who"] == "Double" and mods[0]["value"] == "CL,HD,DT"

def test_the_hardest_mods_are_the_ones_that_raised_the_stars_most():
    rows = [
        dict(row("Rate", pp=300, mods="DT"), eff_sr=9.9),
        dict(row("Precise", pp=320, mods="HD,HR"), eff_sr=7.4),
        dict(row("Plain", pp=400, mods="CL"), eff_sr=7.0),
    ]
    mods = [t for t in _map_titles(rows, rank_by_score=False, stars=7.0) if t["kind"] == "mods"]
    assert mods[0]["who"] == "Rate" and mods[0]["value"] == "DT"
    easy = [dict(row("Slow", pp=100, mods="HT"), eff_sr=5.6), dict(row("Classic", pp=90, mods="CL"), eff_sr=7.0)]
    assert not [t for t in _map_titles(easy, rank_by_score=False, stars=7.0) if t["kind"] == "mods"]

def test_an_all_nomod_board_has_no_hardest_mods_line():
    rows = [row("A", pp=300), row("B", pp=200)]
    assert not [t for t in _map_titles(rows, rank_by_score=False) if t["kind"] == "mods"]

def test_an_empty_board_says_nothing():
    assert _map_titles([], rank_by_score=False) == []
    assert _map_average([], rank_by_score=False) == "—"

def test_the_average_follows_the_same_currency():
    rows = [row("A", pp=100, score=1000), row("B", pp=200, score=3000)]
    assert _map_average(rows, rank_by_score=False) == "150.0 PP"
    assert _map_average(rows, rank_by_score=True) == "2,000"

def test_every_title_the_service_can_name_has_words_for_it():
    rows = [
        row("Top", pp=400, acc=97.0, combo=1200, score=900_000, mods="HDHR"),
        row("Heavy", pp=100, acc=95.0, combo=900, score=1_400_000),
    ]
    kinds = {t["kind"] for t in _map_titles(rows, rank_by_score=False)}
    assert kinds == {"best", "accuracy", "combo", "score", "mods"}
    for lang, words in _MLB_STRINGS.items():
        missing = [k for k in kinds if not words.get(f"t.{k}")]
        assert not missing, f"{lang} has no label for {missing}"

def test_the_languages_say_all_the_same_things():
    keys = {lang: set(words) for lang, words in _MLB_STRINGS.items()}
    assert len(set(map(frozenset, keys.values()))) == 1, keys

def test_the_card_and_the_keyboard_agree_on_the_page_size():
    assert MapLeaderboardCardMixin.MLB_ROWS_PER_PAGE == LBM_ROWS_PER_PAGE

@pytest_asyncio.fixture
async def factory():
    engine = create_async_engine("sqlite+aiosqlite:///:memory:")
    async with engine.begin() as conn:
        await conn.run_sync(Base.metadata.create_all)
    yield async_sessionmaker(engine, expire_on_commit=False)
    await engine.dispose()

async def _seed(session, plays):
    users = {}
    for i, (name, _pp, _day) in enumerate(plays, 1):
        if name not in users:
            user = User(chat_id=CHAT, telegram_id=1000 + i, osu_user_id=2000 + i,
                        osu_username=name)
            session.add(user)
            users[name] = user
    await session.flush()
    for i, (name, pp, day) in enumerate(plays, 1):
        session.add(UserMapAttempt(
            player_id=users[name].player_id, score_id=90000 + i, beatmap_id=MAP,
            pp=pp, score=int(pp * 1000), played_at=datetime(2026, 8, day, 12, 0),
        ))
    await session.commit()

async def test_only_the_plays_that_took_the_record_are_kept(factory):
    async with factory() as session:
        await _seed(session, [
            ("Kirill", 300.0, 10),
            ("Den", 250.0, 11),
            ("Peppy", 380.0, 12),
            ("Misha", 370.0, 13),
            ("Naum", 420.0, 14),
        ])
        history = await _map_record_history(session, MAP, CHAT, rank_by_score=False)

    assert [h["username"] for h in history] == ["Naum", "Peppy", "Kirill"]
    assert [h["date"] for h in history] == ["14.08", "12.08", "10.08"]

async def test_the_current_holder_comes_first(factory):
    async with factory() as session:
        await _seed(session, [("A", 100.0, 1), ("B", 200.0, 2), ("C", 300.0, 3)])
        history = await _map_record_history(session, MAP, CHAT, rank_by_score=False)
    assert history[0]["username"] == "C"

async def test_a_loved_map_tracks_the_record_by_score(factory):
    async with factory() as session:
        users = User(chat_id=CHAT, telegram_id=1, osu_user_id=2, osu_username="A")
        session.add(users)
        await session.flush()
        for i, score in enumerate([100, 500, 300], 1):
            session.add(UserMapAttempt(
                player_id=users.player_id, score_id=i, beatmap_id=MAP, pp=0.0, score=score,
                played_at=datetime(2026, 8, i, 12, 0),
            ))
        await session.commit()
        history = await _map_record_history(session, MAP, CHAT, rank_by_score=True)
    assert [h["score"] for h in history] == [500, 100]

async def test_a_map_nobody_has_played_has_no_history(factory):
    async with factory() as session:
        assert await _map_record_history(session, MAP, CHAT, rank_by_score=False) == []


async def test_stable_and_lazer_boards_use_their_own_score_scale(factory, monkeypatch):
    from unittest.mock import AsyncMock

    from services.leaderboard.service import build_map_leaderboard
    from utils.osu.api_client import OsuApiClient

    api = OsuApiClient.__new__(OsuApiClient)
    monkeypatch.setattr(api, "effective_sr", AsyncMock(return_value=None))
    monkeypatch.setattr(api, "_fill_ranked_dates_quietly", AsyncMock())
    beatmap = {"id": MAP, "version": "Extra", "status": "loved"}
    monkeypatch.setattr(api, "get_beatmap", AsyncMock(return_value=beatmap))
    async with factory() as session:
        user = User(chat_id=CHAT, telegram_id=1, osu_user_id=2, osu_username="A")
        session.add(user)
        await session.flush()
        await api.sync_user_map_attempts(user, session, [
            {"id": 1, "beatmap": beatmap, "total_score": 850_000, "legacy_total_score": 12_000_000, "legacy_score_id": 81},
            {"id": 2, "beatmap": beatmap, "total_score": 970_000, "legacy_total_score": 17_000_000, "build_id": 21},
            {"id": 3, "beatmap": beatmap, "total_score": 25_000_000},
        ])
        await session.commit()
        stable = await build_map_leaderboard(session, api, MAP, CHAT, sync=False, client="stable")
        lazer = await build_map_leaderboard(session, api, MAP, CHAT, sync=False, client="lazer")
    assert [row["score"] for row in stable.rows] == [12_000_000]
    assert [row["score"] for row in lazer.rows] == [970_000]
    assert [row["score"] for row in stable.data["history"]] == [12_000_000]
    assert [row["score"] for row in lazer.data["history"]] == [970_000]
    assert stable.data["total_plays"] == lazer.data["total_plays"] == 1


async def test_map_board_default_is_saved_per_account_and_carried_by_pagination(factory, monkeypatch):
    import db.database
    from bot.handlers.leaderboard.handlers import _build_lbm_keyboard
    from utils.osu import score_client

    monkeypatch.setattr(db.database, "AsyncSessionFactory", factory)
    async with factory() as session:
        await _seed(session, [("A", 500.0, 1)])

    assert await score_client.preferred(1001) == "stable"
    assert await score_client.prefer(1001, "lazer")
    assert await score_client.preferred(1001) == "lazer"
    assert await score_client.preferred(1234) == "stable"
    buttons = _build_lbm_keyboard(MAP, 2, 1, 3, ruleset=3, client="lazer").inline_keyboard
    assert [button.callback_data for button in buttons[0]] == [
        f"lbm:{MAP}:0:3:lazer", "lbm:noop", f"lbm:{MAP}:2:3:lazer",
    ]
    assert buttons[1][0].callback_data == f"lbm:{MAP}:0:3:stable"

async def test_a_row_carries_the_day_it_was_played_and_its_stars_with_mods(factory):
    from services.leaderboard.service import build_map_leaderboard

    class Osu:
        async def get_beatmap(self, beatmap_id):
            return {"id": beatmap_id, "status": "ranked", "version": "Extra", "difficulty_rating": 7.0,
                    "beatmapset": {"id": 1, "artist": "xi", "title": "Blue Zenith", "creator": "F"}}

    async with factory() as session:
        user = User(chat_id=CHAT, telegram_id=1, osu_user_id=2, osu_username="A")
        session.add(user)
        await session.flush()
        session.add(UserMapAttempt(player_id=user.player_id, score_id=1, beatmap_id=MAP, pp=300.0, score=1, mods="HD,DT",
                                   eff_sr=9.9, played_at=datetime(2026, 8, 14, 12, 0)))
        await session.commit()
        result = await build_map_leaderboard(session, Osu(), MAP, CHAT, sync=False)
    first = result.rows[0]
    assert (first["at"].year, first["at"].month, first["at"].day, first["at"].utcoffset().total_seconds()) == (2026, 8, 14, 0)
    assert first["eff_sr"] == 9.9
    mods = [t for t in result.data["titles"] if t["kind"] == "mods"]
    assert mods and mods[0]["who"] == "A" and mods[0]["value"] == "HD,DT"

async def test_a_play_stored_without_its_stars_is_asked_about_once_the_board_is_built(factory):
    from services.leaderboard.service import build_map_leaderboard

    class Osu:
        asked = []

        async def get_beatmap(self, beatmap_id):
            return {"id": beatmap_id, "status": "ranked", "version": "Extra", "difficulty_rating": 7.0, "checksum": "abc",
                    "beatmapset": {"id": 1, "artist": "xi", "title": "Blue Zenith", "creator": "F"}}

        async def effective_sr(self, beatmap_id, mods, nominal, checksum=None):
            self.asked.append((beatmap_id, mods, nominal, checksum))
            return 9.8 if "DT" in mods else nominal

    async with factory() as session:
        for i, (name, mods, known) in enumerate([("Fast", "DT,CL", None), ("Plain", "CL", None), ("Sharp", "HR", 7.3)], 1):
            user = User(chat_id=CHAT, telegram_id=i, osu_user_id=10 + i, osu_username=name)
            session.add(user)
            await session.flush()
            session.add(UserMapAttempt(player_id=user.player_id, score_id=i, beatmap_id=MAP, pp=400.0 - i, score=i, mods=mods,
                                       eff_sr=known, played_at=datetime(2026, 8, 14, 12, 0)))
        await session.commit()
        result = await build_map_leaderboard(session, Osu(), MAP, CHAT, sync=False)
    assert Osu.asked == [(MAP, "DT,CL", 7.0, "abc")]
    assert {row["username"]: row["eff_sr"] for row in result.rows} == {"Fast": 9.8, "Plain": None, "Sharp": 7.3}
    mods = [t for t in result.data["titles"] if t["kind"] == "mods"]
    assert mods[0]["who"] == "Fast" and mods[0]["value"] == "DT,CL"

async def test_a_converted_map_is_ranked_only_by_plays_of_the_asked_mode(factory):
    from services.leaderboard.service import build_map_leaderboard

    class Osu:
        async def get_beatmap(self, beatmap_id):
            return {"id": beatmap_id, "mode": "osu", "status": "ranked", "version": "Extra", "difficulty_rating": 7.0,
                    "beatmapset": {"id": 1, "artist": "xi", "title": "Blue Zenith", "creator": "F"}}

        async def effective_sr(self, beatmap_id, mods, stars, checksum=None, ruleset=0):
            return 4.5 if ruleset == 3 else stars

    async with factory() as session:
        one = User(chat_id=CHAT, telegram_id=1, osu_user_id=2, osu_username="Clicker")
        two = User(chat_id=CHAT, telegram_id=3, osu_user_id=4, osu_username="Keys")
        session.add_all([one, two])
        await session.flush()
        session.add(UserMapAttempt(player_id=one.player_id, score_id=1, beatmap_id=MAP, pp=300.0, score=1))
        session.add(UserMapAttempt(player_id=two.player_id, score_id=2, beatmap_id=MAP, pp=200.0, score=1, ruleset=3))
        await session.commit()
        mania = await build_map_leaderboard(session, Osu(), MAP, CHAT, sync=False, ruleset=3)
        osu = await build_map_leaderboard(session, Osu(), MAP, CHAT, sync=False)

    assert [r["username"] for r in mania.rows] == ["Keys"]
    assert mania.data["ruleset"] == 3 and mania.data["star_rating"] == 4.5
    assert [r["username"] for r in osu.rows] == ["Clicker"]
    assert osu.data["ruleset"] == 0

async def test_a_failed_attempt_never_stands_on_the_chat_board_or_in_its_record_history(factory):
    from services.leaderboard.service import build_map_leaderboard

    class Osu:
        async def get_beatmap(self, beatmap_id):
            return {"id": beatmap_id, "status": "ranked", "version": "Sojourn Collab", "difficulty_rating": 7.35,
                    "beatmapset": {"id": 1, "artist": "VINXIS", "title": "Sidetracked Day", "creator": "Chanci"}}

    async with factory() as session:
        players = []
        for i, name in enumerate(["Passer", "Failer"], 1):
            user = User(chat_id=CHAT, telegram_id=i, osu_user_id=10 + i, osu_username=name)
            session.add(user)
            await session.flush()
            players.append(user.player_id)
        session.add_all([
            UserMapAttempt(player_id=players[0], score_id=1, beatmap_id=MAP, pp=385.5, score=41369010, rank="A", passed=True,
                           played_at=datetime(2026, 10, 26, 19, 0)),
            UserMapAttempt(player_id=players[0], score_id=2, beatmap_id=MAP, pp=0.0, score=99000000, rank="S", passed=False,
                           played_at=datetime(2026, 11, 1, 19, 0)),
            UserMapAttempt(player_id=players[1], score_id=3, beatmap_id=MAP, pp=0.0, score=21294690, rank="B", passed=False,
                           played_at=datetime(2026, 11, 7, 10, 34)),
        ])
        await session.commit()
        result = await build_map_leaderboard(session, Osu(), MAP, CHAT, sync=False)
    assert [(row["username"], row["pp"], row["score"], row["rank"]) for row in result.rows] == [("Passer", 385.5, 41369010, "A")]
    assert [entry["username"] for entry in result.data["history"]] == ["Passer"]
    assert result.data["average"] == "385.5 PP"
    assert (result.data["total_plays"], result.data["unique_players"]) == (3, 2)


async def test_all_clients_button_shows_pre_migration_results(factory, monkeypatch):
    from io import BytesIO
    from types import SimpleNamespace
    from unittest.mock import AsyncMock, Mock
    from bot.handlers.leaderboard import handlers

    async with factory() as session:
        await _seed(session, [("LegacyA", 300., 1), ("LegacyB", 400., 2)])
    monkeypatch.setattr(handlers, "get_db_session", factory)
    monkeypatch.setattr(handlers, "get_language", AsyncMock(return_value="ru"))
    monkeypatch.setattr(handlers, "ensure_dm_tenant", AsyncMock(return_value=True))
    monkeypatch.setattr(handlers, "schedule_stale_refresh", Mock())
    render = AsyncMock(return_value=BytesIO(b"image"))
    monkeypatch.setattr(handlers.card_renderer, "generate_map_leaderboard_v2_async", render)
    api = AsyncMock()
    api.get_beatmap.return_value = {"id": MAP, "version": "Extra", "status": "ranked"}
    message = SimpleNamespace(photo=True, chat=SimpleNamespace(id=CHAT), edit_media=AsyncMock())
    buttons = handlers._build_lbm_keyboard(MAP, 2, 0, 1, "ru").inline_keyboard
    choice = next(b for row in buttons for b in row if b.text == "Все клиенты")
    callback = SimpleNamespace(message=message, from_user=SimpleNamespace(id=1001),
                               data=choice.callback_data, answer=AsyncMock())
    await handlers.map_leaderboard_callback(callback, api, CHAT)
    data = render.await_args.args[0]
    assert data["total_plays"] == 2
    assert {r["username"] for r in data["history"]} == {"LegacyA", "LegacyB"}
    message.edit_media.assert_awaited_once()


async def test_failed_map_photo_keeps_loading_message_for_text_reply(factory, monkeypatch):
    from io import BytesIO
    from types import SimpleNamespace
    from unittest.mock import AsyncMock
    from bot.handlers.leaderboard import handlers

    monkeypatch.setattr(handlers, "get_db_session", factory)
    result = SimpleNamespace(rows=[], data={"map_title": "Song"}, beatmapset_id=1, total_pages=1)
    monkeypatch.setattr(handlers, "build_map_leaderboard", AsyncMock(return_value=result))
    monkeypatch.setattr(handlers.card_renderer, "generate_map_leaderboard_v2_async",
                        AsyncMock(return_value=BytesIO(b"image")))
    loading = AsyncMock()
    message = SimpleNamespace(chat=SimpleNamespace(id=CHAT), answer=AsyncMock(return_value=loading),
                              answer_photo=AsyncMock(side_effect=RuntimeError("photo rejected")))
    await handlers._send_map_leaderboard(message, MAP, None)
    message.answer_photo.assert_awaited_once()
    loading.delete.assert_not_awaited()
    loading.edit_text.assert_awaited_once()
    assert "Song" in loading.edit_text.await_args.args[0]
    assert loading.edit_text.await_args.kwargs["reply_markup"].inline_keyboard
