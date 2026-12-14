import asyncio
import time
from typing import Callable, Optional

from sqlalchemy import or_, select

from services.dossier_accounts import authenticated_player

from db.models.user import User
from services import recent_plays
from utils.logger import get_logger

logger = get_logger("tasks.live_tracker")

TICK_SECONDS = 10.0
EACH_SECONDS = 120.0
HOT_SECONDS = 30.0
HOT_WINDOW = 900.0
ROUND_MOST = 18
RECENT_LIMIT = 20
NUDGE_AFTER = (5.0, 30.0)
CONCURRENT = 4


class LiveTracker:
    TOLD_EVERY = 600.0

    def __init__(self, api_client, *, clock: Callable[[], float] = time.monotonic):
        self.api_client = api_client
        self.clock = clock
        self.asked: dict[int, float] = {}
        self.nudged: dict[int, list[float]] = {}
        self.hot: dict[int, float] = {}
        self.told_at = clock()
        self.caught_since = 0
        self.rounds_since = 0

    def nudge(self, osu_user_id: int) -> None:
        now = self.clock()
        self.nudged[osu_user_id] = [now + after for after in NUDGE_AFTER]

    def due(self, known: list[int]) -> list[int]:
        now = self.clock()
        picked: list[int] = []
        allowed = set(known)
        for osu_user_id, times in list(self.nudged.items()):
            if osu_user_id not in allowed:
                self.nudged.pop(osu_user_id, None)
                continue
            if times and times[0] <= now:
                picked.append(osu_user_id)
                self.nudged[osu_user_id] = [at for at in times if at > now]
            if not self.nudged.get(osu_user_id):
                self.nudged.pop(osu_user_id, None)
        for osu_user_id, seen_at in list(self.hot.items()):
            if osu_user_id not in allowed or now - seen_at > HOT_WINDOW:
                self.hot.pop(osu_user_id, None)
        hot_waiting = sorted(
            (osu_user_id for osu_user_id in self.hot
             if osu_user_id in allowed and osu_user_id not in picked and now - self.asked.get(osu_user_id, float("-inf")) >= HOT_SECONDS),
            key=lambda osu_user_id: self.asked.get(osu_user_id, float("-inf")),
        )
        seen_picked = set(picked) | set(hot_waiting)
        waiting = sorted(
            (osu_user_id for osu_user_id in allowed if osu_user_id not in seen_picked and now - self.asked.get(osu_user_id, float("-inf")) >= EACH_SECONDS),
            key=lambda osu_user_id: self.asked.get(osu_user_id, float("-inf")),
        )
        room = max(0, ROUND_MOST - len(picked))
        return picked + (hot_waiting + waiting)[:room]

    async def known(self) -> list[int]:
        from db.database import AsyncSessionFactory

        from db.models.player import Player
        from services.render_farm import invites

        async with AsyncSessionFactory() as session:
            found = await session.execute(select(User.osu_user_id).where(User.osu_user_id.isnot(None), User.chat_id < 0).distinct())
            known = [row[0] for row in found.all()]
            signed = invites.linked_players()
            alone = await session.execute(select(Player.osu_user_id).where(
                or_(Player.id.in_(signed), authenticated_player())))
            known += [row[0] for row in alone.all() if row[0] not in known]
        return known

    async def catch(self, osu_user_id: int) -> int:
        from services.recent_plays import play_from_score
        from db.database import AsyncSessionFactory
        from utils.title_progress import evaluate_recent_plays

        self.asked[osu_user_id] = self.clock()
        scores = await self.api_client.get_user_recent_scores(osu_user_id, limit=RECENT_LIMIT, mode="osu")
        if not scores:
            return 0
        synced = 0
        async with recent_plays.serial(osu_user_id), AsyncSessionFactory() as session:
            users = (await session.execute(select(User).where(User.osu_user_id == osu_user_id))).scalars().all()
            if not users:
                from db.models.player import Player

                users = (await session.execute(select(Player).where(Player.osu_user_id == osu_user_id))).scalars().all()
            from db.models.player import Player

            authenticated = set((await session.scalars(select(Player.id).where(
                Player.osu_user_id == osu_user_id, authenticated_player()))).all())
            done: set[int] = set()
            for user in users:
                if user.player_id is not None and user.player_id in done:
                    continue
                done.add(user.player_id)
                fresh = await recent_plays.unseen(session, user.player_id, scores, stored=user.player_id in authenticated or recent_plays.is_linked(user))
                if not fresh:
                    continue
                plays = [play_from_score(score) for score in fresh]
                synced += await self.api_client.sync_user_map_attempts(user, session, fresh)
                await evaluate_recent_plays(user, plays, session)
            if synced > 0:
                from utils.timeutils import utcnow
                from utils.title_progress import touch_activity_day

                now_utc = utcnow()
                for user in users:
                    user.last_seen_at = now_utc
                    touch_activity_day(user, now_utc.date())
            await session.commit()
        if synced > 0:
            self.hot[osu_user_id] = self.clock()
            from services.render_farm import community, events

            community.forget_gathered()
            await events.hub.tell(None, "live")
        return synced

    async def round(self) -> int:
        chosen = self.due(await self.known())
        if not chosen:
            return 0
        gate = asyncio.Semaphore(CONCURRENT)

        async def one(osu_user_id: int) -> int:
            async with gate:
                try:
                    return await self.catch(osu_user_id)
                except Exception as exc:
                    logger.warning("recent plays of %s could not be caught: %s", osu_user_id, exc)
                    return 0

        caught = sum(await asyncio.gather(*(one(osu_user_id) for osu_user_id in chosen)))
        self.caught_since += caught
        self.rounds_since += 1
        now = self.clock()
        if now - self.told_at >= self.TOLD_EVERY:
            if self.caught_since:
                logger.info("caught %d plays in %d rounds", self.caught_since, self.rounds_since)
            self.told_at, self.caught_since, self.rounds_since = now, 0, 0
        return caught

    async def run(self, shutdown_event: asyncio.Event) -> None:
        while not shutdown_event.is_set():
            try:
                await self.round()
            except Exception as exc:
                logger.error("the live tracker stumbled: %s", exc, exc_info=True)
            try:
                await asyncio.wait_for(shutdown_event.wait(), timeout=TICK_SECONDS)
            except asyncio.TimeoutError:
                continue


_current: Optional[LiveTracker] = None


def set_current(tracker: Optional[LiveTracker]) -> None:
    global _current
    _current = tracker


def nudge(osu_user_id: int) -> bool:
    if _current is None:
        return False
    _current.nudge(osu_user_id)
    return True
