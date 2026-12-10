from types import SimpleNamespace
from contextlib import asynccontextmanager
from unittest.mock import AsyncMock, Mock

import bot.handlers.auth.handlers as auth

def _cb(data, from_id):
    edits = []

    async def edit_text(text, **kwargs):
        edits.append(text)

    async def answer(*a, **k):
        pass

    return SimpleNamespace(
        data=data, from_user=SimpleNamespace(id=from_id),
        message=SimpleNamespace(edit_text=edit_text),
        answer=answer,
    ), edits

async def test_sets_language_for_matching_user(monkeypatch):
    calls = []

    async def fake_set(tg_id, lang):
        calls.append((tg_id, lang))

    monkeypatch.setattr(auth, "set_language", fake_set)
    cb, edits = _cb("reglang:111:RU", 111)

    await auth.cb_registration_language(cb)

    assert calls == [(111, "RU")]
    assert "Русский" in edits[0]

async def test_rejects_tap_from_a_different_user(monkeypatch):
    calls = []

    async def fake_set(tg_id, lang):
        calls.append((tg_id, lang))

    monkeypatch.setattr(auth, "set_language", fake_set)
    cb, edits = _cb("reglang:111:RU", 999)

    await auth.cb_registration_language(cb)

    assert calls == []
    assert edits == []

async def test_ignores_malformed_language_code(monkeypatch):
    calls = []
    monkeypatch.setattr(auth, "set_language", lambda tg_id, lang: calls.append(1))
    cb, edits = _cb("reglang:111:XX", 111)

    await auth.cb_registration_language(cb)

    assert calls == []


async def test_saved_registration_is_confirmed_when_profile_refresh_fails(monkeypatch):
    session = SimpleNamespace(
        execute=AsyncMock(return_value=SimpleNamespace(scalar_one_or_none=lambda: None)),
        add=Mock(), commit=AsyncMock(),
    )

    @asynccontextmanager
    async def open_session():
        yield session

    from services import membership

    profile = SimpleNamespace(osu_user_id=42)
    monkeypatch.setattr(membership, "welcome_back", AsyncMock())
    monkeypatch.setattr(auth, "get_db_session", open_session)
    monkeypatch.setattr(auth, "get_language", AsyncMock(return_value="EN"))
    monkeypatch.setattr(auth, "has_language", AsyncMock(return_value=True))
    monkeypatch.setattr(auth, "get_any_user_by_telegram_id", AsyncMock(side_effect=[None, profile]))
    monkeypatch.setattr(auth, "refresh_user", AsyncMock(side_effect=RuntimeError("refresh failed")))
    monkeypatch.setattr(auth, "resolve_osu_user", AsyncMock(return_value=dict(
        id=42, username="Player <1>", pp=524.5, global_rank=None,
        country_code="XX", accuracy=0, play_count=0,
    )))
    status = SimpleNamespace(edit_text=AsyncMock())
    message = SimpleNamespace(
        from_user=SimpleNamespace(id=111), chat=SimpleNamespace(id=-42, type="group"),
        answer=AsyncMock(return_value=status),
    )

    await auth.register_user(message, SimpleNamespace(args="Player <1>"), object())

    session.commit.assert_awaited_once()
    status.edit_text.assert_awaited_once()
    confirmation = status.edit_text.await_args.args[0]
    assert "Player &lt;1&gt;" in confirmation and "525" in confirmation
    assert auth.t("reg.sys_error", "en") not in confirmation
