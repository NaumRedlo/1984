"""Validation of official osu!lazer realtime room results."""

from datetime import datetime
from typing import Any

from services.duels.verifier import ALLOWED_TB, Expected, Verdict, _mods, _moment


def judge(item: dict[str, Any], expected: Expected, room_id: int) -> Verdict:
    reasons = []
    if item.get("room_id") != room_id:
        reasons.append("room")
    if item.get("ruleset_id") != 0:
        reasons.append("mode")
    if item.get("beatmap_id") != expected.beatmap_id:
        reasons.append("beatmap")
    started = _moment((item.get("details") or {}).get("started_at"))
    if started is None or started < expected.started_after:
        reasons.append("started_before_command")
    if reasons:
        return Verdict("invalid", reasons)
    scores = item.get("scores")
    if not isinstance(scores, list):
        return Verdict("pending", ["scores_missing"])
    if any(not isinstance(score, dict) or not isinstance(score.get("user_id"), int) for score in scores):
        return Verdict("invalid", ["malformed_score"])
    players = [score["user_id"] for score in scores]
    if len(players) != len(set(players)) or set(players) - expected.players:
        return Verdict("invalid", ["stranger_or_duplicate"])
    if set(players) != expected.players:
        return Verdict("incomplete", ["missing_player"])
    verdict = Verdict("valid")
    for score in scores:
        user = score["user_id"]
        mods = _mods(score.get("mods"))
        # Mod settings affect gameplay; only the default settings are supported.
        if any(isinstance(mod, dict) and mod.get("settings") for mod in score.get("mods") or []):
            reasons.append(f"mod_settings:{user}")
        if "NF" not in mods:
            reasons.append(f"no_fail:{user}")
        elif expected.tiebreak and mods not in ALLOWED_TB:
            reasons.append(f"mods:{user}")
        elif not expected.tiebreak and mods != set(expected.mods):
            reasons.append(f"mods:{user}")
        if score.get("room_id") != room_id or score.get("playlist_item_id") != item.get("id"):
            reasons.append(f"score_room:{user}")
        if score.get("ruleset_id") != 0 or score.get("beatmap_id") != expected.beatmap_id:
            reasons.append(f"score_map:{user}")
        value = score.get("total_score")
        if not isinstance(value, int) or isinstance(value, bool) or value < 0:
            return Verdict("incomplete", ["score_missing"])
        verdict.scores[user] = value
        verdict.mods[user] = sorted(mods)
        verdict.details[user] = {"accuracy": score.get("accuracy"), "max_combo": score.get("max_combo"),
                                 "statistics": score.get("statistics") or {}}
    if reasons:
        return Verdict("invalid", reasons, verdict.scores, verdict.mods)
    first, second = sorted(verdict.scores.items(), key=lambda pair: -pair[1])
    if first[1] == second[1]:
        verdict.state = "tie"
    else:
        verdict.winner = first[0]
    return verdict


async def handle(factory, osu, kind: str, command: dict[str, Any]) -> None:
    from services.duels import rooms, series
    from sqlalchemy import select
    from db.models.duel import Duel, DuelAttempt, DuelRoom
    from services.duels import states

    duel_id = command["payload"]["duel"]
    async with factory() as session:
        room = await session.scalar(select(DuelRoom).where(DuelRoom.duel_id == duel_id, DuelRoom.status == "open"))
    if kind == "setup_round":
        async with factory() as session:
            duel = await session.get(Duel, duel_id)
            attempt = await session.get(DuelAttempt, command["payload"]["attempt"])
            if duel is None or duel.state != states.ROUND_SETUP or attempt is None:
                return
            if attempt.round_id != command["payload"]["round"]:
                return
            latest = await session.scalar(select(DuelAttempt.id).where(DuelAttempt.round_id == attempt.round_id)
                                          .order_by(DuelAttempt.attempt_no.desc()))
            if latest != attempt.id:
                return
        await series.round_configured(factory, duel_id)
    elif kind == "verify_round":
        await _poll_one(factory, osu, duel_id)
    elif kind == "close_room" and room is not None:
        await rooms.closed(factory, room.id)


async def poll(factory, osu) -> None:
    from sqlalchemy import select
    from db.models.duel import Duel
    from services.duels import states

    async with factory() as session:
        ids = list((await session.scalars(select(Duel.id).where(
            Duel.client == "lazer", Duel.state.in_([states.WAITING_PLAYERS, states.WAITING_READY, states.STARTING, states.PLAYING, states.VERIFYING])
        ))).all())
    for duel_id in ids:
        await _poll_one(factory, osu, duel_id)


async def _poll_one(factory, osu, duel_id: str) -> None:
    from datetime import timedelta
    from sqlalchemy import select
    from db.models.duel import Duel, DuelAttempt, DuelParticipant, DuelPool, DuelPoolEntry, DuelRoom, DuelRound
    from services.duels import series, states
    from services.duels.generator import SLOT_MODS

    async with factory() as session:
        duel = await session.get(Duel, duel_id)
        room = await session.scalar(select(DuelRoom).where(DuelRoom.duel_id == duel_id, DuelRoom.status == "open"))
        if duel is None or room is None:
            return
        state, room_id = duel.state, abs(int(room.match_id))
        people = list((await session.scalars(select(DuelParticipant).where(DuelParticipant.duel_id == duel_id))).all())
        if state != states.WAITING_PLAYERS:
            current = await session.scalar(select(DuelRound).where(DuelRound.duel_id == duel_id).order_by(DuelRound.ordinal.desc()))
            if current is None:
                return
            attempt = await session.scalar(select(DuelAttempt).where(DuelAttempt.round_id == current.id).order_by(DuelAttempt.attempt_no.desc()))
            entry = await session.scalar(select(DuelPoolEntry).join(DuelPool, DuelPool.id == DuelPoolEntry.pool_id).where(
                DuelPool.duel_id == duel_id, DuelPoolEntry.slot == current.slot))
            if attempt is None or entry is None or attempt.commanded_at is None:
                return
            attempt_id = attempt.id
            expected = Expected(int(entry.beatmap_id), frozenset(int(p.osu_user_id) for p in people),
                                frozenset(SLOT_MODS[current.slot]), current.slot == "TB",
                                attempt.commanded_at - timedelta(seconds=10))
    data = await _history(osu, room_id)
    if data is None:
        return
    if state == states.WAITING_PLAYERS:
        seated = set()
        for event in data.get("events", []):
            user = event.get("user_id")
            if event.get("event_type") == "player_joined":
                seated.add(user)
            elif event.get("event_type") in ("player_left", "player_kicked"):
                seated.discard(user)
        if {int(p.osu_user_id) for p in people}.issubset(seated):
            await series.players_present(factory, duel_id)
        return
    # Lazer hosts start games inside osu!, without a Bancho ready command.
    # The item may have been queued long before play. Prefer the actual event.
    starts = {e.get("playlist_item_id"): e.get("created_at") for e in data["events"]
              if e.get("event_type") == "game_started" and e.get("playlist_item_id") is not None}
    matches = []
    for item in data["playlist_items"]:
        if (item.get("id") not in starts or item.get("room_id") != room_id
                or item.get("ruleset_id") != 0 or item.get("beatmap_id") != expected.beatmap_id):
            continue
        details = item.get("details") or {}
        stamp = starts[item["id"]] or details.get("started_at")
        if (_moment(stamp) or datetime.min) >= expected.started_after:
            matches.append({**item, "details": {**details, "started_at": stamp}})
    if state in (states.WAITING_READY, states.STARTING):
        if not matches:
            return
        shown = await series.round_started(factory, duel_id, room_id, lazer_attempt=attempt_id)
        if not shown or shown["state"] != states.PLAYING:
            return
        state = states.PLAYING
    completed = {e.get("playlist_item_id") for e in data.get("events", []) if e.get("event_type") == "game_completed"}
    candidates = [item for item in matches if item["id"] in completed]
    for item in sorted(candidates, key=lambda x: x.get("id", 0), reverse=True):
        verdict = judge(item, expected, room_id)
        if verdict.state in ("pending", "incomplete"):
            continue
        if state == states.PLAYING:
            await series.round_finished(factory, duel_id)
        await series.round_verdict(factory, duel_id, {
            "state": verdict.state, "winner": verdict.winner,
            "scores": {str(k): v for k, v in verdict.scores.items()},
            "mods": {str(k): v for k, v in verdict.mods.items()},
            "details": {str(k): v for k, v in verdict.details.items()},
            "reasons": verdict.reasons, "lazer_item": item,
        })
        return


async def _history(osu, room_id: int) -> dict[str, Any] | None:
    events, items = [], {}
    cursor = 0
    for _ in range(100):
        data = await osu.get_lazer_events(room_id, after=cursor, limit=100)
        if not isinstance(data, dict) or (data.get("room") or {}).get("id") != room_id:
            return None
        page = data.get("events")
        if not isinstance(page, list):
            return None
        events.extend(page)
        for item in data.get("playlist_items", []):
            if isinstance(item, dict) and isinstance(item.get("id"), int):
                items[item["id"]] = item
        if len(page) < 100:
            return {"events": events, "playlist_items": list(items.values())}
        next_cursor = max((event.get("id", 0) for event in page), default=cursor)
        if next_cursor <= cursor:
            return None
        cursor = next_cursor
    return None
