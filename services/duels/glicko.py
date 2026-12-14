import math
from dataclasses import dataclass
from typing import Optional

SCALE = 173.7178
START_RATING = 1500.0
START_RD = 350.0
START_SIGMA = 0.06
TAU = 0.5
RD_LEAST = 45.0
RD_MOST = 350.0
EPSILON = 0.000001
STEPS_MOST = 1000
SEED_THETA_CENTER = 6.0
SEED_PER_STAR = 120.0
SEED_RATING_MIN = 1200.0
SEED_RATING_MAX = 1850.0
SEED_RD = 280.0
MARGIN_SWEEP_WEIGHT = 1.20
MARGIN_STANDARD_WEIGHT = 1.00
MARGIN_CLOSE_WEIGHT = 0.75
EARLY_TECH_WINNER_WEIGHT = 0.50
EARLY_TECH_LOSER_WEIGHT = 1.00
EARLY_TECH_ROUNDS = 2

class RatingFailure(ArithmeticError):
    pass

@dataclass(frozen=True)
class Rating:
    rating: float = START_RATING
    rd: float = START_RD
    sigma: float = START_SIGMA

@dataclass(frozen=True)
class Game:
    opponent: Rating
    score: float
    weight: float = 1.0

def seed_from_theta(theta: Optional[float], u: float = 1.2) -> Rating:
    if theta is None or not math.isfinite(theta):
        return Rating(START_RATING, START_RD, START_SIGMA)
    conf = max(0.35, min(1.0, (1.35 - float(u)) / 1.10)) if math.isfinite(u) else 0.35
    seeded = max(SEED_RATING_MIN, min(SEED_RATING_MAX, START_RATING + (float(theta) - SEED_THETA_CENTER) * SEED_PER_STAR * conf))
    return Rating(seeded, SEED_RD, START_SIGMA)

def series_weight(wins_a: int, wins_b: int, reason: str = "played", *, is_winner: Optional[bool] = None) -> float:
    if reason == "played" and max(wins_a, wins_b) >= 3 and 0 <= min(wins_a, wins_b) < max(wins_a, wins_b):
        diff = abs(wins_a - wins_b)
        if diff >= 3:
            return MARGIN_SWEEP_WEIGHT
        if diff == 2:
            return MARGIN_STANDARD_WEIGHT
        return MARGIN_CLOSE_WEIGHT
    if reason != "played" and is_winner is True and (max(0, wins_a) + max(0, wins_b)) < EARLY_TECH_ROUNDS:
        return EARLY_TECH_WINNER_WEIGHT
    return MARGIN_STANDARD_WEIGHT

def _finite(*values: float) -> None:
    if not all(math.isfinite(value) for value in values):
        raise RatingFailure("a value stopped being a number")

def _g(phi: float) -> float:
    return 1 / math.sqrt(1 + 3 * phi * phi / (math.pi * math.pi))

def _volatility(sigma: float, phi: float, v: float, delta: float, tau: float) -> float:
    a = math.log(sigma * sigma)

    def f(x: float) -> float:
        ex = math.exp(x)
        return ex * (delta * delta - phi * phi - v - ex) / (2 * (phi * phi + v + ex) ** 2) - (x - a) / (tau * tau)

    big_a = a
    if delta * delta > phi * phi + v:
        big_b = math.log(delta * delta - phi * phi - v)
    else:
        k = 1
        while f(a - k * tau) < 0:
            k += 1
            if k > STEPS_MOST:
                raise RatingFailure("no bracket for volatility")
        big_b = a - k * tau
    f_a, f_b = f(big_a), f(big_b)
    steps = 0
    while abs(big_b - big_a) > EPSILON:
        steps += 1
        if steps > STEPS_MOST or f_b == f_a:
            raise RatingFailure("volatility did not settle")
        big_c = big_a + (big_a - big_b) * f_a / (f_b - f_a)
        f_c = f(big_c)
        _finite(big_c, f_c)
        if f_c * f_b <= 0:
            big_a, f_a = big_b, f_b
        else:
            f_a /= 2
        big_b, f_b = big_c, f_c
    return math.exp(big_a / 2)

def idle(player: Rating, periods: float = 1.0) -> Rating:
    if periods <= 0:
        return player
    phi = player.rd / SCALE
    grown = math.sqrt(phi * phi + periods * player.sigma * player.sigma) * SCALE
    return Rating(player.rating, min(RD_MOST, grown), player.sigma)

def update(player: Rating, games: list[Game], tau: float = TAU) -> Rating:
    if not games:
        return idle(player)
    mu = (player.rating - START_RATING) / SCALE
    phi = player.rd / SCALE
    total, impact = 0.0, 0.0
    for game in games:
        w = float(game.weight)
        if not math.isfinite(w) or w <= 0.0:
            raise RatingFailure("game weight must be positive")
        mu_j = (game.opponent.rating - START_RATING) / SCALE
        g = _g(game.opponent.rd / SCALE)
        expected = 1 / (1 + math.exp(-g * (mu - mu_j)))
        total += w * g * g * expected * (1 - expected)
        impact += w * g * (game.score - expected)
    if total <= 0:
        raise RatingFailure("no information in the games")
    v = 1 / total
    delta = v * impact
    sigma = _volatility(player.sigma, phi, v, delta, tau)
    phi_star = math.sqrt(phi * phi + sigma * sigma)
    phi_new = 1 / math.sqrt(1 / (phi_star * phi_star) + 1 / v)
    mu_new = mu + phi_new * phi_new * impact
    rating, rd = SCALE * mu_new + START_RATING, max(RD_LEAST, min(RD_MOST, SCALE * phi_new))
    _finite(rating, rd, sigma)
    return Rating(rating, rd, sigma)

def closeness(first: float, second: float, first_rd: float = 0.0, second_rd: float = 0.0) -> float:
    # Symmetric queue estimate only. A rating update still uses the opponent's RD.
    uncertainty = math.hypot(first_rd, second_rd) / SCALE
    return 1 / (1 + 10 ** (_g(uncertainty) * (second - first) / 400))
