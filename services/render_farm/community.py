from __future__ import annotations

import asyncio
import json
from datetime import datetime, timedelta, timezone
from typing import Any, Iterable, Optional

from sqlalchemy import exists, or_, select

from db.models.best_score import UserBestScore
from db.models.leaderboard_snapshot import LeaderboardSnapshot
from db.models.map_attempt import UserMapAttempt
from db.models.player import Player
from db.models.player_snapshot import PlayerSnapshot
from db.models.title_progress import UserTitleProgress
from db.models.user import User
from services.leaderboard.deltas import DELTA_CATEGORIES, absolute_for, delta_for
from services.leaderboard.periods import current_period_key, period_start_utc, week_number
from utils.formatting.pp import round_pp
from utils.timeutils import utcnow
from utils.titles import RARITY_ORDER, TITLE_REGISTRY
from utils.ttl_cache import TTLCache

TOP = 5
RECENT = 12
LIVE = 1000
LIVE_FOR = timedelta(days=3)
HAPPENED = timedelta(days=14)
ACTIVITY_DAYS = 91
BASELINE_GRACE = timedelta(minutes=10)

def stamp(moment: Optional[datetime]) -> Optional[int]:
    if moment is None:
        return None
    if moment.tzinfo is None:
        moment = moment.replace(tzinfo=timezone.utc)
    return int(moment.timestamp())

def naive(moment: Optional[datetime]) -> Optional[datetime]:
    if moment is None or moment.tzinfo is None:
        return moment
    return moment.astimezone(timezone.utc).replace(tzinfo=None)

def mods_of(raw: Optional[str]) -> list[str]:
    if not raw:
        return []
    return [part.strip().upper() for part in str(raw).split(",") if part.strip() and part.strip().upper() not in ("CL", "NM")]

def grade_of(raw: Optional[str]) -> str:
    said = (raw or "").upper()
    return {"X": "SS", "XH": "SS", "SH": "S"}.get(said, said or "F")

def _map(row) -> dict[str, Any]:
    return {
        "beatmap": row.beatmap_id,
        "set": row.beatmapset_id,
        "artist": row.artist or "",
        "title": row.title or "",
        "version": row.version or "",
        "creator": row.creator or "",
        "stars": round(float(row.star_rating), 2) if row.star_rating is not None else None,
    }

def _play(row, *, when: Optional[datetime] = None) -> dict[str, Any]:
    guessed = getattr(row, "pp_estimated", None)
    return {
        "id": row.score_id,
        "map": _map(row),
        "score": int(row.score or 0),
        "pp": round(float(row.pp or 0.0), 2),
        "pp_if": round(float(guessed), 2) if guessed is not None and not row.pp else None,
        "accuracy": round(float(row.accuracy or 0.0), 2),
        "mods": mods_of(row.mods),
        "grade": grade_of(row.rank),
        "combo": row.max_combo,
        "max_combo": row.map_max_combo,
        "full_combo": bool(row.is_fc),
        "counts": [getattr(row, "count_300", None), row.count_100, row.count_50, row.count_miss],
        "at": stamp(when if when is not None else row.created_at),
    }

def titles_catalogue() -> list[dict[str, Any]]:
    ordered = sorted(TITLE_REGISTRY.values(), key=lambda t: (RARITY_ORDER.index(t.rarity), t.code))
    return [{
        "code": t.code,
        "rarity": t.rarity,
        "name": t.name,
        "name_ru": t.name_ru or t.name,
        "about": t.description,
        "about_ru": t.description_ru or t.description,
        "target": t.target,
    } for t in ordered]

def _positions(values: dict[int, float]) -> dict[int, int]:
    ranked = sorted((uid for uid, value in values.items() if value > 0), key=lambda uid: values[uid], reverse=True)
    return {uid: place for place, uid in enumerate(ranked, 1)}

def _movement(users: list, anchors: dict) -> tuple[dict[int, list[int]], dict[int, list[float]]]:
    moved: dict[int, list[int]] = {u.id: [0] * len(DELTA_CATEGORIES) for u in users}
    gained: dict[int, list[float]] = {u.id: [0.0] * len(DELTA_CATEGORIES) for u in users}
    for at, key in enumerate(DELTA_CATEGORIES):
        now = _positions({u.id: absolute_for(u, key) for u in users})
        then = _positions({u.id: absolute_for(anchors.get(u.id, u), key) for u in users})
        for u in users:
            if u.id in now and u.id in then and u.id in anchors:
                moved[u.id][at] = then[u.id] - now[u.id]
            grown = delta_for(u, anchors.get(u.id), key)
            gained[u.id][at] = round(float(grown), 2) if grown else 0.0
    return moved, gained

def _hours(user) -> int:
    return int((user.play_time or 0) // 3600)

def _hits_per_play(user) -> float:
    plays = user.play_count or 0
    return round((user.total_hits or 0) / plays, 1) if plays else 0.0

def _was(anchor) -> list[int]:
    try:
        closing = json.loads(anchor.prev_positions) if anchor is not None and anchor.prev_positions else {}
    except (ValueError, TypeError):
        closing = {}
    if not isinstance(closing, dict):
        closing = {}
    return [int(closing.get(key) or 0) for key in DELTA_CATEGORIES]

def person(user, *, titles: Iterable[str], top: list, moved: list[int], gained: list[float], you: bool, was: Optional[list[int]] = None) -> dict[str, Any]:
    return {
        "id": user.id,
        "osu_id": user.osu_user_id,
        "player": getattr(user, "player_id", None),
        "name": user.osu_username,
        "country": (user.country or "").upper(),
        "pp": int(user.player_pp or 0),
        "rank": int(user.global_rank or 0),
        "accuracy": round(float(user.accuracy or 0.0), 2),
        "plays": int(user.play_count or 0),
        "hours": _hours(user),
        "score": int(user.ranked_score or 0),
        "hits_per_play": _hits_per_play(user),
        "level": int(user.level or 0),
        "ss": int(user.grade_count_ss or 0),
        "s": int(user.grade_count_s or 0),
        "joined": stamp(user.join_date),
        "supporter": bool(user.is_supporter),
        "support_level": int(getattr(user, "support_level", None) or 0),
        "title": user.active_title_code,
        "titles": sorted(titles),
        "streak": int(user.active_streak or 0),
        "streak_best": int(user.active_streak_best or 0),
        "avatar": user.avatar_url or (f"https://a.ppy.sh/{user.osu_user_id}" if user.osu_user_id else ""),
        "cover": user.cover_url or "",
        "moved": moved,
        "gained": gained,
        "app": bool(getattr(user, "app_profile", None)),
        "was": was or [0] * len(DELTA_CATEGORIES),
        "top": top,
        "you": you,
    }

async def gather(session, chat_id: int, viewer: int, *, now: Optional[datetime] = None) -> dict[str, Any]:
    body, owners = await _gather(session, chat_id, now)
    for card in body["people"]:
        card["you"] = owners.get(card["id"]) == viewer
    return body

async def _gather(session, chat_id: int, now: Optional[datetime]) -> tuple[dict[str, Any], dict[int, int]]:
    given = now is not None
    now = naive(now) or utcnow()
    period = current_period_key(now)
    users = (await session.execute(
        select(User).where(User.chat_id == chat_id, User.osu_user_id.isnot(None))
    )).scalars().all()
    ids = [u.id for u in users]
    by_id = {u.id: u for u in users}
    row_of = {u.player_id: u.id for u in users if u.player_id is not None}
    players = list(row_of)

    anchors = {
        s.user_id: s for s in (await session.execute(
            select(LeaderboardSnapshot).where(
                LeaderboardSnapshot.tenant_chat_id == chat_id,
                LeaderboardSnapshot.period_key == period,
            )
        )).scalars().all()
    } if ids else {}
    moved, gained = _movement(users, anchors)

    unlocked: dict[int, list] = {uid: [] for uid in ids}
    if players:
        for row in (await session.execute(
            select(UserTitleProgress).where(UserTitleProgress.player_id.in_(players), UserTitleProgress.unlocked.is_(True))
        )).scalars().all():
            if row.title_code in TITLE_REGISTRY:
                unlocked[row_of[row.player_id]].append(row)

    best: dict[int, list] = {uid: [] for uid in ids}
    if players:
        for row in (await session.execute(
            select(UserBestScore).where(UserBestScore.player_id.in_(players)).order_by(UserBestScore.player_id, UserBestScore.pp.desc())
        )).scalars().all():
            best[row_of[row.player_id]].append(row)

    people = []
    for u in users:
        card = person(
            u,
            titles=[row.title_code for row in unlocked[u.id]],
            top=[_play(row) for row in best[u.id][:TOP]],
            moved=moved[u.id],
            gained=gained[u.id],
            was=_was(anchors.get(u.id)),
            you=False,
        )
        card["earned"] = {row.title_code: stamp(row.unlocked_at) for row in unlocked[u.id] if row.unlocked_at}
        people.append(card)
    people.sort(key=lambda p: p["pp"], reverse=True)

    live = []
    if players:
        attempts = (await session.execute(
            select(UserMapAttempt)
            .where(UserMapAttempt.player_id.in_(players), UserMapAttempt.played_at >= now - LIVE_FOR)
            .order_by(UserMapAttempt.played_at.desc())
            .limit(LIVE)
        )).scalars().all()
        for row in attempts:
            live.append({"who": row_of[row.player_id], "passed": row.passed is not False, **_play(row, when=row.played_at)})
        from services.render_farm import witnessed

        for row in await witnessed.unconfirmed(session, players, attempts, most=LIVE, now=now):
            live.append({"who": row_of[row.player_id], "passed": bool(row.passed), **witnessed.said(row)})
        live.sort(key=lambda play: play["at"] or 0, reverse=True)
        del live[LIVE:]

    happened = []
    since = now - HAPPENED
    for uid, rows in best.items():
        baseline = naive(by_id[uid].best_scores_baseline_at)
        if baseline is None:
            continue
        for place, row in enumerate(rows, 1):
            made = naive(row.created_at)
            if made and made >= since and made > baseline + BASELINE_GRACE:
                happened.append({"who": uid, "kind": "top_play", "place": place, "at": stamp(row.created_at), "play": _play(row)})
    for uid, rows in unlocked.items():
        for row in rows:
            opened = naive(row.unlocked_at)
            if opened and opened >= since and row.title_code != "registered":
                happened.append({"who": uid, "kind": "title", "title": row.title_code, "at": stamp(row.unlocked_at)})
    week_began = stamp(period_start_utc(period))
    for p in people:
        climbed = p["moved"][0]
        if climbed > 0:
            place = 1 + sum(1 for other in people if other["pp"] > p["pp"])
            happened.append({"who": p["id"], "kind": "climb", "board": DELTA_CATEGORIES[0], "from": place + climbed, "to": place, "at": week_began})
    happened.sort(key=lambda h: h["at"] or 0, reverse=True)

    body = {
        "chat": chat_id,
        "week": week_number(period),
        "week_began": stamp(period_start_utc(period)),
        "collecting": not anchors,
        "people": people,
        "live": live,
        "happened": happened[:60],
        "titles": titles_catalogue(),
        "title_holders": await (title_holders(session) if given else held_titles(session)),
        "at": stamp(now),
    }
    return body, {u.id: u.telegram_id for u in users}

GATHERED_KEEP = 30.0
_gathered_cache = TTLCache(maxsize=200, ttl=GATHERED_KEEP)
OWN_KEEP = 30.0
_own_cache = TTLCache(maxsize=2000, ttl=OWN_KEEP)
_gathering: dict[Any, asyncio.Lock] = {}

def forget_gathered() -> None:
    _gathered_cache.clear()
    _own_cache.clear()
    _gathering.clear()

async def gather_shared(session, chat_id: int, viewer: int) -> dict[str, Any]:
    kept = _gathered_cache.get(chat_id)
    if kept is None:
        async with _gathering.setdefault(chat_id, asyncio.Lock()):
            kept = _gathered_cache.get(chat_id)
            if kept is None:
                kept = await _gather(session, chat_id, None)
                _gathered_cache[chat_id] = kept
    body, owners = kept
    return {**body, "people": [{**card, "you": owners.get(card["id"]) == viewer} for card in body["people"]]}

class _ServerRow:
    chat_id = None

    def __init__(self, player: Player) -> None:
        self._player = player
        self.id = -int(player.id)

    @property
    def player_id(self) -> int:
        return self._player.id

    def __getattr__(self, name: str) -> Any:
        return getattr(self._player, name, None)

def _freshest_row(rows: list) -> Any:
    return max(rows, key=lambda row: (naive(row.last_api_update) or datetime.min, row.id))

async def _gather_server(session, now: Optional[datetime], chat_id: Optional[int] = None) -> tuple[dict[str, Any], dict[int, tuple[Optional[int], int]]]:
    from services.dossier_accounts import authenticated_player
    from services.render_farm import invites

    given = now is not None
    now = naive(now) or utcnow()
    period = current_period_key(now)
    linked = invites.linked_players()
    eligibility = [exists().where(User.player_id == Player.id), authenticated_player()]
    if linked:
        eligibility.append(Player.id.in_(linked))
    all_players = (await session.execute(
        select(Player).where(Player.osu_user_id.isnot(None), or_(*eligibility))
    )).scalars().all()
    if not all_players:
        return {
            "chat": chat_id,
            "week": week_number(period),
            "week_began": stamp(period_start_utc(period)),
            "collecting": False,
            "people": [],
            "live": [],
            "happened": [],
            "titles": titles_catalogue(),
            "title_holders": await (title_holders(session) if given else held_titles(session)),
            "at": stamp(now),
        }, {}

    player_map = {p.id: p for p in all_players}
    user_rows = (await session.execute(
        select(User).where(User.player_id.in_(list(player_map)), User.osu_user_id.isnot(None))
    )).scalars().all()
    grouped: dict[int, list] = {}
    chat_users: list[User] = []
    chat_by_player: dict[int, User] = {}
    for u in user_rows:
        grouped.setdefault(u.player_id, []).append(u)
        if chat_id is not None and u.chat_id == chat_id:
            chat_users.append(u)
            chat_by_player[u.player_id] = u

    anchors = {
        s.user_id: s for s in (await session.execute(
            select(LeaderboardSnapshot).where(
                LeaderboardSnapshot.tenant_chat_id == chat_id,
                LeaderboardSnapshot.period_key == period,
            )
        )).scalars().all()
    } if chat_id is not None and chat_users else {}
    moved_chat, gained_chat = _movement(chat_users, anchors) if chat_users else ({}, {})

    chosen_rows = []
    outside_ids: set[int] = set()
    for pid, p in player_map.items():
        if pid in chat_by_player:
            chosen_rows.append(chat_by_player[pid])
        else:
            rows = grouped.get(pid)
            chosen = _freshest_row(rows) if rows else _ServerRow(p)
            chosen_rows.append(chosen)
            outside_ids.add(chosen.id)

    by_id = {u.id: u for u in chosen_rows}
    row_of = {u.player_id: u.id for u in chosen_rows}
    players = list(row_of)

    unlocked: dict[int, list] = {u.id: [] for u in chosen_rows}
    for row in (await session.execute(
        select(UserTitleProgress).where(UserTitleProgress.player_id.in_(players), UserTitleProgress.unlocked.is_(True))
    )).scalars().all():
        if row.title_code in TITLE_REGISTRY:
            unlocked[row_of[row.player_id]].append(row)

    best: dict[int, list] = {u.id: [] for u in chosen_rows}
    for row in (await session.execute(
        select(UserBestScore).where(UserBestScore.player_id.in_(players)).order_by(UserBestScore.player_id, UserBestScore.pp.desc())
    )).scalars().all():
        best[row_of[row.player_id]].append(row)

    outside_pids = [u.player_id for u in chosen_rows if u.id in outside_ids and u.player_id is not None]
    outside_anchors: dict[int, PlayerSnapshot] = {}
    if outside_pids:
        week_day = naive(period_start_utc(period)).date().isoformat()
        snaps = (await session.execute(
            select(PlayerSnapshot)
            .where(PlayerSnapshot.player_id.in_(outside_pids))
            .order_by(PlayerSnapshot.player_id, PlayerSnapshot.captured_at)
        )).scalars().all()
        before_week: dict[int, PlayerSnapshot] = {}
        in_week: dict[int, PlayerSnapshot] = {}
        for snap in snaps:
            if snap.period_key >= week_day:
                in_week.setdefault(snap.player_id, snap)
            else:
                before_week[snap.player_id] = snap
        for pid in outside_pids:
            anchor = in_week.get(pid) or before_week.get(pid)
            if anchor is not None:
                outside_anchors[pid] = anchor

    people = []
    for u in chosen_rows:
        outside = u.id in outside_ids
        if outside:
            anchor = outside_anchors.get(u.player_id)
            gained_row = [
                round(float(grown), 2) if (grown := delta_for(u, anchor, key)) else 0.0
                for key in DELTA_CATEGORIES
            ] if anchor is not None else [0.0] * len(DELTA_CATEGORIES)
        else:
            gained_row = gained_chat.get(u.id, [0.0] * len(DELTA_CATEGORIES))
        card = person(
            u,
            titles=[row.title_code for row in unlocked[u.id]],
            top=[_play(row) for row in best[u.id][:TOP]],
            moved=moved_chat.get(u.id, [0] * len(DELTA_CATEGORIES)),
            gained=gained_row,
            was=_was(anchors.get(u.id)) if not outside else None,
            you=False,
        )
        card["earned"] = {row.title_code: stamp(row.unlocked_at) for row in unlocked[u.id] if row.unlocked_at}
        card["outside"] = outside
        people.append(card)
    people.sort(key=lambda p: p["pp"], reverse=True)

    live = []
    attempts = (await session.execute(
        select(UserMapAttempt)
        .where(UserMapAttempt.player_id.in_(players), UserMapAttempt.played_at >= now - LIVE_FOR)
        .order_by(UserMapAttempt.played_at.desc())
        .limit(LIVE)
    )).scalars().all()
    for row in attempts:
        live.append({"who": row_of[row.player_id], "passed": row.passed is not False, **_play(row, when=row.played_at)})
    from services.render_farm import witnessed

    for row in await witnessed.unconfirmed(session, players, attempts, most=LIVE, now=now):
        live.append({"who": row_of[row.player_id], "passed": bool(row.passed), **witnessed.said(row)})
    live.sort(key=lambda play: play["at"] or 0, reverse=True)
    del live[LIVE:]

    happened = []
    since = now - HAPPENED
    for uid, rows in best.items():
        baseline = naive(getattr(by_id[uid], "best_scores_baseline_at", None))
        if baseline is None:
            continue
        for place, row in enumerate(rows, 1):
            made = naive(row.created_at)
            if made and made >= since and made > baseline + BASELINE_GRACE:
                happened.append({"who": uid, "kind": "top_play", "place": place, "at": stamp(row.created_at), "play": _play(row)})
    for uid, rows in unlocked.items():
        for row in rows:
            opened = naive(row.unlocked_at)
            if opened and opened >= since and row.title_code != "registered":
                happened.append({"who": uid, "kind": "title", "title": row.title_code, "at": stamp(row.unlocked_at)})
    week_began = stamp(period_start_utc(period))
    chat_cards = [p for p in people if not p["outside"]]
    for p in chat_cards:
        climbed = p["moved"][0]
        if climbed > 0:
            place = 1 + sum(1 for other in chat_cards if other["pp"] > p["pp"])
            happened.append({"who": p["id"], "kind": "climb", "board": DELTA_CATEGORIES[0], "from": place + climbed, "to": place, "at": week_began})
    happened.sort(key=lambda h: h["at"] or 0, reverse=True)

    body = {
        "chat": chat_id,
        "week": week_number(period),
        "week_began": week_began,
        "collecting": bool(chat_id is not None and chat_users and not anchors),
        "people": people,
        "live": live,
        "happened": happened[:60],
        "titles": titles_catalogue(),
        "title_holders": await (title_holders(session) if given else held_titles(session)),
        "at": stamp(now),
    }
    owners = {u.id: (player_map[u.player_id].telegram_id, u.player_id) for u in chosen_rows}
    return body, owners

async def gather_server(session, viewer: int, me: Optional[int] = None, *, now: Optional[datetime] = None, chat_id: Optional[int] = None) -> dict[str, Any]:
    body, owners = await _gather_server(session, now, chat_id=chat_id)
    return {
        **body,
        "people": [
            {**card, "you": (owners.get(card["id"], (None, None))[1] == me if me is not None else False) or (bool(viewer) and owners.get(card["id"], (None, None))[0] == viewer)}
            for card in body["people"]
        ],
    }

async def gather_server_shared(session, viewer: int, me: Optional[int] = None, *, chat_id: Optional[int] = None) -> dict[str, Any]:
    key = ("server", chat_id)
    kept = _gathered_cache.get(key)
    if kept is None:
        async with _gathering.setdefault(key, asyncio.Lock()):
            kept = _gathered_cache.get(key)
            if kept is None:
                kept = await _gather_server(session, None, chat_id=chat_id)
                _gathered_cache[key] = kept
    body, owners = kept
    return {
        **body,
        "people": [
            {**card, "you": (owners.get(card["id"], (None, None))[1] == me if me is not None else False) or (bool(viewer) and owners.get(card["id"], (None, None))[0] == viewer)}
            for card in body["people"]
        ],
    }

HOLDERS_KEEP = 60.0
_holders_cache = TTLCache(maxsize=1, ttl=HOLDERS_KEEP)

def forget_holders() -> None:
    _holders_cache.clear()

async def held_titles(session) -> dict[str, Any]:
    kept = _holders_cache.get("all")
    if kept is None:
        kept = await title_holders(session)
        _holders_cache["all"] = kept
    return kept

async def title_holders(session) -> dict[str, Any]:
    from services.dossier_accounts import authenticated_player
    from services.render_farm import invites

    linked = invites.linked_players()
    eligibility = [exists().where(User.player_id == Player.id), authenticated_player()]
    if linked:
        eligibility.append(Player.id.in_(linked))
    everyone = {
        player_id for (player_id,) in (await session.execute(
            select(Player.id).where(Player.osu_user_id.isnot(None), or_(*eligibility))
        )).all()
    }
    held: dict[str, set] = {}
    for code, player_id in (await session.execute(
        select(UserTitleProgress.title_code, UserTitleProgress.player_id).where(UserTitleProgress.unlocked.is_(True))
    )).all():
        if code in TITLE_REGISTRY and player_id in everyone:
            held.setdefault(code, set()).add(player_id)
    return {"players": len(everyone), "held": {code: len(who) for code, who in sorted(held.items())}}

async def chosen(session, viewer: int, chat_id: Optional[int] = None):
    rows = (await session.execute(
        select(User).where(User.telegram_id == viewer, User.osu_user_id.isnot(None))
    )).scalars().all()
    if not rows:
        return None
    picked = next((u for u in rows if u.chat_id == chat_id), None) if chat_id is not None else None
    return picked or max(rows, key=lambda u: naive(u.last_api_update or u.updated_at) or datetime.min)

WORN = "worn"
NOT_REGISTERED = "not registered"
NOT_UNLOCKED = "not unlocked"

async def wear(session, viewer: int, chat_id: Optional[int], code: Optional[str], *, player_id: Optional[int] = None) -> str:
    from services.render_farm.videos import player_of

    billing_player = await session.get(Player, player_id) if player_id is not None else await player_of(session, viewer)
    mine = await chosen(session, viewer, chat_id) if viewer else None
    return await wear_profile_title(session, mine or billing_player, code, billing_player=billing_player)


async def wear_profile_title(session, mine, code: Optional[str], *, billing_player: Optional[Player]) -> str:
    if mine is None:
        return NOT_REGISTERED
    pid = mine.player_id
    if code is not None:
        unlocked = set((await session.execute(
            select(UserTitleProgress.title_code).where(UserTitleProgress.player_id == pid, UserTitleProgress.unlocked.is_(True))
        )).scalars().all())
        if code not in unlocked or code not in TITLE_REGISTRY:
            return NOT_UNLOCKED
    mine.active_title_code = code
    if pid is not None:
        player_row = mine if isinstance(mine, Player) else await session.get(Player, pid)
        if player_row is not None:
            player_row.active_title_code = code
        linked_users = (await session.execute(
            select(User).where(User.player_id == pid)
        )).scalars().all()
        for linked_user in linked_users:
            linked_user.active_title_code = code
    if billing_player is not None:
        from services.render_farm import billing, subscriptions

        await subscriptions.hide_title(session, billing_player.id, creator=billing_player.osu_user_id in billing.CREATORS)
    await session.commit()
    forget_gathered()
    from services.render_farm import players as roster_players

    roster_players.forget_everyone()
    return WORN

async def own(session, viewer: int, chat_id: Optional[int] = None, *, now: Optional[datetime] = None) -> Optional[dict[str, Any]]:
    mine = await chosen(session, viewer, chat_id)
    if mine is None:
        return None
    return await _profile(session, mine, you=True, now=now)

async def own_kept(session, viewer: int, chat_id: Optional[int] = None) -> Optional[dict[str, Any]]:
    key = (viewer, chat_id)
    kept = _own_cache.get(key)
    if kept is not None:
        return kept
    made = await own(session, viewer, chat_id)
    if made is not None:
        _own_cache[key] = made
    return made

async def someone(session, user_id: int, chat_id: int, viewer: int, *, now: Optional[datetime] = None) -> Optional[dict[str, Any]]:
    found = (await session.execute(
        select(User).where(User.id == user_id, User.chat_id == chat_id, User.osu_user_id.isnot(None))
    )).scalars().first()
    if found is None:
        return None
    return await _profile(session, found, you=found.telegram_id == viewer, now=now)

APP_PROFILE_MOST = 400_000

def shared_card(user) -> Optional[dict[str, Any]]:
    raw = getattr(user, "app_profile", None)
    if not raw:
        return None
    try:
        card = json.loads(raw)
    except (ValueError, TypeError):
        return None
    return card if isinstance(card, dict) else None

async def keep_card(session, telegram_id: int, card: dict[str, Any], *, now: Optional[datetime] = None, player_id: Optional[int] = None) -> int:
    raw = json.dumps(card, ensure_ascii=False, separators=(",", ":"))
    if len(raw) > APP_PROFILE_MOST:
        raise ValueError("the card is too large")
    rows = (await session.execute(select(User).where(User.telegram_id == telegram_id, User.osu_user_id.isnot(None)))).scalars().all() if telegram_id else []
    if not rows and player_id is not None:
        from db.models.player import Player

        alone = await session.get(Player, player_id)
        rows = [alone] if alone is not None else []
    moment = naive(now) or utcnow()
    for row in rows:
        row.app_profile = raw
        row.app_profile_at = moment
    await session.commit()
    forget_gathered()
    return len(rows)

async def _profile(session, mine, *, you: bool, now: Optional[datetime] = None) -> dict[str, Any]:
    progress = [
        row for row in (await session.execute(
            select(UserTitleProgress).where(UserTitleProgress.player_id == mine.player_id)
        )).scalars().all()
        if row.title_code in TITLE_REGISTRY
    ]
    held = [row for row in progress if row.unlocked]
    titles = [row.title_code for row in held]
    top = (await session.execute(
        select(UserBestScore).where(UserBestScore.player_id == mine.player_id).order_by(UserBestScore.pp.desc()).limit(TOP)
    )).scalars().all()
    recent = (await session.execute(
        select(UserMapAttempt)
        .where(UserMapAttempt.player_id == mine.player_id, UserMapAttempt.played_at.isnot(None))
        .order_by(UserMapAttempt.played_at.desc())
        .limit(RECENT)
    )).scalars().all()
    body = person(
        mine,
        titles=titles,
        top=[_play(row) for row in top],
        moved=[0] * len(DELTA_CATEGORIES),
        gained=[0.0] * len(DELTA_CATEGORIES),
        you=you,
    )
    body["recent"] = [{"passed": row.passed is not False, **_play(row, when=row.played_at)} for row in recent]
    from services.render_farm import witnessed

    for row in await witnessed.unconfirmed(session, [mine.player_id], recent, most=RECENT, now=now):
        body["recent"].append({"passed": bool(row.passed), **witnessed.said(row)})
    body["recent"].sort(key=lambda play: play["at"] or 0, reverse=True)
    del body["recent"][RECENT:]
    body["title_dates"] = {row.title_code: stamp(row.unlocked_at) for row in held if row.unlocked_at}
    body["title_progress"] = {row.title_code: int(row.current_value or 0) for row in progress}
    weeks = (await session.execute(
        select(LeaderboardSnapshot)
        .where(LeaderboardSnapshot.user_id == mine.id)
        .order_by(LeaderboardSnapshot.captured_at)
    )).scalars().all() if (getattr(mine, "id", 0) or 0) > 0 else []
    player_snaps = (await session.execute(
        select(PlayerSnapshot)
        .where(PlayerSnapshot.player_id == mine.player_id)
        .order_by(PlayerSnapshot.captured_at)
    )).scalars().all() if mine.player_id is not None else []
    history_by_day: dict[str, dict[str, Any]] = {}
    for s in weeks[-26:]:
        day_key = naive(s.captured_at).date().isoformat() if s.captured_at else s.period_key
        history_by_day[day_key] = {
            "week": s.period_key,
            "at": stamp(s.captured_at),
            "pp": float(s.player_pp or 0.0),
            "accuracy": float(s.accuracy or 0.0),
            "plays": int(s.play_count or 0),
            "hours": int((s.play_time or 0) // 3600),
            "rank": 0,
            "country_rank": 0,
        }
    for s in player_snaps[-90:]:
        day_key = naive(s.captured_at).date().isoformat() if s.captured_at else s.period_key
        if day_key in history_by_day:
            if s.global_rank and not history_by_day[day_key].get("rank"):
                history_by_day[day_key]["rank"] = int(s.global_rank)
            if s.country_rank and not history_by_day[day_key].get("country_rank"):
                history_by_day[day_key]["country_rank"] = int(s.country_rank)
        else:
            history_by_day[day_key] = {
                "week": s.period_key,
                "at": stamp(s.captured_at),
                "pp": float(s.player_pp or 0.0),
                "accuracy": float(s.accuracy or 0.0),
                "plays": int(s.play_count or 0),
                "hours": int((s.play_time or 0) // 3600),
                "rank": int(s.global_rank or 0),
                "country_rank": int(s.country_rank or 0),
            }
    body["history"] = sorted(history_by_day.values(), key=lambda point: point["at"] or 0)[-90:]
    since = (now or utcnow()) - timedelta(days=ACTIVITY_DAYS)
    played = (await session.execute(
        select(UserMapAttempt.played_at)
        .where(UserMapAttempt.player_id == mine.player_id, UserMapAttempt.played_at.isnot(None), UserMapAttempt.played_at >= since)
    )).all()
    days: dict[str, int] = {}
    for (moment,) in played:
        day = naive(moment).date().isoformat()
        days[day] = days.get(day, 0) + 1
    body["activity"] = [{"day": day, "n": n} for day, n in sorted(days.items())]
    body["card"] = shared_card(mine)
    body["card_at"] = stamp(mine.app_profile_at) if getattr(mine, "app_profile_at", None) else None
    return body

def friends_from(raw: Any) -> list[dict[str, Any]]:
    if isinstance(raw, dict):
        raw = raw.get("friends") or raw.get("users") or []
    out = []
    for item in raw or []:
        if not isinstance(item, dict):
            continue
        user = item.get("target") if isinstance(item.get("target"), dict) else item
        stats = user.get("statistics") or {}
        rulesets = user.get("statistics_rulesets") or {}
        if not stats and isinstance(rulesets.get("osu"), dict):
            stats = rulesets["osu"]
        seen = user.get("last_visit")
        seen_at = None
        if isinstance(seen, str):
            try:
                seen_at = stamp(datetime.fromisoformat(seen.replace("Z", "+00:00")))
            except ValueError:
                seen_at = None
        country = user.get("country_code") or (user.get("country") or {}).get("code") or ""
        out.append({
            "osu_id": user.get("id"),
            "name": user.get("username") or "",
            "country": str(country).upper(),
            "pp": round_pp(stats.get("pp") or 0),
            "rank": int(stats.get("global_rank") or 0),
            "online": bool(user.get("is_online")),
            "seen": seen_at,
            "avatar": user.get("avatar_url") or "",
            "cover": (user.get("cover") or {}).get("url") or "",
            "supporter": bool(user.get("is_supporter")),
            "support_level": int(user.get("support_level") or 0),
            "mutual": bool(item.get("mutual")) if "target" in item else False,
        })
    out.sort(key=lambda f: (not f["online"], -(f["seen"] or 0), f["name"].lower()))
    return out
