"""Public results for completed matches; private room and participant state stay separate."""
from sqlalchemy import and_, or_, select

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


async def summaries(session, duels):
    people = (await session.scalars(select(DuelParticipant).where(
        DuelParticipant.duel_id.in_([duel.id for duel in duels])).order_by(DuelParticipant.side))).all()
    names = await _names(session, [person.player_id for person in people])
    sides = {}
    for person in people:
        sides.setdefault(person.duel_id, []).append({"player": person.player_id, "side": person.side,
                                                    "name": names.get(person.player_id), "osu_id": person.osu_user_id})
    return [{"id": duel.id, "mode": duel.mode, "state": duel.state, "wins": {"A": duel.wins_a, "B": duel.wins_b},
             "winner": duel.winner_id, "finished_at": _stamp(duel.finalized_at), "players": sides.get(duel.id, [])}
            for duel in duels]


async def page(session, before):
    query = select(Duel).where(Duel.state == states.COMPLETED, Duel.finalized_at.is_not(None))
    if before is not None:
        cursor = await completed(session, before)
        query = query.where(or_(Duel.finalized_at < cursor.finalized_at,
                                and_(Duel.finalized_at == cursor.finalized_at, Duel.id < cursor.id)))
    duels = (await session.scalars(query.order_by(Duel.finalized_at.desc(), Duel.id.desc()).limit(PAGE_SIZE + 1))).all()
    return {"duels": await summaries(session, duels[:PAGE_SIZE]),
            "next": duels[PAGE_SIZE - 1].id if len(duels) > PAGE_SIZE else None}


async def result(session, duel_id):
    duel = await completed(session, duel_id)
    people = await _participants(session, duel.id)
    rounds = await series.round_results(session, duel.id, people)
    revisions = await session.execute(select(DuelPoolEntry.slot, DuelMapRevision.title)
                                      .join(DuelPool, DuelPool.id == DuelPoolEntry.pool_id)
                                      .join(DuelMapRevision, and_(DuelMapRevision.beatmap_id == DuelPoolEntry.beatmap_id,
                                                                  DuelMapRevision.hash == DuelPoolEntry.revision_hash))
                                      .where(DuelPool.duel_id == duel.id))
    titles = dict(revisions.all())
    for item in rounds:
        item["title"] = titles.get(item["slot"])
    return {"rounds": rounds}
