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

async def _series(factory, number, first, second, winner, reason="played", mode="rated", at=NOW, wins_a=0, wins_b=0):
    async with factory() as session:
        duel = Duel(id=f"d{number}", mode=mode, state="COMPLETED", rules_version="duels-v1", seed="s", winner_id=winner,
                    wins_a=wins_a, wins_b=wins_b, outcome_reason=reason, finalized_at=at)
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

async def test_series_ratings_apply_immediately_with_monotonic_periods_and_sweep_handles_legacy(factory):
    await _series(factory, 1, 1, 2, 1, at=NOW)
    await _series(factory, 2, 1, 3, 3, at=NOW)
    assert await rating.sweep(factory, NOW + timedelta(seconds=1)) == 0
    async with factory() as session:
        rows = {row.player_id: row for row in (await session.scalars(select(DuelGlicko))).all()}
        changes = (await session.scalars(select(DuelRatingChange).order_by(DuelRatingChange.id))).all()
        assert len(changes) == 4
        assert await session.scalar(select(func.count()).select_from(DuelRatingResult).where(DuelRatingResult.processed_at.is_(None))) == 0
    step1 = glicko.update(glicko.Rating(), [glicko.Game(glicko.Rating(), 1.0)])
    step2 = glicko.update(step1, [glicko.Game(glicko.Rating(), 0.0)])
    assert rows[1].rating == pytest.approx(step2.rating) and rows[1].calibration_count == 2
    assert rows[2].rating < 1500 < rows[3].rating
    assert len({c.period for c in changes if c.player_id == 1}) == 2

    # Legacy unprocessed hourly results still sweep cleanly once the legacy hour closes.
    async with factory() as session:
        duel = Duel(id="legacy-1", mode="rated", state="COMPLETED", rules_version="duels-v1", seed="s", winner_id=2)
        session.add(duel)
        await session.flush()
        legacy_period = int((NOW - rating.EPOCH).total_seconds()) // rating.LEGACY_PERIOD_SECONDS
        session.add(DuelRatingResult(version=rating.VERSION, duel_id=duel.id, player_id=2, opponent_id=3,
                                     result=1.0, calibrates=True, reason="played", period=legacy_period))
        session.add(DuelRatingResult(version=rating.VERSION, duel_id=duel.id, player_id=3, opponent_id=2,
                                     result=0.0, calibrates=True, reason="played", period=legacy_period))
        await session.commit()
    assert await rating.process(factory, legacy_period, NOW) == "open"
    later = rating.period_end(legacy_period) + timedelta(seconds=1)
    assert await rating.sweep(factory, later) == 1
    assert await rating.sweep(factory, later) == 0


async def test_margin_of_victory_scales_shift_without_penalizing_winner():
    assert glicko.series_weight(3, 0, "played") == pytest.approx(1.20)
    assert glicko.series_weight(3, 1, "played") == pytest.approx(1.00)
    assert glicko.series_weight(3, 2, "played") == pytest.approx(0.75)
    assert glicko.series_weight(3, 0, "disconnect") == pytest.approx(1.00)

    base = glicko.Rating(1500.0, 200.0, 0.06)
    opp = glicko.Rating(1500.0, 200.0, 0.06)
    win_3_0 = glicko.update(base, [glicko.Game(opp, 1.0, glicko.series_weight(3, 0, "played"))])
    win_3_1 = glicko.update(base, [glicko.Game(opp, 1.0, glicko.series_weight(3, 1, "played"))])
    win_3_2 = glicko.update(base, [glicko.Game(opp, 1.0, glicko.series_weight(3, 2, "played"))])
    assert win_3_0.rating > win_3_1.rating > win_3_2.rating > base.rating

    favorite = glicko.Rating(1800.0, 120.0, 0.06)
    underdog = glicko.Rating(1400.0, 120.0, 0.06)
    close_win = glicko.update(favorite, [glicko.Game(underdog, 1.0, glicko.series_weight(3, 2, "played"))])
    assert close_win.rating > favorite.rating

async def test_technical_results_move_the_rating_but_not_calibration(factory):
    await _series(factory, 1, 1, 2, 1, reason="disconnect")
    shown = await rating.standing(factory, 1, NOW + timedelta(seconds=1))
    assert shown["calibrating"] and shown["played"] == 0 and shown["rating"] is None and shown["provisional"] > 1500
    assert shown["next_update"] is None
    assert (await rating.standing(factory, 3, NOW + timedelta(seconds=1)))["played"] == 0

async def test_five_natural_series_finish_calibration_and_quiet_hours_widen_rd(factory):
    for number in range(5):
        await _series(factory, number, 1, 2, 1 if number % 2 else 2, at=NOW + timedelta(hours=number))
    end = NOW + timedelta(hours=6)
    shown = await rating.standing(factory, 1, end)
    assert not shown["calibrating"] and shown["rating"] is not None
    much_later = await rating.standing(factory, 1, end + timedelta(days=60))
    assert much_later["rd"] > shown["rd"]

async def test_a_finished_duel_shows_its_players_what_it_will_do_to_their_rating(factory):
    await _series(factory, 1, 1, 2, 1, wins_a=3, wins_b=0)
    await _series(factory, 2, 1, 2, 1, mode="direct")
    async with factory() as session:
        won = await rating.projection(session, await session.get(Duel, "d1"), 1)
        lost = await rating.projection(session, await session.get(Duel, "d1"), 2)
        assert await rating.projection(session, await session.get(Duel, "d1"), 3) is None
        assert await rating.projection(session, await session.get(Duel, "d2"), 1) is None
        change_1 = await session.scalar(select(DuelRatingChange).where(DuelRatingChange.player_id == 1))
    assert won == {"before": 1500, "after": round(change_1.after["rating"])}
    assert lost["before"] == 1500 and won["after"] > 1500 > lost["after"]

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
    before = await rating.standing(factory, 1, after_cal)
    assert not before["calibrating"] and before["rating"] is not None

    # First check in the same week records baseline without wiping fresh ratings.
    assert await rating.reset_weekly(factory, after_cal) == 0
    assert not (await rating.standing(factory, 1, after_cal))["calibrating"]

    # Record an unprocessed legacy result right before the week rolls over.
    async with factory() as session:
        session.add(Duel(id="d99", mode="rated", state="COMPLETED", rules_version="duels-v1", seed="s", winner_id=1))
        await session.flush()
        session.add(DuelRatingResult(version=rating.VERSION, duel_id="d99", player_id=1, opponent_id=2,
                                     result=1.0, calibrates=True, reason="played", period=12345))
        await session.commit()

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
    later = NOW + timedelta(minutes=1)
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


async def test_soft_seeding_uses_portfolio_theta_before_first_match_and_after_reset(factory):
    from db.models.duel import DuelSkillObservation

    async with factory() as session:
        for i in range(6):
            session.add(DuelSkillObservation(
                player_id=1, source="submitted", beatmap_id=900 + i, slot="NM1", mods=["NF"],
                stars=7.6, quality=0.90, value=7.7, weight=1.0, verified=True, played_at=NOW - timedelta(days=i + 1),
            ))
        await session.commit()

    seeded = await rating.standing(factory, 1, NOW)
    plain = await rating.standing(factory, 2, NOW)
    assert seeded["calibrating"] and seeded["rd"] == round(glicko.SEED_RD) and seeded["provisional"] > 1500
    assert plain["calibrating"] and plain["rd"] == round(glicko.START_RD) and plain["provisional"] == 1500

    await _series(factory, 1, 1, 2, 1, at=NOW)
    async with factory() as session:
        c1 = await session.scalar(select(DuelRatingChange).where(DuelRatingChange.player_id == 1))
        assert c1.before["rating"] == pytest.approx(seeded["provisional"], abs=1.0)
        assert c1.before["rd"] == pytest.approx(glicko.SEED_RD)

    await rating.reset_all(factory, NOW + timedelta(minutes=10), reason="reseed-check")
    after_reset = await rating.standing(factory, 1, NOW + timedelta(minutes=11))
    assert after_reset["calibrating"] and after_reset["provisional"] == seeded["provisional"] and after_reset["rd"] == round(glicko.SEED_RD)


async def test_archive_tracks_per_duel_changes_immediately_and_skips_shared_legacy_periods(factory):
    from services.duels import archive
    await _series(factory, 1, 1, 2, 1, at=NOW)
    await _series(factory, 2, 1, 3, 3, at=NOW + timedelta(seconds=10))
    await _series(factory, 3, 1, 2, 1, mode="direct", at=NOW + timedelta(seconds=20))
    async with factory() as session:
        assert not await archive.changes(session, ["d1", "d2"])
        for player in await session.scalars(select(DuelGlicko)):
            player.calibration_count = 5
        await session.flush()
        delta = await archive.changes(session, ["d1", "d2"])
        assert set(delta) == {("d1", 1), ("d1", 2), ("d2", 1), ("d2", 3)}
        assert delta["d1", 1]["after"] > delta["d1", 1]["before"]
        assert delta["d1", 2]["after"] < delta["d1", 2]["before"]
        assert delta["d2", 1]["after"] < delta["d2", 1]["before"]
        info = await archive.overview(session, 1)
        assert (info["total"], info["won"]) == (2, 1)
        assert info["points"] == [1500, delta["d1", 1]["after"], delta["d2", 1]["after"]]

        # Legacy results sharing a single period are still excluded from per-duel delta.
        session.add(Duel(id="legA", mode="rated", state="COMPLETED", rules_version="duels-v1", seed="s", winner_id=1, finalized_at=NOW))
        session.add(Duel(id="legB", mode="rated", state="COMPLETED", rules_version="duels-v1", seed="s", winner_id=3, finalized_at=NOW))
        session.add(DuelRatingChange(version=rating.VERSION, period=42, player_id=1, before={"rating": 1500}, after={"rating": 1510}, input_hash="h"))
        session.add(DuelRatingResult(version=rating.VERSION, duel_id="legA", player_id=1, opponent_id=2, result=1.0,
                                     calibrates=True, reason="played", period=42, processed_at=NOW))
        session.add(DuelRatingResult(version=rating.VERSION, duel_id="legB", player_id=1, opponent_id=3, result=0.0,
                                     calibrates=True, reason="played", period=42, processed_at=NOW))
        await session.flush()
        assert ("legA", 1) not in await archive.changes(session, ["legA", "legB"])


async def test_asymmetric_early_technical_weight_and_repeat_meeting_discount(factory):
    # Early disconnect (0:0): winner gets weight 0.50, loser gets full 1.00.
    await _series(factory, 1, 1, 2, 1, reason="disconnect", at=NOW, wins_a=0, wins_b=0)
    async with factory() as session:
        c_win = await session.scalar(select(DuelRatingChange).where(DuelRatingChange.player_id == 1))
        c_lose = await session.scalar(select(DuelRatingChange).where(DuelRatingChange.player_id == 2))
        assert c_win.after["weight"] == pytest.approx(0.50)
        assert c_lose.after["weight"] == pytest.approx(1.00)

    # Late disconnect (2:1, >= 2 rounds played): both get full 1.00.
    await _series(factory, 2, 1, 3, 1, reason="surrender", at=NOW + timedelta(minutes=10), wins_a=2, wins_b=1)
    async with factory() as session:
        c2_win = await session.scalar(select(DuelRatingChange).where(DuelRatingChange.player_id == 1).order_by(DuelRatingChange.id.desc()))
        assert c2_win.after["weight"] == pytest.approx(1.00)

    # 3rd+ rated meeting between players 2 and 3 within 24h gets 0.5x repeat scaling.
    await _series(factory, 3, 2, 3, 2, reason="played", at=NOW + timedelta(minutes=20), wins_a=3, wins_b=1)
    await _series(factory, 4, 2, 3, 3, reason="played", at=NOW + timedelta(minutes=30), wins_a=1, wins_b=3)
    await _series(factory, 5, 2, 3, 2, reason="played", at=NOW + timedelta(minutes=40), wins_a=3, wins_b=1)
    async with factory() as session:
        c5_win = await session.scalar(select(DuelRatingChange).where(DuelRatingChange.player_id == 2).order_by(DuelRatingChange.id.desc()))
        assert c5_win.after["weight"] == pytest.approx(0.50)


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
