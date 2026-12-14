import math
from dataclasses import dataclass, field
from statistics import median
from typing import Any, Optional, Union

try:
    import numpy as np
except ImportError:
    np = None

from services.duels.features import FEATURE_VERSION
from services.duels.rules import RETIRED_SLOTS, SLOTS, reserved

MODEL_VERSION = "slots-logreg-v1"
OTHER = "OTHER"
CLASSES = SLOTS + (OTHER,)
Z_LIMIT = 5.0
OUTSIDE_SHARE = 0.20
HD2_MOST_AR = 8.5
HR2_LEAST_CS = 6.0


def hd2_ar_limit(stars: Optional[float] = None) -> float:
    if stars is None:
        return HD2_MOST_AR
    if float(stars) >= 8.0:
        return 9.0
    if float(stars) >= 6.5:
        return 8.8
    return HD2_MOST_AR

def _get(source: dict[str, Any], path: str) -> float:
    value: Any = source
    for key in path.split("."):
        if not isinstance(value, dict) or key not in value:
            return float("nan")
        value = value[key]
    try:
        return float(value)
    except (TypeError, ValueError):
        return float("nan")

PATHS = (
    "interval_ms.median", "interval_ms.p90", "spacing_radii.median", "spacing_radii.p90", "spacing_radii.p99",
    "angle_deg.median", "angle_deg.p90", "speed_px_ms.median", "speed_px_ms.p90", "speed_px_ms.p99",
    "rhythm_change.median", "rhythm_change.p90", "streams.share", "streams.chains",
    "streams.lengths.3-5", "streams.lengths.6-15", "streams.lengths.16-31", "streams.lengths.32-plus",
    "reading.visible.median", "reading.visible.p90", "reading.overlaps", "reading.true_overlaps", "reading.low_ar_density",
    "sliders.share", "sliders.speed.median", "sliders.speed.p90", "sliders.repeats",
    "sliders.kick_share", "sliders.curvature_p90", "sliders.quarter_end_share",
    "effective.ar", "effective.cs", "effective.od", "length_seconds",
    "aim_windows.2s.median", "aim_windows.2s.p90", "aim_windows.2s.max", "aim_windows.10s.p90", "aim_windows.30s.loaded_share",
    "tap_windows.2s.median", "tap_windows.2s.p90", "tap_windows.2s.max", "tap_windows.10s.p90", "tap_windows.30s.loaded_share",
    "snaps.triplet", "snaps.change",
    "strain.aim", "strain.speed", "strain.speed_aim_ratio", "strain.slider_factor", "strain.peak_concentration",
    "patterns.bpm", "patterns.quarter_bpm_p90", "patterns.jump_spacing_p90",
    "patterns.stream_spacing_median", "patterns.stream_spacing_p90",
    "patterns.alt_share", "patterns.burst_share", "patterns.long_stream_share",
    "patterns.alt_bpm_median", "patterns.alt_bpm_p90", "patterns.alt_chain_p90",
    "patterns.alt_long_share", "patterns.alt_spacing_median", "patterns.alt_angle_median",
    "patterns.alt_slider_ratio",
    "variety.style_spread", "variety.balance",
)

VIEWS = (
    ("NFDT", ("interval_ms.median", "interval_ms.p90", "speed_px_ms.median", "speed_px_ms.p90", "speed_px_ms.p99", "aim_windows.2s.p90",
              "aim_windows.2s.max", "tap_windows.2s.median", "tap_windows.2s.p90", "tap_windows.2s.max", "effective.ar", "effective.od",
              "length_seconds", "strain.aim", "strain.speed", "strain.speed_aim_ratio", "patterns.quarter_bpm_p90", "patterns.jump_spacing_p90")),
    ("NFHR", ("spacing_radii.median", "spacing_radii.p90", "speed_px_ms.p90", "aim_windows.2s.p90", "aim_windows.2s.max", "effective.cs",
              "effective.ar", "effective.od", "strain.aim", "strain.speed", "patterns.jump_spacing_p90", "patterns.stream_spacing_p90")),
)
SEEN = PATHS + tuple(f"{mods}:{path}" for mods, paths in VIEWS for path in paths)

def seen_vector(features: dict[str, Any], views: Optional[dict[str, dict[str, Any]]] = None, paths: tuple[str, ...] = SEEN) -> list[float]:
    found = vector(features)
    for name in paths[len(PATHS):]:
        mods, path = name.split(":", 1)
        found.append(_get((views or {}).get(mods) or {}, path))
    return found

def vector(features: dict[str, Any]) -> list[float]:
    found = [_get(features, path) for path in PATHS]
    objects = max(1.0, _get(features, "objects") if math.isfinite(_get(features, "objects")) else 1.0)
    for name in ("streams.chains", "reading.overlaps", "reading.true_overlaps", "sliders.repeats", "streams.lengths.3-5", "streams.lengths.6-15",
                 "streams.lengths.16-31", "streams.lengths.32-plus"):
        index = PATHS.index(name)
        found[index] = found[index] / objects
    return found

@dataclass
class Normaliser:
    centre: list[float]
    spread: list[float]
    low: list[float]
    high: list[float]

    @classmethod
    def fit(cls, rows: list[list[float]]) -> "Normaliser":
        centre, spread, low, high = [], [], [], []
        for column in zip(*rows):
            values = sorted(value for value in column if math.isfinite(value))
            if not values:
                centre.append(0.0), spread.append(1.0), low.append(0.0), high.append(0.0)
                continue
            q1, q3 = _quantile(values, 0.25), _quantile(values, 0.75)
            centre.append(median(values))
            spread.append((q3 - q1) or 1.0)
            low.append(_quantile(values, 0.01))
            high.append(_quantile(values, 0.99))
        return cls(centre, spread, low, high)

    def apply(self, row: list[float]) -> list[float]:
        return [0.0 if not math.isfinite(value) else max(-Z_LIMIT, min(Z_LIMIT, (value - c) / s))
                for value, c, s in zip(row, self.centre, self.spread)]

    def outside(self, row: list[float]) -> bool:
        missing = sum(1 for value in row if not math.isfinite(value))
        beyond = sum(1 for value, lo, hi in zip(row, self.low, self.high) if math.isfinite(value) and not lo <= value <= hi)
        return missing > 0 or beyond > OUTSIDE_SHARE * len(row)

def _quantile(values: list[float], share: float) -> float:
    spot = (len(values) - 1) * share
    low, high = math.floor(spot), math.ceil(spot)
    return values[low] + (values[high] - values[low]) * (spot - low)

def _softmax(scores: list[float]) -> list[float]:
    top = max(scores)
    raised = [math.exp(score - top) for score in scores]
    total = sum(raised)
    return [value / total for value in raised]

@dataclass
class Prediction:
    slot: Optional[str]
    probability: float
    margin: float
    probabilities: dict[str, float]
    outside: bool
    reasons: list[tuple[str, float]] = field(default_factory=list)
    levels: dict[str, float] = field(default_factory=dict)

def _numbers(values: Any, width: int, what: str) -> list[float]:
    if not isinstance(values, list) or len(values) != width \
            or not all(isinstance(value, (int, float)) and not isinstance(value, bool) and math.isfinite(value) for value in values):
        raise ValueError(f"{what} does not fit the model")
    return [float(value) for value in values]

def _matrix(rows: Any, height: int, width: int, what: str) -> list[list[float]]:
    if not isinstance(rows, list) or len(rows) != height:
        raise ValueError(f"{what} does not fit the model")
    return [_numbers(row, width, what) for row in rows]

def checked_normaliser(body: dict[str, Any], width: int) -> Normaliser:
    found = Normaliser(*(_numbers(body.get(name), width, name) for name in ("centre", "spread", "low", "high")))
    if not all(value > 0 for value in found.spread):
        raise ValueError("spread does not fit the model")
    return found

def targets_of(labels: list[str], classes: tuple[str, ...], also: Optional[list[Optional[str]]], share: Union[float, list[float]]) -> list[list[float]]:
    found = []
    for at, label in enumerate(labels):
        second = also[at] if also is not None else None
        part = share[at] if isinstance(share, list) else share
        line = [0.0] * len(classes)
        if second in classes and second != label and part > 0:
            line[classes.index(label)], line[classes.index(second)] = 1.0 - part, part
        else:
            line[classes.index(label)] = 1.0
        found.append(line)
    return found

def _effective_weights(labels: list[str], sample_weights: Optional[list[float]], class_balance: float) -> list[float]:
    base = [float(w) for w in sample_weights] if sample_weights is not None else [1.0] * len(labels)
    if class_balance > 0.0 and labels:
        counts: dict[str, int] = {}
        for label in labels:
            counts[label] = counts.get(label, 0) + 1
        working_counts = [counts[slot] for slot in SLOTS if counts.get(slot, 0) > 0]
        mean_count = (sum(working_counts) / len(working_counts)) if working_counts else (len(labels) / max(1, len(counts)))
        balanced = []
        for weight, label in zip(base, labels):
            if label in SLOTS:
                factor = (mean_count / max(1, counts[label])) ** class_balance
                balanced.append(weight * max(0.85, min(1.45, factor)))
            else:
                balanced.append(weight * 0.70)
        base = balanced
    total = sum(base)
    if total > 0:
        scale = len(base) / total
        base = [w * scale for w in base]
    return base


def calibrate_temperature(logits_list: list[list[float]], targets: list[list[float]],
                          weights: Optional[list[float]] = None,
                          truths: Optional[list[str]] = None,
                          classes: Optional[tuple[str, ...]] = None,
                          target_precision: float = 0.90) -> float:
    if len(logits_list) < 6:
        return 1.0
    reg = 0.05 if len(logits_list) < 24 else 0.01
    if np is not None:
        logits = np.asarray(logits_list, dtype=np.float64)
        target = np.asarray(targets, dtype=np.float64)
        sw = np.asarray(weights if weights is not None else [1.0] * len(logits_list), dtype=np.float64)
        total_w = float(np.sum(sw)) or 1.0

        def nll_loss(temp: float) -> float:
            scaled = logits / temp
            scaled = scaled - np.max(scaled, axis=1, keepdims=True)
            log_probs = scaled - np.log(np.sum(np.exp(scaled), axis=1, keepdims=True))
            nll = -float(np.sum(sw[:, None] * target * log_probs)) / total_w
            return nll + reg * (math.log(temp) ** 2)

        def confident_stats(temp: float) -> tuple[int, int]:
            if truths is None or classes is None:
                return 0, 0
            scaled = logits / temp
            scaled = scaled - np.max(scaled, axis=1, keepdims=True)
            exp = np.exp(scaled)
            probs = exp / np.sum(exp, axis=1, keepdims=True)
            order = np.argsort(-probs, axis=1)
            best = order[:, 0]
            second = order[:, 1] if probs.shape[1] > 1 else best
            best_p = probs[np.arange(len(probs)), best]
            second_p = probs[np.arange(len(probs)), second] if probs.shape[1] > 1 else np.zeros_like(best_p)
            margin = best_p - second_p
            count = right = 0
            for idx, (b_idx, p_val, m_val) in enumerate(zip(best, best_p, margin)):
                slot = classes[int(b_idx)]
                if slot in SLOTS and p_val >= 0.80 and m_val >= 0.20:
                    count += 1
                    if truths[idx] == slot:
                        right += 1
            return count, right
    else:
        sw_list = weights if weights is not None else [1.0] * len(logits_list)
        total_w = sum(sw_list) or 1.0

        def nll_loss(temp: float) -> float:
            nll = 0.0
            for row, tgt, w in zip(logits_list, targets, sw_list):
                scaled = [v / temp for v in row]
                top = max(scaled)
                lse = top + math.log(sum(math.exp(v - top) for v in scaled))
                nll -= w * sum(t * (v - lse) for t, v in zip(tgt, scaled) if t)
            return nll / total_w + reg * (math.log(temp) ** 2)

        def confident_stats(temp: float) -> tuple[int, int]:
            if truths is None or classes is None:
                return 0, 0
            count = right = 0
            for row, truth in zip(logits_list, truths):
                probs = _softmax([v / temp for v in row])
                ranked = sorted(range(len(classes)), key=lambda k: -probs[k])
                b_idx = ranked[0]
                s_idx = ranked[1] if len(ranked) > 1 else b_idx
                p_val = probs[b_idx]
                m_val = p_val - (probs[s_idx] if len(ranked) > 1 else 0.0)
                slot = classes[b_idx]
                if slot in SLOTS and p_val >= 0.80 and m_val >= 0.20:
                    count += 1
                    if truth == slot:
                        right += 1
            return count, right

    grid = [round(0.70 + 0.02 * i, 2) for i in range(19)]  # 0.70 .. 1.06
    nll_by_t = {temp: nll_loss(temp) for temp in grid}
    best_t = min(grid, key=lambda temp: nll_by_t[temp])
    best_nll = nll_by_t[best_t]

    if truths is not None and classes is not None and len(logits_list) >= 30:
        min_count = max(10, int(0.05 * len(logits_list)))
        passing = []
        for temp in grid:
            if nll_by_t[temp] > best_nll + 0.12:
                continue
            count, right = confident_stats(temp)
            if count >= min_count and right / count >= target_precision:
                passing.append((count, right / count, -nll_by_t[temp], temp))
        if passing:
            return round(max(passing)[3], 4)

    return round(best_t, 4)


def calibrate_slot_temperatures(logits_list: list[list[float]], truths: list[str],
                                classes: tuple[str, ...], base_temp: float,
                                target_precision: float = 0.945) -> dict[str, float]:
    if len(logits_list) < 30 or not truths:
        return {}
    by_slot: dict[str, list[tuple[list[float], str]]] = {}
    for row, truth in zip(logits_list, truths):
        best_idx = max(range(len(row)), key=row.__getitem__)
        slot = classes[best_idx]
        if slot in SLOTS:
            by_slot.setdefault(slot, []).append((row, truth))
    found: dict[str, float] = {}
    low_t = max(0.92, round(base_temp * 0.96, 2))
    high_t = min(1.85, max(1.50, round(base_temp * 1.75, 2)))
    steps = max(1, int(round((high_t - low_t) / 0.02)))
    grid = [round(low_t + 0.02 * i, 2) for i in range(steps + 1)]
    for slot, items in by_slot.items():
        if len(items) < 10:
            continue
        def eval_t(temp: float) -> tuple[int, int]:
            count = right = 0
            for row, truth in items:
                probs = _softmax([v / temp for v in row])
                ranked = sorted(range(len(classes)), key=lambda k: -probs[k])
                p_val = probs[ranked[0]]
                m_val = p_val - (probs[ranked[1]] if len(ranked) > 1 else 0.0)
                if p_val >= 0.80 and m_val >= 0.20:
                    count += 1
                    if truth == slot:
                        right += 1
            return count, right

        passing = []
        for temp in grid:
            count, right = eval_t(temp)
            if count >= 8 and right / count >= target_precision:
                passing.append((count, right / count, temp))
        if not passing:
            for temp in grid:
                count, right = eval_t(temp)
                if count >= 5 and right / count >= target_precision:
                    passing.append((count, right / count, temp))
        if passing:
            chosen = round(max(passing)[2], 4)
            if abs(chosen - base_temp) >= 0.015:
                found[slot] = chosen
        else:
            base_count, base_right = eval_t(base_temp)
            if base_count >= 5 and base_right / base_count < target_precision - 0.03:
                best_prec = []
                for temp in grid:
                    count, right = eval_t(temp)
                    if count >= 5:
                        best_prec.append((right / count, count, temp))
                if best_prec:
                    found[slot] = round(max(best_prec)[2], 4)
                else:
                    found[slot] = round(min(1.85, max(1.25, base_temp + 0.30)), 4)
    return found


@dataclass
class SlotModel:
    normaliser: Normaliser
    weights: list[list[float]]
    bias: list[float]
    version: str = MODEL_VERSION
    classes: tuple[str, ...] = CLASSES
    paths: tuple[str, ...] = PATHS
    temperature: float = 1.0

    @classmethod
    def fit(cls, rows: list[list[float]], labels: list[str], strength: float = 0.01, steps: int = 400, rate: float = 0.5,
            paths: tuple[str, ...] = PATHS, also: Optional[list[Optional[str]]] = None, share: Union[float, list[float]] = 0.0,
            progress=None, sample_weights: Optional[list[float]] = None, class_balance: float = 0.0,
            temperature: float = 1.0) -> "SlotModel":
        seconds = also or [None] * len(labels)
        parts = share if isinstance(share, list) else [share] * len(labels)
        weights_in = sample_weights if sample_weights is not None else [1.0] * len(labels)
        has_other = OTHER in labels or any(second == OTHER for second in seconds)
        classes = SLOTS + tuple(sorted({label for label in list(labels) + list(seconds) if label and reserved(label)})) + ((OTHER,) if has_other else ())
        kept = [(row, label, second, part, weight) for row, label, second, part, weight in zip(rows, labels, seconds, parts, weights_in) if label in classes]
        rows = [item[0] for item in kept]
        labels = [item[1] for item in kept]
        seconds = [item[2] for item in kept]
        share = [item[3] for item in kept]
        eff_weights = _effective_weights(labels, [item[4] for item in kept], class_balance)
        normaliser = Normaliser.fit(rows)
        data = [normaliser.apply(row) for row in rows]
        targets = targets_of(labels, classes, seconds, share)
        width = len(paths)
        num_classes = len(classes)
        if not data:
            return cls(normaliser, [[0.0] * width for _ in classes], [0.0] * num_classes, MODEL_VERSION, classes, paths, temperature)
        tick = max(1, steps // 100)
        if np is not None:
            X = np.asarray(data, dtype=np.float64)
            Y = np.asarray(targets, dtype=np.float64)
            sw = np.asarray(eff_weights, dtype=np.float64)[:, None]
            total_w = float(np.sum(sw)) or 1.0
            W = np.zeros((num_classes, width), dtype=np.float64)
            b = np.zeros(num_classes, dtype=np.float64)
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
            return cls(normaliser, W.tolist(), b.tolist(), MODEL_VERSION, classes, paths, temperature)
        weights = [[0.0] * width for _ in classes]
        bias = [0.0] * num_classes
        total_w = sum(eff_weights) or 1.0
        for step in range(steps):
            grad_w = [[0.0] * width for _ in classes]
            grad_b = [0.0] * num_classes
            for row, target, sw_i in zip(data, targets, eff_weights):
                probabilities = _softmax([b_k + sum(w * x for w, x in zip(ws, row)) for ws, b_k in zip(weights, bias)])
                for k, probability in enumerate(probabilities):
                    error = (probability - target[k]) * sw_i
                    grad_b[k] += error
                    line = grad_w[k]
                    for j, x in enumerate(row):
                        line[j] += error * x
            for k in range(num_classes):
                bias[k] -= rate * grad_b[k] / total_w
                for j in range(width):
                    weights[k][j] -= rate * (grad_w[k][j] / total_w + strength * weights[k][j])
            if progress is not None and ((step + 1) % tick == 0 or step + 1 == steps):
                progress(step + 1)
        return cls(normaliser, weights, bias, MODEL_VERSION, classes, paths, temperature)

    def raw_scores(self, raw: list[float]) -> tuple[list[float], list[float]]:
        row = self.normaliser.apply(raw)
        scores = [b + sum(w * x for w, x in zip(ws, row)) for ws, b in zip(self.weights, self.bias)]
        return row, scores

    def predict(self, features: dict[str, Any], base_ar: float, hr_cs: float, views: Optional[dict[str, dict[str, Any]]] = None,
                stars: Optional[float] = None) -> Prediction:
        raw = seen_vector(features, views, self.paths)
        row, scores = self.raw_scores(raw)
        classes = self.classes
        temp = self.temperature if self.temperature > 0 else 1.0
        ar_limit = hd2_ar_limit(stars)
        allowed = [name != "HD2" or base_ar <= ar_limit for name in classes]
        allowed = [ok and (name != "HR2" or hr_cs >= HR2_LEAST_CS) for ok, name in zip(allowed, classes)]
        kept = [score / temp if ok else -math.inf for score, ok in zip(scores, allowed)]
        probabilities = _softmax(kept)
        ranked = sorted(range(len(classes)), key=lambda k: -probabilities[k])
        best = ranked[0]
        second = next((k for k in ranked[1:] if classes[k] != OTHER), None)
        margin = probabilities[best] - (probabilities[second] if second is not None else 0.0)
        reasons = sorted(((self.paths[j], self.weights[best][j] * row[j]) for j in range(len(self.paths))), key=lambda pair: -abs(pair[1]))[:5]
        outside = self.normaliser.outside(raw)
        slot = classes[best] if classes[best] in SLOTS and not outside else None
        return Prediction(slot, probabilities[best], margin, dict(zip(classes, probabilities)), outside, reasons, levels_of(self.paths, row, reasons))

    def dump(self) -> dict[str, Any]:
        return {"version": self.version, "features": FEATURE_VERSION, "paths": list(self.paths), "classes": list(self.classes), "weights": self.weights, "bias": self.bias,
                "centre": self.normaliser.centre, "spread": self.normaliser.spread, "low": self.normaliser.low,
                "high": self.normaliser.high, "temperature": self.temperature}

    @classmethod
    def load(cls, body: dict[str, Any], allowed: tuple[tuple[str, ...], ...] = (PATHS, SEEN)) -> "SlotModel":
        classes = tuple(body.get("classes") or ())
        paths = tuple(body.get("paths") or ())
        if paths not in allowed or body.get("features", FEATURE_VERSION) != FEATURE_VERSION:
            raise ValueError("model was built for other features")
        extra = classes[len(SLOTS):-1] if classes[-1:] == (OTHER,) else classes[len(SLOTS):]
        if classes[:len(SLOTS)] != SLOTS or not all(reserved(name) or name in RETIRED_SLOTS for name in extra) \
                or len(body.get("weights") or ()) != len(classes) or len(body.get("bias") or ()) != len(classes):
            raise ValueError("model was built for other classes")
        raw_temp = body.get("temperature", 1.0)
        if isinstance(raw_temp, bool) or not isinstance(raw_temp, (int, float)) or not math.isfinite(raw_temp) or not 0.1 <= float(raw_temp) <= 10.0:
            raise ValueError("temperature does not fit the model")
        return cls(checked_normaliser(body, len(paths)), _matrix(body["weights"], len(classes), len(paths), "weights"),
                   _numbers(body["bias"], len(classes), "bias"), body.get("version", MODEL_VERSION), classes, paths, float(raw_temp))

def levels_of(paths: tuple[str, ...], row: list[float], reasons: list[tuple[str, float]]) -> dict[str, float]:
    at = {path: j for j, path in enumerate(paths)}
    return {name: row[at[name]] for name, _ in reasons if name in at}

def report(truth: list[str], guessed: list[Optional[str]]) -> dict[str, Any]:
    seen = set(truth) | set(guessed)
    names = list(SLOTS) + sorted({name for name in seen if name and reserved(name)}) + ([OTHER] if OTHER in seen else [])
    per_slot = {}
    for name in names:
        hit = sum(1 for t, g in zip(truth, guessed) if g == name and t == name)
        said = sum(1 for g in guessed if g == name)
        real = sum(1 for t in truth if t == name)
        precision = hit / said if said else 0.0
        recall = hit / real if real else 0.0
        f1 = 2 * precision * recall / (precision + recall) if precision + recall else 0.0
        per_slot[name] = {"precision": precision, "recall": recall, "f1": f1, "support": real}
    present = [name for name in SLOTS if per_slot[name]["support"]]
    macro = sum(per_slot[name]["f1"] for name in present) / len(present) if present else 0.0
    every = [name for name in names if per_slot[name]["support"]]
    confusion = {t: {g or "NONE": sum(1 for a, b in zip(truth, guessed) if a == t and (b or "NONE") == (g or "NONE"))
                     for g in names + ["NONE"]} for t in names}
    confusion_top = {
        t: dict(sorted(((pred, cnt) for pred, cnt in row.items() if pred != t and cnt > 0), key=lambda kv: (-kv[1], kv[0]))[:4])
        for t, row in confusion.items() if per_slot[t]["support"] and any(cnt > 0 for pred, cnt in row.items() if pred != t)
    }
    return {"per_slot": per_slot, "macro_f1": macro, "macro_f1_all": sum(per_slot[name]["f1"] for name in every) / len(every) if every else 0.0,
            "confusion": confusion, "confusion_top": confusion_top, "count": len(truth)}

def grouped_split(keys: list[tuple[int, int]], test_years: set[int]) -> tuple[list[int], list[int]]:
    held_sets = {set_id for set_id, year in keys if year in test_years}
    train = [i for i, (set_id, year) in enumerate(keys) if year not in test_years and set_id not in held_sets]
    test = [i for i, (set_id, year) in enumerate(keys) if year in test_years]
    return train, test
