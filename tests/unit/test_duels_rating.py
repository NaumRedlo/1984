from datetime import datetime, timedelta

import pytest
import pytest_asyncio
from sqlalchemy import func, select
from sqlalchemy.ext.asyncio import async_sessionmaker, create_async_engine
from sqlalchemy.pool import NullPool

import db.models
from db.database import Base
from db.models.duel import Duel, DuelGlicko, DuelParticipant, DuelRatingChange, DuelRatingResult
from db.models.player import Player
from services.duels import glicko, rating

def test_glickmans_own_example_comes_out_right():
    player = glicko.Rating(1500, 200, 0.06)
    games = [glicko.Game(glicko.Rating(1400, 30), 1), glicko.Game(glicko.Rating(1550, 100), 0), glicko.Game(glicko.Rating(1700, 300), 0)]
    after = glicko.update(player, games)
    assert after.rating == pytest.approx(1464.06, abs=0.02)
    assert after.rd == pytest.approx(151.52, abs=0.02)
    assert after.sigma == pytest.approx(0.059996, abs=0.000001)

def test_the_order_of_games_does_not_matter_and_rd_never_passes_its_ceiling():
    player = glicko.Rating(1500, 200, 0.06)
    games = [glicko.Game(glicko.Rating(1400, 30), 1), glicko.Game(glicko.Rating(1550, 100), 0), glicko.Game(glicko.Rating(1700, 300), 0)]
    assert glicko.update(player, games) == glicko.update(player, list(reversed(games)))
    rested = glicko.idle(glicko.Rating(1500, 340, 0.06), 1000)
    assert rested.rd == 350 and rested.rating == 1500
    assert glicko.idle(glicko.Rating(1500, 50, 0.06), 4).rd == pytest.approx(glicko.SCALE * ((50 / glicko.SCALE) ** 2 + 4 * 0.06 ** 2) ** 0.5)

def test_big_gaps_and_equal_players_stay_numbers():
    equal = glicko.update(glicko.Rating(), [glicko.Game(glicko.Rating(), 1)])
    assert equal.rating > 1500 and equal.rd < 350
    upset = glicko.update(glicko.Rating(800, 50), [glicko.Game(glicko.Rating(2900, 50), 1)])
    assert upset.rating > 800
    assert glicko.closeness(1500, 1500) == pytest.approx(0.5)

NOW = datetime(2026, 10, 23, 12, 30, 0)

@pytest_asyncio.fixture
async def factory(tmp_path):
    engine = create_async_engine(f"sqlite+aiosqlite:///{tmp_path / 'rating.db'}", poolclass=NullPool)
    async with engine.begin() as conn:
        await conn.run_sync(Base.metadata.create_all)
    made = async_sessionmaker(engine, expire_on_commit=False)
    async with made() as session:
        session.add_all([Player(id=n, osu_user_id=100 + n, osu_username=f"p{n}") for n in (1, 2, 3)])
        await session.commit()
    yield made
    await engine.dispose()

async def _series(factory, number, first, second, winner, reason="played", mode="rated", at=NOW):
    async with factory() as session:
        duel = Duel(id=f"d{number}", mode=mode, state="COMPLETED", rules_version="duels-v1", seed="s", winner_id=winner)
        session.add(duel)
        await session.flush()
        people = [DuelParticipant(duel_id=duel.id, player_id=first, osu_user_id=100 + first, side="A"),
                  DuelParticipant(duel_id=duel.id, player_id=second, osu_user_id=100 + second, side="B")]
        session.add_all(people)
        made = await rating.record(session, duel, people, reason, at)
        await session.commit()
        return made

async def test_only_rated_finished_series_count(factory):
    assert await _series(factory, 1, 1, 2, 1) == 2
    assert await _series(factory, 2, 1, 2, 1, mode="direct") == 0
    assert await _series(factory, 3, 1, 2, None) == 0

async def test_a_period_is_applied_once_after_it_ends_with_everyone_from_its_start(factory):
    await _series(factory, 1, 1, 2, 1)
    await _series(factory, 2, 1, 3, 3)
    period = rating.period_of(NOW)
    assert await rating.process(factory, period, NOW) == "open"
    later = rating.period_end(period) + timedelta(seconds=1)
    assert await rating.sweep(factory, later) == 1
    assert await rating.sweep(factory, later) == 0
    assert await rating.process(factory, period, later) == "done"
    async with factory() as session:
        rows = {row.player_id: row for row in (await session.scalars(select(DuelGlicko))).all()}
        assert await session.scalar(select(func.count()).select_from(DuelRatingChange)) == 3
        assert await session.scalar(select(func.count()).select_from(DuelRatingResult).where(DuelRatingResult.processed_at.is_(None))) == 0
    expected_one = glicko.update(glicko.Rating(), [glicko.Game(glicko.Rating(), 1), glicko.Game(glicko.Rating(), 0)])
    assert rows[1].rating == pytest.approx(expected_one.rating) and rows[1].calibration_count == 2
    assert rows[2].rating < 1500 < rows[3].rating

async def test_technical_results_move_the_rating_but_not_calibration(factory):
    await _series(factory, 1, 1, 2, 1, reason="disconnect")
    later = rating.period_end(rating.period_of(NOW)) + timedelta(seconds=1)
    await rating.sweep(factory, later)
    shown = await rating.standing(factory, 1, later)
    assert shown["calibrating"] and shown["played"] == 0 and shown["rating"] is None and shown["provisional"] > 1500
    assert (await rating.standing(factory, 3, later))["played"] == 0

async def test_five_natural_series_finish_calibration_and_quiet_hours_widen_rd(factory):
    for number in range(5):
        await _series(factory, number, 1, 2, 1 if number % 2 else 2, at=NOW + timedelta(hours=number))
    end = NOW + timedelta(hours=6)
    assert await rating.sweep(factory, end) == 5
    shown = await rating.standing(factory, 1, end)
    assert not shown["calibrating"] and shown["rating"] is not None
    much_later = await rating.standing(factory, 1, end + timedelta(days=60))
    assert much_later["rd"] > shown["rd"]

async def test_a_finished_duel_shows_its_players_what_it_will_do_to_their_rating(factory):
    await _series(factory, 1, 1, 2, 1)
    await _series(factory, 2, 1, 2, 1, mode="direct")
    async with factory() as session:
        won = await rating.projection(session, await session.get(Duel, "d1"), 1)
        lost = await rating.projection(session, await session.get(Duel, "d1"), 2)
        assert await rating.projection(session, await session.get(Duel, "d1"), 3) is None
        assert await rating.projection(session, await session.get(Duel, "d2"), 1) is None
    assert won["before"] == lost["before"] == 1500 and won["after"] > 1500 > lost["after"]

async def test_a_meeting_shows_both_records_and_what_happened_between_them(factory):
    await _series(factory, 1, 1, 2, 1)
    await _series(factory, 2, 1, 2, 2)
    await _series(factory, 3, 1, 3, 1)
    await _series(factory, 4, 2, 3, 3)
    async with factory() as session:
        duel = Duel(id="now", mode="rated", state="DRAFTING", rules_version="duels-v1", seed="s")
        session.add(duel)
        await session.flush()
        session.add_all([DuelParticipant(duel_id="now", player_id=1, osu_user_id=101, side="A"), DuelParticipant(duel_id="now", player_id=2, osu_user_id=102, side="B")])
        await session.commit()
        shown = await rating.meeting(session, await session.get(Duel, "now"))
    assert (shown["players"]["1"]["won"], shown["players"]["1"]["lost"]) == (2, 1)
    assert (shown["players"]["2"]["won"], shown["players"]["2"]["lost"]) == (1, 2)
    assert shown["between"] == {"1": 1, "2": 1}
    assert shown["players"]["1"]["rating"] is None


async def test_weekly_reset_clears_glicko_and_pending_results_once_per_week_while_keeping_duels(factory):
    for number in range(5):
        await _series(factory, number, 1, 2, 1, at=NOW + timedelta(hours=number))
    after_cal = NOW + timedelta(hours=6)
    await rating.sweep(factory, after_cal)
    before = await rating.standing(factory, 1, after_cal)
    assert not before["calibrating"] and before["rating"] is not None

    # First check in the same week records baseline without wiping fresh ratings.
    assert await rating.reset_weekly(factory, after_cal) == 0
    assert not (await rating.standing(factory, 1, after_cal))["calibrating"]

    # Record an unprocessed game right before the week rolls over.
    await _series(factory, 99, 1, 2, 1, at=after_cal + timedelta(minutes=10))

    # Next Monday UTC triggers weekly reset once and is idempotent on retries.
    next_week = rating.next_week_start(after_cal) + timedelta(minutes=1)
    assert await rating.reset_weekly(factory, next_week) == 2
    assert await rating.reset_weekly(factory, next_week + timedelta(hours=2)) == 0

    # Sweep after reset must not replay old pre-reset games onto reset ratings.
    assert await rating.sweep(factory, next_week + timedelta(hours=3)) == 0
    after = await rating.standing(factory, 1, next_week + timedelta(hours=3))
    assert after["calibrating"] and after["played"] == 0 and after["rating"] is None and after["provisional"] == round(glicko.START_RATING)

    # Duel archive / history remains untouched.
    async with factory() as session:
        assert await session.scalar(select(func.count()).select_from(Duel)) == 6
        assert await session.scalar(select(func.count()).select_from(DuelRatingResult).where(DuelRatingResult.processed_at.is_(None))) == 0


async def test_manual_reset_all_resets_ratings_immediately(factory):
    await _series(factory, 1, 1, 2, 1)
    later = rating.period_end(rating.period_of(NOW)) + timedelta(seconds=1)
    await rating.sweep(factory, later)
    assert (await rating.standing(factory, 1, later))["provisional"] > 1500
    assert await rating.reset_all(factory, later + timedelta(minutes=5), reason="test") == 2
    assert (await rating.standing(factory, 1, later + timedelta(minutes=5)))["provisional"] == round(glicko.START_RATING)


async def test_meeting_includes_banners_for_active_and_former_subscribers_only(factory):
    from db.models.billing import BillingSubscription

    async with factory() as session:
        p1 = await session.get(Player, 1)
        p2 = await session.get(Player, 2)
        p3 = await session.get(Player, 3)
        p1.cover_url = "https://assets.ppy.sh/user-profile-covers/101/active.jpg"
        p2.cover_url = "https://assets.ppy.sh/user-profile-covers/102/former.jpg"
        p3.cover_url = "https://assets.ppy.sh/user-profile-covers/103/free.jpg"
        # p1: active subscriber; p2: former (expired) subscriber; p3: never paid
        session.add_all([
            BillingSubscription(
                id="sub-active", player_id=1, plan_key="supporter", title="Сторонник", name="Сторонник",
                amount="100", currency="RUB", periodicity="MONTHLY", email="a@example.org",
                state="active", paid_until=datetime(2099, 1, 1),
            ),
            BillingSubscription(
                id="sub-former", player_id=2, plan_key="supporter", title="Сторонник", name="Сторонник",
                amount="100", currency="RUB", periodicity="MONTHLY", email="b@example.org",
                state="expired", paid_until=datetime(2025, 1, 1),
            ),
            BillingSubscription(
                id="sub-unpaid", player_id=3, plan_key="supporter", title="Сторонник", name="Сторонник",
                amount="100", currency="RUB", periodicity="MONTHLY", email="c@example.org",
                state="failed", paid_until=None,
            ),
        ])
        duel_a = Duel(id="m1", mode="rated", state="WAITING_PLAYERS", rules_version="duels-v1", seed="s1")
        duel_b = Duel(id="m2", mode="rated", state="WAITING_PLAYERS", rules_version="duels-v1", seed="s2")
        session.add_all([duel_a, duel_b])
        await session.flush()
        session.add_all([
            DuelParticipant(duel_id="m1", player_id=1, osu_user_id=101, side="A"),
            DuelParticipant(duel_id="m1", player_id=2, osu_user_id=102, side="B"),
            DuelParticipant(duel_id="m2", player_id=1, osu_user_id=101, side="A"),
            DuelParticipant(duel_id="m2", player_id=3, osu_user_id=103, side="B"),
        ])
        await session.commit()
        shown_ab = await rating.meeting(session, await session.get(Duel, "m1"))
        shown_ac = await rating.meeting(session, await session.get(Duel, "m2"))
    assert shown_ab["players"]["1"]["cover"] == "https://assets.ppy.sh/user-profile-covers/101/active.jpg"
    assert shown_ab["players"]["2"]["cover"] == "https://assets.ppy.sh/user-profile-covers/102/former.jpg"
    assert "cover" not in shown_ac["players"]["3"]


async def test_archive_does_not_assign_a_shared_period_delta_to_one_duel(factory):
    from services.duels import archive
    await _series(factory, 1, 1, 2, 1)
    await _series(factory, 2, 1, 3, 3)
    await _series(factory, 3, 1, 2, 1, mode="direct")
    await rating.sweep(factory, rating.period_end(rating.period_of(NOW)) + timedelta(seconds=1))
    async with factory() as session:
        for duel in await session.scalars(select(Duel)):
            duel.finalized_at = NOW
        assert not await archive.changes(session, ["d1"])
        for player in await session.scalars(select(DuelGlicko)):
            player.calibration_count = 5
        await session.flush()
        delta = await archive.changes(session, ["d1"])
        assert set(delta) == {("d1", 2)}
        assert delta["d1", 2]["after"] < delta["d1", 2]["before"]
        info = await archive.overview(session, 1)
        assert (info["total"], info["won"]) == (2, 1)
        assert info["points"] == [1500, info["rating"]]


def test_calibrated_rd_floor_and_weekly_idle_scaling():
    player = glicko.Rating(1600.0, 50.0, 0.06)
    for _ in range(30):
        player = glicko.update(player, [glicko.Game(glicko.Rating(1600.0, 50.0), 1.0)])
    assert player.rd >= glicko.RD_LEAST
    assert glicko.idle(player, 0.0) == player

    held = DuelGlicko(player_id=1, version=rating.VERSION, rating=1550.0, rd=100.0, sigma=0.06, last_period=100)
    three_days = rating.as_rating(held, 100 + 1 + 72)
    sixty_days = rating.as_rating(held, 100 + 1 + 60 * 24)
    assert three_days.rd - 100.0 < 15.0
    assert sixty_days.rd > three_days.rd > 100.0
