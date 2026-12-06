import asyncio

from sqlalchemy import select

from db.models.player import Player
from db.models.user import User
from utils.logger import get_logger

logger = get_logger("services.leaderboard.marks")


async def mark_rows(session, rows) -> None:
    rows = [row for row in rows if isinstance(row, dict)]
    try:
        missing = {int(row["user_id"]) for row in rows if row.get("user_id") and not row.get("player_id")}
        if missing:
            found = (await session.execute(
                select(User.id, User.player_id, User.osu_user_id).where(User.id.in_(missing)))).all()
            known = {user_id: (player_id, osu_id) for user_id, player_id, osu_id in found}
            for row in rows:
                if not row.get("player_id") and row.get("user_id") in known:
                    row["player_id"], osu_id = known[row["user_id"]]
                    row.setdefault("osu_user_id", osu_id)
        missing_osu = {row["osu_user_id"] for row in rows if row.get("osu_user_id") and not row.get("player_id")}
        if missing_osu:
            found = await session.execute(select(Player.osu_user_id, Player.id).where(Player.osu_user_id.in_(missing_osu)))
            known = {osu_id: pid for osu_id, pid in found.all()}
            for row in rows:
                if not row.get("player_id"):
                    row["player_id"] = known.get(row.get("osu_user_id"))
        from services.render_farm import billing

        players = {row.get("player_id"): row.get("osu_user_id") for row in rows
                   if row.get("player_id") or row.get("osu_user_id")}
        shown = await billing.public_badges_of(players, await billing._prices()) if players else {}
    except Exception as exc:
        logger.warning("subscriber marks for a leaderboard were not read: %s", exc)
        return
    for row in rows:
        badge = shown.get(row.get("player_id"))
        if badge is None:
            row["palette"] = row["mark"] = None
            row["sub_title"] = None
            continue
        rank, stage = badge.get("rank"), badge["stage"]
        name_rank = badge.get("name_rank", rank)
        row["mark"] = {"rank": rank, "stage": stage} if rank is not None else None
        row["palette"] = {"rank": name_rank, "stage": stage} if name_rank is not None else None
        row["sub_title"] = billing._shown_title(badge.get("title"), stage)
    try:
        titled = await billing.title_palettes_of(players) if players else {}
    except Exception as exc:
        logger.warning("subscriber title colours for a leaderboard were not read: %s", exc)
        return
    for row in rows:
        row["title_palette"] = titled.get(row.get("player_id"))


_flags: dict = {}


async def _flag(url):
    if url in _flags:
        return _flags[url]
    from services.image.utils import download_image
    picture = await download_image(url)
    if picture is not None:
        if len(_flags) > 256:
            _flags.clear()
        _flags[url] = picture
    return picture


async def team_rows(session, rows) -> None:
    rows = [row for row in rows if isinstance(row, dict) and row.get("user_id")]
    if not rows:
        return
    try:
        found = (await session.execute(
            select(User.id, User.team_tag, User.team_flag_url).where(User.id.in_({int(row["user_id"]) for row in rows})))).all()
        teams = {user_id: (tag, url) for user_id, tag, url in found if url}
        urls = sorted({url for _, url in teams.values()})
        pictures = dict(zip(urls, await asyncio.gather(*(_flag(url) for url in urls), return_exceptions=True)))
    except Exception as exc:
        logger.warning("teams for a leaderboard were not read: %s", exc)
        return
    for row in rows:
        tag, url = teams.get(row["user_id"], (None, None))
        picture = pictures.get(url)
        row["team"] = {"short_name": tag, "flag": picture} if url and not isinstance(picture, BaseException) and picture is not None else None
