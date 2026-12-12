"""Public results for completed matches; private room and participant state stay separate."""
from sqlalchemy import and_, or_, select, func, tuple_

from db.models.player import Player
from db.models.duel import DuelRound, DuelRatingChange, DuelRatingResult, DuelGlicko
from services.duels import rating
from services.duels.rules import PARAMETERS
from services.duels.osu_file import revision_meta

from db.models.duel import Duel, DuelParticipant, DuelPool, DuelPoolEntry
from db.models.duel_catalog import DuelMapRevision
from services.duels import series, states
from services.duels.desk import _names
from services.duels.errors import DuelError
from services.duels.service import _participants, _stamp

PAGE_SIZE = 30


async def completed(session, duel_id):
    duel = await session.get(Duel, duel_id)
    if duel is None or duel.state != states.COMPLETED or duel.finalized_at is None:
        raise DuelError("NOT_FOUND")
    return duel


async def changes(session, ids):
    # A period delta belongs to a single match only when it was the only result.
    result, change = DuelRatingResult, DuelRatingChange
    current = result.version == rating.VERSION
    keys = select(result.player_id, result.period).where(current, result.duel_id.in_(ids))
    single = (select(result.player_id, result.period)
              .where(current, tuple_(result.player_id, result.period).in_(keys))
              .group_by(result.player_id, result.period).having(func.count() == 1))
    rows = await session.execute(
        select(result.duel_id, result.player_id, change.before, change.after)
        .join(change, and_(change.player_id == result.player_id, change.version == result.version,
                           change.period == result.period))
        .join(DuelGlicko, and_(DuelGlicko.player_id == result.player_id, DuelGlicko.version == result.version))
        .where(current, result.duel_id.in_(ids), result.processed_at.is_not(None),
               DuelGlicko.calibration_count >= PARAMETERS["calibration_series"],
               tuple_(result.player_id, result.period).in_(single)))
    return {(duel, player): {"before": round(before["rating"]), "after": round(after["rating"])}
            for duel, player, before, after in rows}


async def overview(session, viewer):
    rated = (select(Duel.id).join(DuelParticipant, DuelParticipant.duel_id == Duel.id)
             .where(DuelParticipant.player_id == viewer, Duel.state == states.COMPLETED,
                    Duel.mode == "rated", Duel.finalized_at.is_not(None), Duel.winner_id.is_not(None)))
    games = dict((await session.execute(select(Duel.winner_id, func.count()).where(
        Duel.id.in_(rated)).group_by(Duel.winner_id))).all())
    slots = await session.execute(select(DuelRound.slot, DuelRound.winner_id, func.count())
                                  .where(DuelRound.duel_id.in_(rated), DuelRound.winner_id.is_not(None))
                                  .group_by(DuelRound.slot, DuelRound.winner_id))
    counts = {}
    for slot, winner, n in slots:
        record = counts.setdefault(slot, {"won": 0, "total": 0})
        record["total"] += n
        if winner == viewer:
            record["won"] += n
    held = await session.scalar(select(DuelGlicko).where(DuelGlicko.player_id == viewer, DuelGlicko.version == rating.VERSION))
    points = []
    shown = None
    if held and held.calibration_count >= PARAMETERS["calibration_series"]:
        shown = round(held.rating)
        rows = (await session.scalars(select(DuelRatingChange).where(
            DuelRatingChange.player_id == viewer, DuelRatingChange.version == rating.VERSION)
            .order_by(DuelRatingChange.period.desc()).limit(30))).all()
        expected = shown
        for row in rows:
            if round(row.after["rating"]) != expected:
                break  # Don't join separate runs across a rating reset.
            points.append(expected)
            expected = round(row.before["rating"])
        if points:
            points.append(expected)
            points.reverse()
    return {"player": viewer, "rating": shown, "points": points, "slots": counts,
            "won": games.get(viewer, 0), "total": sum(games.values())}


async def summaries(session, duels):
    if not duels:
        return []
    ids = [duel.id for duel in duels]
    deltas = await changes(session, ids)
    covers = {}
    for duel_id, set_id in await session.execute(
            select(DuelPool.duel_id, DuelMapRevision.beatmapset_id)
            .join(DuelPoolEntry, DuelPoolEntry.pool_id == DuelPool.id)
            .join(DuelMapRevision, and_(DuelMapRevision.hash == DuelPoolEntry.revision_hash,
                                         DuelMapRevision.beatmap_id == DuelPoolEntry.beatmap_id))
            .where(DuelPool.duel_id.in_(ids), DuelPool.revealed_at.is_not(None),
                   DuelPoolEntry.used.is_(True), DuelMapRevision.beatmapset_id.is_not(None))
            .order_by(DuelPoolEntry.id)):
        covers.setdefault(duel_id, set_id)
    people = (await session.scalars(select(DuelParticipant).where(
        DuelParticipant.duel_id.in_([duel.id for duel in duels])).order_by(DuelParticipant.side))).all()
    names = await _names(session, [person.player_id for person in people])
    sides = {}
    for person in people:
        sides.setdefault(person.duel_id, []).append({"player": person.player_id, "side": person.side,
                                                    "change": deltas.get((person.duel_id, person.player_id)),
                                                    "name": names.get(person.player_id), "osu_id": person.osu_user_id})
    return [{"id": duel.id, "mode": duel.mode, "state": duel.state, "wins": {"A": duel.wins_a, "B": duel.wins_b},
             "client": duel.client, "cover_set": covers.get(duel.id),
             "winner": duel.winner_id, "finished_at": _stamp(duel.finalized_at), "players": sides.get(duel.id, [])}
            for duel in duels]


async def page(session, before, viewer=None, mode=None, query_text=""):
    query = select(Duel).where(Duel.state == states.COMPLETED, Duel.finalized_at.is_not(None))
    if mode in ("rated", "direct"):
        query = query.where(Duel.mode == mode)
    if query_text:
        matching = (select(DuelParticipant.duel_id).join(Player, Player.id == DuelParticipant.player_id)
                    .where(func.lower(Player.osu_username).contains(query_text.strip().lower()[:64], autoescape=True)))
        query = query.where(Duel.id.in_(matching))
    if before is not None:
        cursor = await completed(session, before)
        query = query.where(or_(Duel.finalized_at < cursor.finalized_at,
                                and_(Duel.finalized_at == cursor.finalized_at, Duel.id < cursor.id)))
    duels = (await session.scalars(query.order_by(Duel.finalized_at.desc(), Duel.id.desc()).limit(PAGE_SIZE + 1))).all()
    return {"overview": await overview(session, viewer) if viewer and not before else None,
            "duels": await summaries(session, duels[:PAGE_SIZE]),
            "next": duels[PAGE_SIZE - 1].id if len(duels) > PAGE_SIZE else None}


async def result(session, duel_id):
    duel = await completed(session, duel_id)
    people = await _participants(session, duel.id)
    rounds = await series.round_results(session, duel.id, people)
    pool = []
    entries = await session.execute(
        select(DuelPoolEntry, DuelMapRevision)
        .join(DuelPool, DuelPool.id == DuelPoolEntry.pool_id)
        .outerjoin(DuelMapRevision, and_(DuelMapRevision.beatmap_id == DuelPoolEntry.beatmap_id,
                                         DuelMapRevision.hash == DuelPoolEntry.revision_hash))
        .where(DuelPool.duel_id == duel.id, DuelPool.revealed_at.is_not(None)).order_by(DuelPoolEntry.id))
    for entry, revision in entries:
        title, artist, version, mapper = revision_meta(revision)
        pool.append({"slot": entry.slot, "beatmap_id": entry.beatmap_id, "title": title, "artist": artist,
                     "version": version, "mapper": mapper, "beatmapset_id": revision.beatmapset_id if revision else None,
                     "mods": entry.mods, "used": entry.used, "banned_by": entry.banned_by,
                     "stars": (entry.metrics_snapshot or {}).get("stars")})
    titles = {entry["slot"]: entry["title"] for entry in pool}
    for item in rounds:
        item["title"] = titles.get(item["slot"])
    return {"rounds": rounds, "pool": pool, "duel": (await summaries(session, [duel]))[0]}
