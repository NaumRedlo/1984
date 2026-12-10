CLIENTS = ("stable", "lazer")
DEFAULT = "stable"


def of_score(raw: dict) -> str | None:
    if raw.get("build_id") is not None:
        return "lazer"
    if raw.get("legacy_score_id") or raw.get("legacy_total_score"):
        return "stable"
    if raw.get("total_score") is None and raw.get("score") is not None:
        return "stable"
    if "build_id" in raw or "legacy_score_id" in raw or "legacy_total_score" in raw:
        return "lazer" if raw.get("total_score") is not None else None
    return None


def native_score(raw: dict, client: str | None) -> int | None:
    if client == "stable":
        return raw.get("legacy_total_score") or raw.get("score")
    if client == "lazer":
        return raw.get("total_score")
    return None


async def preferred(telegram_id: int) -> str:
    from sqlalchemy import select

    from db.database import get_db_session
    from db.models.player import Player

    async with get_db_session() as session:
        saved = await session.scalar(select(Player.map_board_client).where(Player.telegram_id == telegram_id))
    return saved if saved in CLIENTS else DEFAULT


async def prefer(telegram_id: int, client: str) -> bool:
    from sqlalchemy import select

    from db.database import get_db_session
    from db.models.player import Player

    if client not in CLIENTS:
        return False
    async with get_db_session() as session:
        player = await session.scalar(select(Player).where(Player.telegram_id == telegram_id))
        if player is None:
            return False
        player.map_board_client = client
        await session.commit()
    return True
