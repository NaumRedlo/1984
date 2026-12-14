from __future__ import annotations

import json

from sqlalchemy import exists, or_, select

from db.models.player import Player
from db.models.player_snapshot import PlayerSnapshot
from db.models.user import User
from db.models.leaderboard_snapshot import LeaderboardSnapshot
from services.leaderboard.periods import current_period_key, previous_period_key
from utils.logger import get_logger
from utils.timeutils import utcnow

logger = get_logger("services.leaderboard.snapshots")

_ANCHOR_FIELDS = (
    "player_pp", "accuracy", "play_count", "play_time", "ranked_score", "total_hits",
)

def anchor_values(user: User) -> dict:
    return {f: getattr(user, f, None) for f in _ANCHOR_FIELDS}

def day_period_key(now=None) -> str:
    moment = now or utcnow()
    return moment.date().isoformat()

async def capture_player_snapshot(session, player: Player, *, now=None) -> bool:
    if player is None or player.id is None:
        return False
    if player.player_pp is None and player.global_rank is None and player.play_count is None:
        return False
    moment = now or utcnow()
    key = day_period_key(moment)
    existing = (await session.execute(
        select(PlayerSnapshot).where(
            PlayerSnapshot.player_id == player.id,
            PlayerSnapshot.period_key == key,
        )
    )).scalar_one_or_none()
    if existing is not None:
        if existing.country_rank is None and getattr(player, "country_rank", None):
            existing.country_rank = player.country_rank
        return False
    session.add(PlayerSnapshot(
        player_id=player.id,
        period_key=key,
        captured_at=moment,
        global_rank=player.global_rank,
        country_rank=getattr(player, "country_rank", None),
        **anchor_values(player),
    ))
    return True

async def ensure_player_snapshots(session, *, now=None) -> int:
    from services.dossier_accounts import authenticated_player
    from services.render_farm import invites

    moment = now or utcnow()
    key = day_period_key(moment)
    linked = invites.linked_players()
    eligibility = [exists().where(User.player_id == Player.id), authenticated_player()]
    if linked:
        eligibility.append(Player.id.in_(linked))
    players = (await session.execute(
        select(Player).where(
            Player.osu_user_id.isnot(None),
            or_(*eligibility),
            or_(Player.player_pp.isnot(None), Player.global_rank.isnot(None), Player.play_count.isnot(None)),
        )
    )).scalars().all()
    if not players:
        return 0
    have = {
        pid for (pid,) in (await session.execute(
            select(PlayerSnapshot.player_id).where(PlayerSnapshot.period_key == key)
        )).all()
    }
    missing = [p for p in players if p.id not in have]
    if not missing:
        return 0
    for p in missing:
        session.add(PlayerSnapshot(
            player_id=p.id,
            period_key=key,
            captured_at=moment,
            global_rank=p.global_rank,
            country_rank=getattr(p, "country_rank", None),
            **anchor_values(p),
        ))
    return len(missing)

async def _tenants_with_players(session) -> list[int]:
    rows = await session.execute(
        select(User.chat_id).where(User.osu_user_id.isnot(None)).distinct()
    )
    return [r[0] for r in rows.all()]

async def ensure_period_snapshot(session, *, now=None) -> int:
    period = current_period_key(now)
    created = 0
    for chat_id in await _tenants_with_players(session):
        created += await ensure_tenant_snapshot(session, chat_id, period=period)
    created_players = await ensure_player_snapshots(session, now=now)
    if created or created_players:
        await session.commit()
        if created:
            logger.info(f"Leaderboard snapshot {period}: captured {created} rows")
        if created_players:
            logger.info(f"Player snapshot {day_period_key(now)}: captured {created_players} rows")
    return created + created_players

async def ensure_tenant_snapshot(session, chat_id: int, *, period: str | None = None,
                                 now=None) -> int:
    period = period or current_period_key(now)

    users = (await session.execute(
        select(User).where(User.chat_id == chat_id, User.osu_user_id.isnot(None))
    )).scalars().all()
    if not users:
        return 0

    have = {
        uid for (uid,) in (await session.execute(
            select(LeaderboardSnapshot.user_id).where(
                LeaderboardSnapshot.tenant_chat_id == chat_id,
                LeaderboardSnapshot.period_key == period,
            )
        )).all()
    }
    missing = [u for u in users if u.id not in have]
    if not missing:
        return 0

    prev_positions = {}
    if not have:
        prev_positions = await _closing_positions(session, chat_id, period)

    now_utc = utcnow()
    for u in missing:
        session.add(LeaderboardSnapshot(
            tenant_chat_id=chat_id, user_id=u.id, period_key=period,
            captured_at=now_utc,
            prev_positions=json.dumps(prev_positions.get(u.id)) if prev_positions.get(u.id) else None,
            **anchor_values(u),
        ))
    return len(missing)

async def _closing_positions(session, chat_id: int, period: str) -> dict[int, dict]:
    from services.leaderboard.deltas import DELTA_CATEGORIES, compute_deltas

    prev = previous_period_key(period)
    anchors = {
        s.user_id: s for s in (await session.execute(
            select(LeaderboardSnapshot).where(
                LeaderboardSnapshot.tenant_chat_id == chat_id,
                LeaderboardSnapshot.period_key == prev,
            )
        )).scalars().all()
    }
    if not anchors:
        return {}

    users = (await session.execute(
        select(User).where(User.chat_id == chat_id, User.osu_user_id.isnot(None))
    )).scalars().all()

    positions: dict[int, dict] = {}
    for key in DELTA_CATEGORIES:
        ranked = compute_deltas(users, anchors, key)
        for pos, row in enumerate(ranked, 1):
            positions.setdefault(row["user_id"], {})[key] = pos

        outside = len(ranked) + 1
        gained = {row["user_id"] for row in ranked}
        for u in users:
            if u.id not in gained:
                positions.setdefault(u.id, {})[key] = outside
    return positions
