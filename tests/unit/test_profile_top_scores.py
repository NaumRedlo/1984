from types import SimpleNamespace
from unittest.mock import AsyncMock

from bot.handlers.profile import handlers
from services.render_farm import billing


async def test_profile_fetches_current_top_scores_and_uses_cache_on_error(monkeypatch):
    monkeypatch.setattr(billing, "worn_mark", AsyncMock(return_value=None))
    monkeypatch.setattr(billing, "palette_of", AsyncMock(return_value=None))
    user = SimpleNamespace(osu_user_id=42, player_id=15)
    cached = SimpleNamespace(rank="S", artist="", title="Old", version="", pp=200, accuracy=98,
                             max_combo=300, mods="", beatmap_id=1, beatmapset_id=2, creator="")
    session = SimpleNamespace(execute=AsyncMock(return_value=SimpleNamespace(
        scalars=lambda: SimpleNamespace(all=lambda: [cached]),
    )))
    client = SimpleNamespace(
        get_user_extended_data=AsyncMock(return_value=None),
        get_user_best_scores=AsyncMock(side_effect=[
            [{"id": 9, "pp": 525, "beatmapset": {"title": "New"}}],
            RuntimeError("API unavailable"),
        ]),
    )

    fresh = await handlers._build_page_data(user, client, session)
    assert fresh["top_scores"][0]["title"] == "New"
    assert fresh["best_pp"] == 525
    session.execute.assert_not_awaited()

    fallback = await handlers._build_page_data(user, client, session)
    assert fallback["top_scores"][0]["title"] == "Old"
    assert fallback["best_pp"] == 200
