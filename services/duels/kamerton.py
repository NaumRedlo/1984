import hashlib
import math
from dataclasses import dataclass
from typing import Any, Callable, Optional

try:
    import numpy as np
except ImportError:
    np = None

from services.duels import catalog
from services.duels.features import FEATURE_VERSION
from services.duels.gbdt import MulticlassGBDT
from services.duels.rules import RESERVE_SLOTS, SLOTS
from services.duels.slot_model import (HD2_MOST_AR, HR2_LEAST_CS, HR2_MOST_CS, OTHER, PATHS, SEEN, Normaliser, Prediction, SlotModel,
                                       _effective_weights, _get, _matrix, _numbers, _softmax, calibrate_slot_temperatures,
                                       calibrate_temperature, checked_normaliser, hd2_ar_limit, levels_of, report, seen_vector, targets_of, vector)

SKILLS = ("aim", "stream", "alt", "speed", "burst", "tech", "reading", "gimmick", "precision", "mix")
MODS = ("NM", "HD", "HR", "DT", "FM")
VIEW_OF = {"NM": "NF", "HD": "NF", "HR": "NFHR", "DT": "NFDT", "FM": "NF"}
PARTS: dict[str, tuple[str, dict[str, float]]] = {
    "NM1": ("NM", {"aim": 1.0}), "NM2": ("NM", {"stream": 1.0}), "NM3": ("NM", {"alt": 1.0}), "NM4": ("NM", {"tech": 1.0}),
    "NM5": ("NM", {"speed": 1.0}), "NM6": ("NM", {"gimmick": 0.5, "reading": 0.5}),
    "HD1": ("HD", {"aim": 1.0}), "HD2": ("HD", {"reading": 1.0}), "HD3": ("HD", {"tech": 0.5, "alt": 0.5}),
    "HR1": ("HR", {"aim": 1.0}), "HR2": ("HR", {"precision": 1.0}), "HR3": ("HR", {"tech": 1.0}),
    "DT1": ("DT", {"aim": 1.0}), "DT2": ("DT", {"speed": 1.0}), "DT3": ("DT", {"burst": 1.0}),
    "FM1": ("FM", {"aim": 1.0}), "FM2": ("FM", {"precision": 0.5, "reading": 0.5}), "FM3": ("FM", {"tech": 1.0}),
    "TB": ("NM", {"mix": 1.0}),
}
SIGNATURES: dict[str, tuple[tuple[str, float], ...]] = {
    "aim": (("spacing_radii.median", 1.0), ("speed_px_ms.median", 1.0), ("spacing_radii.p90", 1.0), ("strain.aim", 1.0), ("patterns.jump_spacing_p90", 1.0)),
    "stream": (("tap_windows.10s.p90", 1.0), ("tap_windows.2s.p90", 1.0), ("interval_ms.median", -1.0), ("patterns.stream_spacing_p90", 1.0), ("patterns.long_stream_share", 1.0)),
    "alt": (("patterns.alt_share", 1.0), ("patterns.alt_bpm_p90", 1.0), ("patterns.alt_chain_p90", 1.0),
            ("patterns.alt_long_share", 1.0), ("patterns.alt_slider_ratio", 1.0), ("sliders.speed.median", 1.0)),
    "speed": (("strain.speed", 1.0), ("strain.speed_aim_ratio", 1.0), ("patterns.quarter_bpm_p90", 1.0), ("patterns.long_stream_share", 1.0)),
    "burst": (("patterns.burst_share", 1.0), ("patterns.quarter_bpm_p90", 1.0), ("streams.lengths.3-5", 1.0), ("patterns.long_stream_share", -1.0)),
    "tech": (("sliders.share", 1.0), ("sliders.kick_share", 1.0), ("sliders.curvature_p90", 1.0), ("sliders.quarter_end_share", 1.0), ("strain.slider_factor", -1.0)),
    "reading": (("effective.ar", -1.0), ("reading.low_ar_density", 1.0), ("reading.true_overlaps", 1.0), ("reading.visible.median", 1.0)),
    "gimmick": (("effective.ar", -1.0), ("effective.od", -1.0), ("rhythm_change.p90", 1.0), ("snaps.change", 1.0)),
    "precision": (("effective.cs", 1.0), ("spacing_radii.p90", 1.0), ("strain.aim", 1.0), ("length_seconds", -1.0)),
    "mix": (("length_seconds", 1.0), ("variety.style_spread", 1.0), ("variety.balance", 1.0), ("aim_windows.2s.max", 1.0), ("tap_windows.2s.max", 1.0)),
}
REASON_SKILLS: dict[str, dict[str, float]] = {
    "jumps": {"aim": 1.0}, "turns": {"aim": 0.5, "tech": 0.5}, "streams": {"stream": 1.0}, "bursts": {"burst": 1.0},
    "triplets": {"tech": 1.0}, "rhythm": {"tech": 1.0}, "sliders": {"tech": 1.0}, "low_ar": {"reading": 1.0},
    "small_circles": {"precision": 1.0}, "stamina": {"speed": 1.0},
}
REASON_SHARE = 0.5
UNKNOWN_MOD_WEIGHT = 0.3
SECONDARY_SHARE = 0.25
BORDERLINE_SHARE = 0.4
TRUSTED_PRECISION = 0.90
CALIBRATION_PRECISION = 0.92
TRUSTED_LEAST = 10
CLASS_BALANCE = 0.35
FEEDBACK_MIN_PLAYED = 3
FEEDBACK_MIN_VOTES = 2
FEEDBACK_MAX_BAD = 0.25
VERSION = "kamerton-skills-v1"

def _sigmoid(value: float) -> float:
    return 1.0 / (1.0 + math.exp(-max(-30.0, min(30.0, value))))

def profile(z_row: list[float]) -> list[float]:
    found = []
    for skill in SKILLS:
        parts = SIGNATURES[skill]
        found.append(_sigmoid(1.5 * sum(sign * z_row[PATHS.index(path)] for path, sign in parts) / len(parts)))
    return found

def skill_target(slot: str, secondary: Optional[str] = None, reasons: tuple[str, ...] = (), share: float = SECONDARY_SHARE) -> dict[str, float]:
    target: dict[str, float] = {}
    shares = [(slot, 1.0 - share), (secondary, share)] if secondary in PARTS and secondary != slot else [(slot, 1.0)]
    for name, weight in shares:
        for skill, part in PARTS[name][1].items():
            target[skill] = target.get(skill, 0.0) + weight * part
    named = [REASON_SKILLS[reason] for reason in reasons if reason in REASON_SKILLS]
    if not named:
        return target
    target = {skill: value * (1.0 - REASON_SHARE) for skill, value in target.items()}
    for parts in named:
        for skill, part in parts.items():
            target[skill] = target.get(skill, 0.0) + REASON_SHARE * part / len(named)
    return target

def fit_softmax(rows: list[list[float]], targets: list[list[float]], strength: float, steps: int, rate: float,
                progress=None, sample_weights: Optional[list[float]] = None) -> tuple[list[list[float]], list[float]]:
    if not rows:
        return [], []
    width, classes = len(rows[0]), len(targets[0])
    tick = max(1, steps // 100)
    if np is not None:
        X = np.asarray(rows, dtype=np.float64)
        Y = np.asarray(targets, dtype=np.float64)
        sw = np.asarray(sample_weights if sample_weights is not None else [1.0] * len(rows), dtype=np.float64)[:, None]
        total_w = float(np.sum(sw)) or 1.0
        W = np.zeros((classes, width), dtype=np.float64)
        b = np.zeros(classes, dtype=np.float64)
        for step in range(steps):
            logits = X @ W.T + b
            logits -= np.max(logits, axis=1, keepdims=True)
            exp = np.exp(logits)
            probs = exp / np.sum(exp, axis=1, keepdims=True)
            err = (probs - Y) * sw
            b -= rate * (np.sum(err, axis=0) / total_w)
            W -= rate * ((err.T @ X) / total_w + strength * W)
            if progress is not None and ((step + 1) % tick == 0 or step + 1 == steps):
                progress(step + 1)
        return W.tolist(), b.tolist()
    sw_list = sample_weights if sample_weights is not None else [1.0] * len(rows)
    total_w = sum(sw_list) or 1.0
    weights = [[0.0] * width for _ in range(classes)]
    bias = [0.0] * classes
    for step in range(steps):
        grad_w = [[0.0] * width for _ in range(classes)]
        grad_b = [0.0] * classes
        for row, target, sw_i in zip(rows, targets, sw_list):
            probabilities = _softmax([b_k + sum(w * x for w, x in zip(ws, row)) for ws, b_k in zip(weights, bias)])
            for k in range(classes):
                error = (probabilities[k] - target[k]) * sw_i
                grad_b[k] += error
                line = grad_w[k]
                for j, x in enumerate(row):
                    line[j] += error * x
        for k in range(classes):
            bias[k] -= rate * grad_b[k] / total_w
            for j in range(width):
                weights[k][j] -= rate * (grad_w[k][j] / total_w + strength * weights[k][j])
        if progress is not None and ((step + 1) % tick == 0 or step + 1 == steps):
            progress(step + 1)
    return weights, bias

def fit_binary(rows: list[list[float]], labels: list[float], weights_of: list[float], strength: float, steps: int, rate: float) -> tuple[list[float], float]:
    if not rows:
        return [], 0.0
    if np is not None:
        X = np.asarray(rows, dtype=np.float64)
        y = np.asarray(labels, dtype=np.float64)
        sw = np.asarray(weights_of, dtype=np.float64)
        total = max(1e-9, float(np.sum(sw)))
        W = np.zeros(X.shape[1], dtype=np.float64)
        b = 0.0
        for _ in range(steps):
            z = np.clip(X @ W + b, -30.0, 30.0)
            p = 1.0 / (1.0 + np.exp(-z))
            err = sw * (p - y)
            b -= rate * float(np.sum(err)) / total
            W -= rate * ((err @ X) / total + strength * W)
        return W.tolist(), float(b)
    width, total = len(rows[0]), max(1e-9, sum(weights_of))
    weights, bias = [0.0] * width, 0.0
    for _ in range(steps):
        grad_w, grad_b = [0.0] * width, 0.0
        for row, label, weight in zip(rows, labels, weights_of):
            error = weight * (_sigmoid(bias + sum(w * x for w, x in zip(weights, row))) - label)
            grad_b += error
            for j, x in enumerate(row):
                grad_w[j] += error * x
        bias -= rate * grad_b / total
        for j in range(width):
            weights[j] -= rate * (grad_w[j] / total + strength * weights[j])
    return weights, bias

@dataclass
class Example:
    plain: dict[str, Any]
    views: dict[str, dict[str, Any]]
    slot: str
    set_id: int
    year: int
    own: bool = False
    secondary: Optional[str] = None
    decided: bool = False
    verified: bool = False
    tier: Optional[str] = None
    reasons: tuple[str, ...] = ()
    feedback_verified: bool = False
    stars: Optional[float] = None

    @property
    def share(self) -> float:
        return BORDERLINE_SHARE if self.tier == catalog.BORDERLINE else SECONDARY_SHARE

    def weight(self) -> float:
        if self.slot == OTHER:
            return 0.9
        if self.decided:
            if self.tier == catalog.EXEMPLARY:
                return 1.4
            if self.tier == catalog.BORDERLINE:
                return 0.85
            return 1.15
        if self.feedback_verified:
            return 0.55
        return 1.0 if self.verified else 0.75

    def skills(self) -> dict[str, float]:
        return skill_target(self.slot, self.secondary, self.reasons, self.share)

    def view(self, mod: str) -> dict[str, Any]:
        name = VIEW_OF[mod]
        return self.plain if name == "NF" else (self.views.get(name) or self.plain)

    def gates(self) -> tuple[float, float]:
        hr_cs = _get(self.views.get("NFHR") or {}, "effective.cs")
        return _get(self.plain, "effective.ar"), hr_cs if math.isfinite(hr_cs) else _get(self.plain, "effective.cs") * 1.3

    def gate_valid(self) -> bool:
        base_ar, hr_cs = self.gates()
        if self.slot == "HD2" and base_ar > hd2_ar_limit(self.stars):
            return False
        if self.slot == "HR2" and not (HR2_LEAST_CS <= hr_cs <= HR2_MOST_CS):
            return False
        return True

@dataclass
class SkillModModel:
    skill_norm: Normaliser
    skill_weights: list[list[float]]
    skill_bias: list[float]
    mod_norm: Normaliser
    mod_weights: dict[str, list[float]]
    mod_bias: dict[str, float]
    classes: tuple[str, ...]
    version: str = VERSION

    def skill_row(self, features: dict[str, Any]) -> list[float]:
        z = self.skill_norm.apply(vector(features))
        return z + profile(z)

    @classmethod
    def fit(cls, examples: list[Example], strength: float = 0.01, steps: int = 300, rate: float = 0.5) -> "SkillModModel":
        known = [example for example in examples if example.slot in PARTS]
        skill_norm = Normaliser.fit([vector(example.view(PARTS[example.slot][0])) for example in known])

        def skill_row(features):
            z = skill_norm.apply(vector(features))
            return z + profile(z)

        rows = [skill_row(example.view(PARTS[example.slot][0])) for example in known]
        targets = [[example.skills().get(skill, 0.0) for skill in SKILLS] for example in known]
        skill_weights, skill_bias = fit_softmax(rows, targets, strength, steps, rate)
        mod_norm = Normaliser.fit([seen_vector(example.plain, example.views) for example in known])
        mod_rows = [mod_norm.apply(seen_vector(example.plain, example.views)) for example in known]
        mod_weights, mod_bias = {}, {}
        for mod in MODS:
            labels, weighing = [], []
            for example in known:
                mods = {PARTS[example.slot][0]} | ({PARTS[example.secondary][0]} if example.secondary in PARTS else set())
                labels.append(1.0 if mod in mods else 0.0)
                weighing.append(1.0 if mod in mods else UNKNOWN_MOD_WEIGHT)
            if any(labels):
                mod_weights[mod], mod_bias[mod] = fit_binary(mod_rows, labels, weighing, strength, steps, rate)
        classes = tuple(sorted({example.slot for example in known} | set(SLOTS), key=lambda slot: (slot not in SLOTS, slot)))
        return cls(skill_norm, skill_weights, skill_bias, mod_norm, mod_weights, mod_bias, classes)

    def scores(self, plain: dict[str, Any], views: dict[str, dict[str, Any]], base_ar: float, hr_cs: float,
               stars: Optional[float] = None) -> dict[str, float]:
        example = Example(plain, views, "", 0, 0)
        skills: dict[str, list[float]] = {}
        mod_row = self.mod_norm.apply(seen_vector(plain, views))
        ar_limit = hd2_ar_limit(stars)
        found = {}
        for slot in self.classes:
            mod, parts = PARTS[slot]
            if mod not in self.mod_weights or (slot == "HD2" and base_ar > ar_limit) or (slot == "HR2" and not (HR2_LEAST_CS <= hr_cs <= HR2_MOST_CS)):
                continue
            view = VIEW_OF[mod]
            if view not in skills:
                row = self.skill_row(example.view(mod))
                skills[view] = _softmax([b + sum(w * x for w, x in zip(ws, row)) for ws, b in zip(self.skill_weights, self.skill_bias)])
            fits = _sigmoid(self.mod_bias[mod] + sum(w * x for w, x in zip(self.mod_weights[mod], mod_row)))
            found[slot] = sum(part * skills[view][SKILLS.index(skill)] for skill, part in parts.items()) * fits
        total = sum(found.values()) or 1.0
        return {slot: value / total for slot, value in found.items()}

    def predict(self, features: dict[str, Any], base_ar: float, hr_cs: float, views: Optional[dict[str, dict[str, Any]]] = None,
                stars: Optional[float] = None) -> Prediction:
        probabilities = self.scores(features, views or {}, base_ar, hr_cs, stars=stars)
        ranked = sorted(probabilities, key=lambda slot: -probabilities[slot])
        best = ranked[0] if ranked else None
        probability = probabilities.get(best, 0.0)
        margin = probability - (probabilities[ranked[1]] if len(ranked) > 1 else 0.0)
        outside = self.skill_norm.outside(vector(features))
        slot = best if best in SLOTS and not outside else None
        return Prediction(slot, probability, margin, probabilities, outside)

QUALITY_THRESHOLD = 0.15
QUALITY_MIN_EACH = 5
GBDT_WEIGHTS = (0.0, 0.20, 0.35, 0.50, 0.60, 0.70)


@dataclass
class SkillLayer:
    norm: Normaliser
    weights: list[list[float]]
    bias: list[float]
    dt_norm: Optional[Normaliser] = None

    @classmethod
    def fit(cls, examples: list[Example], strength: float, steps: int, rate: float, progress=None) -> "SkillLayer":
        skill_examples = [example for example in examples if example.slot in PARTS]
        norm = Normaliser.fit([vector(example.plain) for example in skill_examples])
        dt_rows = [vector(example.views["NFDT"]) for example in skill_examples if "NFDT" in example.views]
        dt_norm = Normaliser.fit(dt_rows) if len(dt_rows) >= 6 else None
        rows = [cls.row_of(norm, example.plain) for example in skill_examples]
        targets = [[example.skills().get(skill, 0.0) for skill in SKILLS] for example in skill_examples]
        weights = [example.weight() for example in skill_examples]
        W, b = fit_softmax(rows, targets, strength, steps, rate, progress, sample_weights=weights)
        return cls(norm, W, b, dt_norm=dt_norm)

    @staticmethod
    def row_of(norm: Normaliser, plain: dict[str, Any]) -> list[float]:
        z = norm.apply(vector(plain))
        return z + profile(z)

    def _skills_with(self, norm: Normaliser, features: dict[str, Any]) -> list[float]:
        row = self.row_of(norm, features)
        return _softmax([b + sum(w * x for w, x in zip(ws, row)) for ws, b in zip(self.weights, self.bias)])

    def skills(self, plain: dict[str, Any]) -> list[float]:
        return self._skills_with(self.norm, plain)

    def both(self, plain: dict[str, Any], views: dict[str, dict[str, Any]]) -> list[float]:
        dt_features = views.get("NFDT")
        if dt_features is not None:
            return self._skills_with(self.norm, plain) + self._skills_with(self.dt_norm or self.norm, dt_features)
        return self._skills_with(self.norm, plain) * 2


@dataclass
class QualityGate:
    norm: Normaliser
    weights: list[float]
    bias: float
    threshold: float = QUALITY_THRESHOLD

    @classmethod
    def calibrate_threshold(cls, norm: Normaliser, weights: list[float], bias: float,
                            approved: list[Example], rejected: list[Example]) -> float:
        if len(approved) < 10 or len(rejected) < QUALITY_MIN_EACH:
            return QUALITY_THRESHOLD
        app_probs = [
            _sigmoid(bias + sum(w * x for w, x in zip(weights, norm.apply(seen_vector(ex.plain, ex.views)))))
            for ex in approved
        ]
        rej_probs = [
            _sigmoid(bias + sum(w * x for w, x in zip(weights, norm.apply(seen_vector(ex.plain, ex.views)))))
            for ex in rejected
        ]
        best = (-1.0, QUALITY_THRESHOLD)
        for cand in (0.10, 0.15, 0.20, 0.25, 0.30, 0.35, 0.40, 0.45, 0.50):
            false_reject = sum(1 for p in app_probs if p < cand) / len(app_probs)
            if false_reject > 0.05:
                continue
            tp = sum(1 for p in rej_probs if p < cand)
            fp = sum(1 for p in app_probs if p < cand)
            fn = len(rej_probs) - tp
            denom = 2 * tp + fp + fn
            f1 = (2 * tp / denom) if denom else 0.0
            score = (f1, -abs(cand - QUALITY_THRESHOLD))
            if score > best:
                best = score
                chosen = cand
        return chosen if best[0] >= 0.0 else QUALITY_THRESHOLD

    @classmethod
    def fit(cls, approved: list[Example], rejected: list[Example], strength: float = 0.02, steps: int = 250, rate: float = 0.4) -> Optional["QualityGate"]:
        if len(approved) < QUALITY_MIN_EACH or len(rejected) < QUALITY_MIN_EACH:
            return None
        pool = approved + rejected
        raw = [seen_vector(ex.plain, ex.views) for ex in pool]
        norm = Normaliser.fit(raw)
        rows = [norm.apply(row) for row in raw]
        labels = [1.0] * len(approved) + [0.0] * len(rejected)
        pos_weights = [1.5 if ex.decided else 0.5 for ex in approved]
        sample_weights = pos_weights + [1.0] * len(rejected)
        weights, bias = fit_binary(rows, labels, sample_weights, strength, steps, rate)
        threshold = cls.calibrate_threshold(norm, weights, bias, approved, rejected)
        return cls(norm, weights, bias, threshold)

    def probability(self, plain: dict[str, Any], views: dict[str, dict[str, Any]]) -> float:
        row = self.norm.apply(seen_vector(plain, views))
        return _sigmoid(self.bias + sum(w * x for w, x in zip(self.weights, row)))

    def accepts(self, plain: dict[str, Any], views: dict[str, dict[str, Any]]) -> bool:
        return self.probability(plain, views) >= self.threshold

    def dump(self) -> dict[str, Any]:
        return {"weights": self.weights, "bias": self.bias, "threshold": self.threshold,
                "centre": self.norm.centre, "spread": self.norm.spread, "low": self.norm.low, "high": self.norm.high}

    @classmethod
    def load(cls, body: dict[str, Any]) -> "QualityGate":
        width = len(SEEN)
        norm = checked_normaliser(body, width)
        weights = _numbers(body.get("weights"), width, "quality weights")
        bias = body.get("bias")
        threshold = body.get("threshold", QUALITY_THRESHOLD)
        if isinstance(bias, bool) or not isinstance(bias, (int, float)) or not math.isfinite(bias):
            raise ValueError("quality bias does not fit the model")
        if isinstance(threshold, bool) or not isinstance(threshold, (int, float)) or not 0.0 <= float(threshold) <= 1.0:
            raise ValueError("quality threshold does not fit the model")
        return cls(norm, weights, float(bias), float(threshold))


STACK_FOLDS = 3
SKILL_PATHS = tuple(f"skill.{skill}" for skill in SKILLS) + tuple(f"NFDT:skill.{skill}" for skill in SKILLS)

def nm3_penalty(logits: list[list[float]], truths: list[str], classes: tuple[str, ...],
                sets: list[int]) -> float:
    """Learn a small logit correction only from held-out training folds."""
    if "NM3" not in classes or len({sid for sid, label in zip(sets, truths) if label == "NM3"}) < 20:
        return 0.0
    alt = classes.index("NM3")
    candidates = []
    for row, label, sid in zip(logits, truths, sets):
        if max(range(len(classes)), key=row.__getitem__) != alt:
            continue
        runner = max((i for i in range(len(classes)) if i != alt), key=row.__getitem__)
        candidates.append((row[alt] - row[runner], label, classes[runner], sid))
    hits = sum(label == "NM3" for _, label, _, _ in candidates)
    if not hits or hits >= 0.85 * len(candidates):
        return 0.0
    support = truths.count("NM3")
    precision = hits / len(candidates)
    best = (1.25 * hits / (0.25 * support + len(candidates)), 0.0)
    for penalty in (0.05, 0.10, 0.20, 0.35, 0.50, 0.75, 1.0):
        # Avoid ties so that class order cannot change the measured result.
        if any(gap == penalty for gap, *_ in candidates):
            continue
        removed = [(label, runner, sid) for gap, label, runner, sid in candidates if gap < penalty]
        lost = sum(label == "NM3" for label, _, _ in removed)
        fixed = {sid for label, runner, sid in removed if label == runner}
        remaining = len(candidates) - len(removed)
        wrong = sum(label != runner for label, runner, _ in removed)
        if not remaining or lost > 0.05 * support or len(fixed) < 3 or len(removed) <= 2 * wrong:
            continue
        if (hits - lost) / remaining < precision + 0.02:
            continue
        # F0.5 favours precision while retaining a hard floor on recall.
        score = 1.25 * (hits - lost) / (0.25 * support + remaining)
        if score > best[0]:
            best = (score, penalty)
    return best[1]


@dataclass
class StackedModel:
    layer: SkillLayer
    slots: SlotModel
    version: str = VERSION + "-stacked"
    quality: Optional[QualityGate] = None
    gbdt: Optional[MulticlassGBDT] = None
    gbdt_weight: float = 0.0
    slot_temperatures: Optional[dict[str, float]] = None
    nm3_offset: float = 0.0

    @staticmethod
    def _oof_nll(logits_list: list[list[float]], targets: list[list[float]], weights: list[float]) -> float:
        total_w = sum(weights) or 1.0
        loss = 0.0
        for row, tgt, w in zip(logits_list, targets, weights):
            top = max(row)
            lse = top + math.log(sum(math.exp(v - top) for v in row))
            loss -= w * sum(t * (v - lse) for t, v in zip(tgt, row) if t)
        return loss / total_w

    @classmethod
    def fit(cls, examples: list[Example], strength: float = 0.01, steps: int = 300, rate: float = 0.5, progress=None) -> "StackedModel":
        known = [example for example in examples if example.slot in PARTS]
        rejected = [example for example in examples if example.slot == OTHER]
        outside: dict[int, list[float]] = {}
        sets = sorted({example.set_id for example in known})
        def reporter(part):
            return (lambda done: progress(part * steps + done)) if progress is not None else None

        for fold in range(STACK_FOLDS):
            held = {set_id for at, set_id in enumerate(sets) if at % STACK_FOLDS == fold}
            train_fold = [example for example in known if example.set_id not in held]
            layer = SkillLayer.fit(train_fold, strength, steps, rate, reporter(fold))
            for at, example in enumerate(known):
                if example.set_id in held:
                    outside[at] = layer.both(example.plain, example.views)
        work_indices = [at for at, example in enumerate(known) if example.slot in SLOTS and example.gate_valid()]
        work_ex = [known[at] for at in work_indices]
        work_sets = sorted({example.set_id for example in work_ex})
        rows = [seen_vector(known[at].plain, known[at].views) + outside[at] for at in work_indices]
        labels = [example.slot for example in work_ex]
        also = [example.secondary if example.secondary in SLOTS else None for example in work_ex]
        shares = [example.share for example in work_ex]
        sample_weights = [example.weight() for example in work_ex]
        slot_strength = max(strength, 0.03)
        slots = SlotModel.fit(rows, labels, slot_strength, steps, rate, paths=SEEN + SKILL_PATHS,
                              also=also, share=shares, progress=reporter(STACK_FOLDS),
                              sample_weights=sample_weights, class_balance=CLASS_BALANCE)
        full_targets = targets_of(labels, slots.classes, also, shares)
        oof_lin, oof_gbdt, oof_targets, oof_weights, oof_truths = [], [], [], [], []
        oof_sets = []
        nm3_offset = 0.0
        cal_rounds = max(10, min(32, steps // 12))
        full_rounds = max(14, min(45, steps // 9))
        has_oof_gbdt = True
        if len(work_sets) >= STACK_FOLDS and len(work_ex) >= 12:
            cal_steps = steps if np is not None else max(40, steps // 2)
            for fold in range(STACK_FOLDS):
                held = {set_id for at, set_id in enumerate(work_sets) if at % STACK_FOLDS == fold}
                tr_idx = [at for at, ex in enumerate(work_ex) if ex.set_id not in held]
                va_idx = [at for at, ex in enumerate(work_ex) if ex.set_id in held]
                if not tr_idx or not va_idx or len({labels[i] for i in tr_idx}) < 2:
                    continue
                tr_labels = [labels[i] for i in tr_idx]
                tr_also = [also[i] for i in tr_idx]
                tr_shares = [shares[i] for i in tr_idx]
                tr_sw = [sample_weights[i] for i in tr_idx]
                fold_model = SlotModel.fit(
                    [rows[i] for i in tr_idx], tr_labels, slot_strength, cal_steps, rate,
                    paths=SEEN + SKILL_PATHS, also=tr_also, share=tr_shares,
                    sample_weights=tr_sw, class_balance=CLASS_BALANCE,
                )
                tr_std = [fold_model.normaliser.apply(rows[i]) for i in tr_idx]
                tr_targets = targets_of(tr_labels, fold_model.classes, tr_also, tr_shares)
                tr_eff = _effective_weights(tr_labels, tr_sw, CLASS_BALANCE)
                fold_gbdt = MulticlassGBDT.fit(tr_std, tr_targets, fold_model.classes, sample_weights=tr_eff, rounds=cal_rounds)
                if fold_gbdt is None:
                    has_oof_gbdt = False
                class_index = {name: idx for idx, name in enumerate(fold_model.classes)}
                for i in va_idx:
                    if labels[i] not in class_index:
                        continue
                    row_std, scores = fold_model.raw_scores(rows[i])
                    g_scores = fold_gbdt.raw_scores(row_std) if fold_gbdt is not None else None
                    base_ar, hr_cs = work_ex[i].gates()
                    ar_limit = hd2_ar_limit(work_ex[i].stars)
                    aligned_lin, aligned_gbdt = [], []
                    for c in slots.classes:
                        if (c == "HD2" and base_ar > ar_limit) or (c == "HR2" and not (HR2_LEAST_CS <= hr_cs <= HR2_MOST_CS)):
                            aligned_lin.append(-100.0)
                            aligned_gbdt.append(-100.0)
                        elif c in class_index:
                            aligned_lin.append(scores[class_index[c]])
                            aligned_gbdt.append(g_scores[class_index[c]] if g_scores is not None else scores[class_index[c]])
                        else:
                            aligned_lin.append(-10.0)
                            aligned_gbdt.append(-10.0)
                    oof_lin.append(aligned_lin)
                    oof_gbdt.append(aligned_gbdt)
                    oof_targets.append(full_targets[i])
                    oof_weights.append(sample_weights[i])
                    oof_truths.append(labels[i])
                    oof_sets.append(work_ex[i].set_id)

        gbdt_weight = 0.0
        slot_temperatures: dict[str, float] = {}
        if oof_lin:
            if has_oof_gbdt and len(oof_gbdt) == len(oof_lin):
                def blended(w: float) -> list[list[float]]:
                    if w <= 0.0:
                        return oof_lin
                    return [[(1.0 - w) * a + w * b for a, b in zip(la, lb)] for la, lb in zip(oof_lin, oof_gbdt)]
                gbdt_weight = min(GBDT_WEIGHTS, key=lambda w: cls._oof_nll(blended(w), oof_targets, oof_weights))
                oof_logits = blended(gbdt_weight)
            else:
                oof_logits = oof_lin
            nm3_offset = nm3_penalty(oof_logits, oof_truths, slots.classes, oof_sets)
            if nm3_offset:
                alt = slots.classes.index("NM3")
                for scores in oof_logits:
                    scores[alt] -= nm3_offset
            slots.temperature = calibrate_temperature(
                oof_logits, oof_targets, oof_weights,
                truths=oof_truths, classes=slots.classes, target_precision=CALIBRATION_PRECISION,
            )
            slot_temperatures = calibrate_slot_temperatures(
                oof_logits, oof_truths, slots.classes, slots.temperature, target_precision=CALIBRATION_PRECISION,
            )

        gbdt: Optional[MulticlassGBDT] = None
        if gbdt_weight > 0.0:
            full_std = [slots.normaliser.apply(r) for r in rows]
            full_eff = _effective_weights(labels, sample_weights, CLASS_BALANCE)
            gbdt = MulticlassGBDT.fit(full_std, full_targets, slots.classes, sample_weights=full_eff, rounds=full_rounds)
            if gbdt is None:
                gbdt_weight = 0.0

        quality = QualityGate.fit(known, rejected)
        return cls(SkillLayer.fit(known, strength, steps, rate, reporter(STACK_FOLDS + 1)), slots,
                   quality=quality, gbdt=gbdt, gbdt_weight=gbdt_weight, slot_temperatures=slot_temperatures or None, nm3_offset=nm3_offset)

    def predict(self, features: dict[str, Any], base_ar: float, hr_cs: float, views: Optional[dict[str, dict[str, Any]]] = None,
                stars: Optional[float] = None) -> Prediction:
        raw = seen_vector(features, views) + self.layer.both(features, views or {})
        model = self.slots
        row, scores = model.raw_scores(raw)
        g_contrib: dict[int, float] = {}
        if self.gbdt is not None and self.gbdt_weight > 0.0:
            g_scores = self.gbdt.raw_scores(row)
            w = self.gbdt_weight
            scores = [(1.0 - w) * ls + w * gs for ls, gs in zip(scores, g_scores)]
        if self.nm3_offset:
            scores[model.classes.index("NM3")] -= self.nm3_offset
        ar_limit = hd2_ar_limit(stars)
        allowed = [(name != "HD2" or base_ar <= ar_limit) and (name != "HR2" or HR2_LEAST_CS <= hr_cs <= HR2_MOST_CS) for name in model.classes]
        masked = [score if ok else -math.inf for score, ok in zip(scores, allowed)]
        best_raw = max(range(len(model.classes)), key=masked.__getitem__)
        base_temp = model.temperature if model.temperature > 0 else 1.0
        temp = (self.slot_temperatures or {}).get(model.classes[best_raw], base_temp)
        probabilities = _softmax([score / temp if ok else -math.inf for score, ok in zip(scores, allowed)])
        ranked = sorted(range(len(model.classes)), key=lambda k: -probabilities[k])
        best = ranked[0]
        second = next((k for k in ranked[1:] if model.classes[k] != OTHER), None)
        margin = probabilities[best] - (probabilities[second] if second is not None else 0.0)
        outside = model.normaliser.outside(raw)
        quality_ok = self.quality is None or self.quality.accepts(features, views or {})
        slot = model.classes[best] if model.classes[best] in SLOTS and not outside and quality_ok else None
        if self.gbdt is not None and self.gbdt_weight > 0.0:
            g_contrib = self.gbdt.contributions(row, best)
            gw = self.gbdt_weight
            top_indices = sorted(
                range(len(model.paths)),
                key=lambda j: -abs((1.0 - gw) * (model.weights[best][j] * row[j]) + gw * g_contrib.get(j, 0.0)),
            )[:5]
            reasons = [(model.paths[j], model.weights[best][j] * row[j]) for j in top_indices]
        else:
            reasons = sorted(((model.paths[j], model.weights[best][j] * row[j]) for j in range(len(model.paths))), key=lambda pair: -abs(pair[1]))[:5]
        return Prediction(slot, probabilities[best], margin, dict(zip(model.classes, probabilities)), outside, reasons, levels_of(model.paths, row, reasons))

    def dump(self) -> dict[str, Any]:
        layer = self.layer
        skills_body: dict[str, Any] = {
            "names": list(SKILLS), "weights": layer.weights, "bias": layer.bias,
            "centre": layer.norm.centre, "spread": layer.norm.spread, "low": layer.norm.low, "high": layer.norm.high,
        }
        if layer.dt_norm is not None:
            skills_body.update({
                "dt_centre": layer.dt_norm.centre, "dt_spread": layer.dt_norm.spread,
                "dt_low": layer.dt_norm.low, "dt_high": layer.dt_norm.high,
            })
        out: dict[str, Any] = {"kind": "stacked", "version": self.version, "features": FEATURE_VERSION,
                               "slots": self.slots.dump(), "skills": skills_body}
        if self.quality is not None:
            out["quality"] = self.quality.dump()
        if self.gbdt is not None and self.gbdt_weight > 0.0:
            out["gbdt"] = self.gbdt.dump()
            out["gbdt_weight"] = self.gbdt_weight
        if self.nm3_offset:
            out["nm3_offset"] = self.nm3_offset
        if self.slot_temperatures:
            out["slot_temperatures"] = dict(self.slot_temperatures)
        return out

    @classmethod
    def load(cls, body: dict[str, Any]) -> "StackedModel":
        skills, slots = body["skills"], body["slots"]
        if body.get("features") != FEATURE_VERSION or tuple(skills.get("names") or ()) != SKILLS or tuple(slots.get("paths") or ()) != SEEN + SKILL_PATHS:
            raise ValueError("model was built for other features")
        width = len(PATHS) + len(SKILLS)
        dt_norm = None
        if all(key in skills for key in ("dt_centre", "dt_spread", "dt_low", "dt_high")):
            dt_norm = checked_normaliser({
                "centre": skills["dt_centre"], "spread": skills["dt_spread"],
                "low": skills["dt_low"], "high": skills["dt_high"],
            }, len(PATHS))
        layer = SkillLayer(checked_normaliser(skills, len(PATHS)), _matrix(skills["weights"], len(SKILLS), width, "skill weights"),
                           _numbers(skills["bias"], len(SKILLS), "skill bias"), dt_norm=dt_norm)
        model = SlotModel.load({"version": body.get("version", VERSION), **slots, "features": FEATURE_VERSION}, allowed=(SEEN + SKILL_PATHS,))
        quality = QualityGate.load(body["quality"]) if body.get("quality") is not None else None
        gbdt = MulticlassGBDT.load(body["gbdt"], len(model.paths), model.classes) if body.get("gbdt") is not None else None
        raw_gw = body.get("gbdt_weight", 0.0)
        if isinstance(raw_gw, bool) or not isinstance(raw_gw, (int, float)) or not 0.0 <= float(raw_gw) <= 1.0:
            raise ValueError("gbdt weight does not fit the model")
        gbdt_weight = float(raw_gw) if gbdt is not None else 0.0
        raw_st = body.get("slot_temperatures")
        slot_temperatures: Optional[dict[str, float]] = None
        if raw_st is not None:
            if not isinstance(raw_st, dict):
                raise ValueError("slot temperatures do not fit the model")
            parsed: dict[str, float] = {}
            for k, v in raw_st.items():
                if not isinstance(k, str) or k not in SLOTS or isinstance(v, bool) or not isinstance(v, (int, float)) or not 0.1 <= float(v) <= 10.0:
                    raise ValueError("slot temperature does not fit the model")
                parsed[k] = float(v)
            slot_temperatures = parsed or None
        offset = body.get("nm3_offset", 0.0)
        if isinstance(offset, bool) or not isinstance(offset, (float, int)) or not 0 <= offset <= 1 or (offset and "NM3" not in model.classes):
            raise ValueError("invalid NM3 correction")
        return cls(layer, model, body.get("version", VERSION + "-stacked"), quality, gbdt, gbdt_weight, slot_temperatures, float(offset))

def load_model(body: dict[str, Any]):
    return StackedModel.load(body) if body.get("kind") == "stacked" else SlotModel.load(body)

BROKEN = (KeyError, TypeError, ValueError, IndexError, ArithmeticError, AttributeError)

def _filled(value: float) -> dict[str, Any]:
    found: dict[str, Any] = {"objects": 100}
    for path in PATHS:
        node = found
        *parents, leaf = path.split(".")
        for key in parents:
            node = node.setdefault(key, {})
        node[leaf] = value
    return found

def trial(model) -> None:
    for plain, views in ((_filled(1.0), {"NFDT": _filled(1.0), "NFHR": _filled(1.0)}), ({}, {})):
        example = Example(plain, views, "", 0, 0)
        odds = list(decide(model, example).probabilities.values())
        if not odds or not all(math.isfinite(value) for value in odds) or abs(sum(odds) - 1.0) > 1e-6:
            raise ValueError("model gives no usable odds")

def checked(body: dict[str, Any]):
    model = load_model(body)
    trial(model)
    return model

@dataclass
class Judgement:
    truth: str
    secondary: Optional[str]
    best: str
    slot: Optional[str]
    level: Optional[str]
    refusal: Optional[str]
    top2: tuple[str, ...]
    reserve_sure: Optional[str] = None

def judge(model, example: Example) -> Judgement:
    prediction = decide(model, example)
    odds = prediction.probabilities
    ranked = tuple(sorted(odds, key=lambda name: -odds[name]))
    why = refusal(prediction)
    best = ranked[0] if ranked else OTHER
    reserve_sure = None
    if not prediction.outside and best in RESERVE_SLOTS:
        best_prob = odds.get(best, 0.0)
        second_prob = odds.get(ranked[1], 0.0) if len(ranked) > 1 else 0.0
        if catalog.confidence_level(best_prob, best_prob - second_prob) == "confident":
            reserve_sure = best
    return Judgement(example.slot, example.secondary, best, prediction.slot if why is None else None,
                     catalog.confidence_level(prediction.probability, prediction.margin) if why is None else None, why, ranked[:2], reserve_sure)

def refusal(prediction: Prediction) -> Optional[str]:
    if prediction.outside:
        return "outside"
    if prediction.slot is None:
        return "not_working"
    if catalog.confidence_level(prediction.probability, prediction.margin) is None:
        return "below_threshold"
    return None

def judged_on(model, held: list[Example]) -> list[Judgement]:
    return [judge(model, example) for example in held]

def _share(part: int, whole: int) -> float:
    return part / whole if whole else 0.0

def _right(group: list[Judgement]) -> int:
    return sum(1 for one in group if one.slot == one.truth)

def summary(judgements: list[Judgement]) -> dict[str, Any]:
    found = report([one.truth for one in judgements], [one.best for one in judgements])
    admitted = [one for one in judgements if one.slot is not None]
    sure = [one for one in admitted if one.level == "confident"]
    unsure = [one for one in admitted if one.level == "uncertain"]
    refused = [one for one in judgements if one.slot is None]
    reserve_sure = [one for one in judgements if one.reserve_sure is not None]
    found["confident"] = {
        "count": len(sure), "precision": _share(_right(sure), len(sure)), "share": _share(len(sure), len(judgements)),
        "slots": {slot: {"count": sum(1 for one in sure if one.slot == slot), "right": _right([one for one in sure if one.slot == slot])}
                  for slot in sorted({one.slot for one in sure})},
    }
    if reserve_sure:
        found["confident"]["reserve_slots"] = {
            slot: {"count": sum(1 for one in reserve_sure if one.reserve_sure == slot),
                   "right": sum(1 for one in reserve_sure if one.reserve_sure == slot and one.truth == slot)}
            for slot in sorted({one.reserve_sure for one in reserve_sure})
        }
    found["admitted"] = {
        "checked": len(judgements), "count": len(admitted), "share": _share(len(admitted), len(judgements)),
        "precision": _share(_right(admitted), len(admitted)),
        "acceptable": _share(sum(1 for one in admitted if one.slot in (one.truth, one.secondary)), len(admitted)),
        "uncertain": {"count": len(unsure), "precision": _share(_right(unsure), len(unsure))},
        "refused": {"count": len(refused), "share": _share(len(refused), len(judgements)),
                    **{why: sum(1 for one in refused if one.refusal == why) for why in ("outside", "not_working", "below_threshold")}},
    }
    found["top2"] = _share(sum(1 for one in judgements if one.truth in one.top2), len(judgements))
    return found

def trusted(report: Optional[dict[str, Any]]) -> frozenset[str]:
    measured = (((report or {}).get("test") or {}).get("confident") or {}).get("slots") or {}
    return frozenset(slot for slot, found in measured.items()
                     if slot in SLOTS and found.get("count", 0) >= TRUSTED_LEAST
                     and found.get("right", 0) >= TRUSTED_PRECISION * found["count"])

def decide(model, example: Example) -> Prediction:
    base_ar, hr_cs = example.gates()
    if example.stars is not None:
        try:
            return model.predict(example.plain, base_ar, hr_cs, example.views, stars=example.stars)
        except TypeError:
            pass
    return model.predict(example.plain, base_ar, hr_cs, example.views)

def _auc(scores: list[float], positive: list[bool]) -> Optional[float]:
    good = sum(positive)
    bad = len(positive) - good
    if not good or not bad:
        return None
    ordered = sorted(zip(scores, positive), key=lambda pair: pair[0])
    ranks, at = 0.0, 0
    while at < len(ordered):
        end = at
        while end + 1 < len(ordered) and ordered[end + 1][0] == ordered[at][0]:
            end += 1
        shared = (at + end + 2) / 2
        ranks += shared * sum(1 for _, hit in ordered[at:end + 1] if hit)
        at = end + 1
    return (ranks - good * (good + 1) / 2) / (good * bad)

def signature_truth(examples: list[Example]) -> dict[str, Optional[float]]:
    known = [example for example in examples if example.slot in PARTS]
    if not known:
        return {}
    norm = Normaliser.fit([vector(example.plain) for example in known])
    profiles = [profile(norm.apply(vector(example.plain))) for example in known]
    return {skill: _auc([found[at] for found in profiles], [PARTS[example.slot][1].get(skill, 0.0) >= 0.5 for example in known])
            for at, skill in enumerate(SKILLS)}

def _scored(judgements: list[Judgement], working: bool) -> dict[str, Any]:
    return summary([one for one in judgements if not working or one.truth in SLOTS])

def compare(examples: list[Example], steps: int = 300, report_to: Callable[[str], None] = print) -> dict[str, Any]:
    old: list[Judgement] = []
    new: list[Judgement] = []
    stacked: list[Judgement] = []
    for year in sorted({example.year for example in examples if not example.own}):
        held = [example for example in examples if example.year == year and not example.own]
        sets = {example.set_id for example in held}
        rest = [example for example in examples if example.set_id not in sets and not (example.year == year and not example.own)]
        baseline = SlotModel.fit([seen_vector(example.plain, example.views) for example in rest], [example.slot for example in rest], 0.01, steps, paths=SEEN)
        layered = SkillModModel.fit(rest, steps=steps)
        stack = StackedModel.fit(rest, steps=steps)
        old += judged_on(baseline, held)
        new += judged_on(layered, held)
        stacked += judged_on(stack, held)
        report_to(f"held out {year}: {len(held)} maps")
    return {"working": {"current": _scored(old, True), "skill_mod": _scored(new, True), "stacked": _scored(stacked, True)},
            "catalogue": {"current": _scored(old, False), "skill_mod": _scored(new, False), "stacked": _scored(stacked, False)},
            "signatures": signature_truth(examples)}

async def corpus_examples(factory) -> list[Example]:
    from sqlalchemy import select

    from db.models.duel_catalog import DuelTrainingExample
    from services.duels import corpus, importer

    async with factory() as session:
        labels = await importer.corpus_labels(session)
        rows = (await session.scalars(select(DuelTrainingExample).where(
            DuelTrainingExample.corpus_version.in_(corpus.LEARNED), DuelTrainingExample.conflict.is_(False),
            DuelTrainingExample.excluded.isnot(True), DuelTrainingExample.revision_hash.is_not(None)))).all()
        found = []
        for row in rows:
            label, verified = importer.resolved(row, labels)
            label = corpus.learned(label) if label is not None else None
            if label not in PARTS:
                continue
            plain, views, plain_stars = await importer.seen_with_stars(session, row.revision_hash)
            if plain:
                found.append(Example(plain, views, label, int(row.beatmapset_id or row.beatmap_id), row.year, row.corpus_version == corpus.OWN_VERSION,
                                     verified=verified, stars=plain_stars))
    return found

async def decision_examples(factory) -> list[Example]:
    from sqlalchemy import select

    from db.models.duel_catalog import DuelMapAssignment, DuelMapRevision
    from services.duels import importer

    async with factory() as session:
        rows = (await session.execute(
            select(DuelMapAssignment, DuelMapRevision)
            .join(DuelMapRevision, (DuelMapRevision.beatmap_id == DuelMapAssignment.beatmap_id)
                  & (DuelMapRevision.hash == DuelMapAssignment.revision_hash))
            .where(DuelMapAssignment.state.in_((catalog.HUMAN_APPROVED, catalog.REJECTED))))).all()
        found = []
        for assignment, revision in rows:
            if assignment.state == catalog.REJECTED:
                plain, views, plain_stars = await importer.seen_with_stars(session, revision.hash)
                if plain:
                    found.append(Example(plain, views, OTHER, int(revision.beatmapset_id or assignment.beatmap_id), 0, False,
                                         None, True, True, stars=plain_stars))
                continue
            if assignment.slot not in PARTS:
                continue
            plain, views, plain_stars = await importer.seen_with_stars(session, revision.hash)
            if plain:
                sec = catalog.secondary_of(assignment)
                found.append(Example(plain, views, assignment.slot, int(revision.beatmapset_id or assignment.beatmap_id), 0, False,
                                     sec if sec in PARTS else None, True, True, assignment.tier,
                                     tuple(reason for reason in assignment.reasons or () if reason in REASON_SKILLS),
                                     stars=plain_stars))
    return found

async def feedback_examples(factory) -> list[Example]:
    from sqlalchemy import func, select

    from db.models.duel import DuelBalanceReview, DuelFeedback, DuelPool, DuelPoolEntry, DuelRound
    from db.models.duel_catalog import DuelMapAssignment, DuelMapRevision
    from services.duels import balance, importer
    from utils.timeutils import utcnow

    now = utcnow()
    async with factory() as session:
        auto_rows = (await session.execute(
            select(DuelMapAssignment, DuelMapRevision)
            .join(DuelMapRevision, (DuelMapRevision.beatmap_id == DuelMapAssignment.beatmap_id)
                  & (DuelMapRevision.hash == DuelMapAssignment.revision_hash))
            .where(DuelMapAssignment.state == catalog.AUTO_ASSIGNED, DuelMapAssignment.admitted.is_(True),
                   DuelMapAssignment.slot.is_not(None)))).all()
        if not auto_rows:
            return []
        ids = [int(assignment.beatmap_id) for assignment, _ in auto_rows if assignment.slot in PARTS]
        if not ids:
            return []
        open_reviews = set((await session.scalars(
            select(DuelBalanceReview.beatmap_id).where(DuelBalanceReview.beatmap_id.in_(ids), DuelBalanceReview.decision.is_(None))
        )).all())
        played_rows = (await session.execute(
            select(DuelPoolEntry.beatmap_id, func.count(DuelRound.id))
            .join(DuelPool, DuelPool.id == DuelPoolEntry.pool_id)
            .join(DuelRound, (DuelRound.duel_id == DuelPool.duel_id) & (DuelRound.slot == DuelPoolEntry.slot))
            .where(DuelPoolEntry.beatmap_id.in_(ids), DuelRound.state == "COMPLETED")
            .group_by(DuelPoolEntry.beatmap_id)
        )).all()
        played_by_map = {int(bid): int(count) for bid, count in played_rows}
        fb_rows = (await session.scalars(
            select(DuelFeedback).where(DuelFeedback.beatmap_id.in_(ids), DuelFeedback.fit_label.is_not(None))
            .order_by(DuelFeedback.updated_at)
        )).all()
        fb_by_map: dict[int, list[DuelFeedback]] = {}
        for row in fb_rows:
            fb_by_map.setdefault(int(row.beatmap_id), []).append(row)
        found = []
        for assignment, revision in auto_rows:
            bid = int(assignment.beatmap_id)
            if assignment.slot not in PARTS or bid in open_reviews or catalog.barred(revision) or catalog.doubted(revision):
                continue
            if played_by_map.get(bid, 0) < FEEDBACK_MIN_PLAYED:
                continue
            votes = fb_by_map.get(bid, [])
            opinion = balance.weighed(votes, now)
            voices = opinion["voices"]
            if voices < FEEDBACK_MIN_VOTES or opinion["played"] < FEEDBACK_MIN_VOTES or (opinion["negatives"] / voices) > FEEDBACK_MAX_BAD:
                continue
            plain, views, plain_stars = await importer.seen_with_stars(session, revision.hash)
            if plain:
                sec = catalog.secondary_of(assignment)
                found.append(Example(plain, views, assignment.slot, int(revision.beatmapset_id or bid), 0, False,
                                     sec if sec in PARTS else None, False, False, None, (), feedback_verified=True, stars=plain_stars))
    return found

async def examples(factory) -> list[Example]:
    base = await corpus_examples(factory) + await decision_examples(factory)
    known_sets = {(ex.set_id, ex.slot) for ex in base}
    extra = [ex for ex in await feedback_examples(factory) if (ex.set_id, ex.slot) not in known_sets]
    return base + extra

def fingerprint(found: list[Example]) -> str:
    made = hashlib.sha256(b"kamerton-temp-floor-v7;")
    lines = sorted(f"{example.set_id}:{example.year}:{example.own:d}{example.decided:d}{example.feedback_verified:d}:{example.slot}:{example.secondary or ''}:"
                   f"{example.tier or ''}:{','.join(example.reasons)}:"
                   f"{','.join(f'{value:.6f}' for value in seen_vector(example.plain, example.views))}" for example in found)
    for line in lines:
        made.update(f"{line};".encode())
    return made.hexdigest()
