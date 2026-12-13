import math
from statistics import median
from typing import Any

from services.duels.osu_file import Beatmap, HitObject

FEATURE_VERSION = "features-v5"
WINDOWS = (2.0, 10.0, 30.0)
STREAM_SPREAD = 0.12
STREAM_LEAST = 3
STREAM_BINS = ((3, 5), (6, 15), (16, 31), (32, None))
LOADED = 0.5
SNAPS = (("half", 1 / 2, 1 / 2), ("quarter", 1 / 4, 1 / 4), ("quarter", 3 / 4, 1 / 4), ("third", 1 / 3, 1 / 3), ("third", 2 / 3, 1 / 3),
         ("sixth", 1 / 6, 1 / 6), ("eighth", 1 / 8, 1 / 8), ("whole", 1.0, 1.0))
SNAP_SLACK_MS = 2.5
SNAP_SLACK = 0.03

def radius(cs: float) -> float:
    return 54.4 - 4.48 * cs

def preempt(ar: float) -> float:
    return 1200 + 600 * (5 - ar) / 5 if ar < 5 else 1200 - 750 * (ar - 5) / 5

def apply_mods(beatmap: Beatmap, mods: str) -> tuple[float, float, float, float, bool]:
    cs, ar, od, rate = beatmap.cs, beatmap.ar, beatmap.od, 1.0
    if "HR" in mods:
        cs, ar, od = min(10.0, cs * 1.3), min(10.0, ar * 1.4), min(10.0, od * 1.4)
    if "EZ" in mods:
        cs, ar, od = cs / 2, ar / 2, od / 2
    if "DT" in mods or "NC" in mods:
        rate = 1.5
    elif "HT" in mods:
        rate = 0.75
    if rate != 1.0:
        ar_ms = preempt(ar) / rate
        ar = 5 + (1200 - ar_ms) * 5 / 750 if ar_ms <= 1200 else 5 - (ar_ms - 1200) * 5 / 600
        window = (80 - 6 * od) / rate
        od = (80 - window) / 6
    return cs, ar, od, rate, "HR" in mods

def _percentile(values: list[float], share: float) -> float:
    if not values:
        return 0.0
    ordered = sorted(values)
    spot = (len(ordered) - 1) * share
    low, high = math.floor(spot), math.ceil(spot)
    return ordered[low] + (ordered[high] - ordered[low]) * (spot - low)

def _summary(values: list[float]) -> dict[str, float]:
    return {"median": median(values) if values else 0.0, "p90": _percentile(values, 0.9), "p99": _percentile(values, 0.99),
            "max": max(values) if values else 0.0}

def _angle(a, b, c) -> float:
    first = (a[0] - b[0], a[1] - b[1])
    second = (c[0] - b[0], c[1] - b[1])
    lengths = math.hypot(*first) * math.hypot(*second)
    if lengths < 1e-6:
        return 0.0
    cosine = max(-1.0, min(1.0, (first[0] * second[0] + first[1] * second[1]) / lengths))
    return math.degrees(math.acos(cosine))

def _end(item: HitObject, flip: bool) -> tuple[float, float]:
    if item.kind == "slider" and item.path:
        x, y = item.path[-1] if item.repeats % 2 == 1 else item.path[0]
    else:
        x, y = item.x, item.y
    return (x, 384 - y) if flip else (x, y)

def _start(item: HitObject, flip: bool) -> tuple[float, float]:
    return (item.x, 384 - item.y) if flip else (item.x, item.y)

def streams(times: list[float]) -> list[int]:
    chains: list[int] = []
    current: list[float] = times[:1]
    for moment in times[1:]:
        trial = current + [moment]
        gaps = [b - a for a, b in zip(trial, trial[1:])]
        middle = median(gaps)
        if middle > 0 and all(abs(gap - middle) <= STREAM_SPREAD * middle for gap in gaps):
            current = trial
            continue
        if len(current) >= STREAM_LEAST:
            chains.append(len(current))
        current = [current[-1], moment]
    if len(current) >= STREAM_LEAST:
        chains.append(len(current))
    return chains

def _stream_chains(circles: list[float], reds: list[Any], rate: float) -> list[int]:
    """Identify chains whose cadence matches 1/4 streams rather than 1/2 jumps or alternates."""
    chains: list[int] = []
    current: list[float] = circles[:1]
    red_at = 0

    def is_stream_gap(mid_ms: float, time_ms: float) -> bool:
        nonlocal red_at
        if reds:
            while red_at + 1 < len(reds) and reds[red_at + 1].time <= time_ms + 1:
                red_at += 1
            beat_ms = reds[red_at].beat_length / rate
            return mid_ms <= 0.36 * beat_ms
        return mid_ms <= 115.0 / rate

    def commit(group: list[float]) -> None:
        if len(group) < STREAM_LEAST:
            return
        gaps = [b - a for a, b in zip(group, group[1:])]
        if gaps and is_stream_gap(median(gaps), group[0] * rate):
            chains.append(len(group))

    for moment in circles[1:]:
        trial = current + [moment]
        gaps = [b - a for a, b in zip(trial, trial[1:])]
        middle = median(gaps)
        if middle > 0 and all(abs(gap - middle) <= STREAM_SPREAD * middle for gap in gaps):
            current = trial
            continue
        commit(current)
        current = [current[-1], moment]
    commit(current)
    return chains


def _half_chains(is_half: list[bool]) -> list[int]:
    chains: list[int] = []
    run = 0
    for flag in is_half:
        if flag:
            run += 1
        else:
            if run >= 2:
                chains.append(run + 1)
            run = 0
    if run >= 2:
        chains.append(run + 1)
    return chains


def _snap(gap: float, beat: float) -> str:
    if beat <= 0 or gap > 2 * beat + SNAP_SLACK_MS:
        return "long"
    for name, part, _ in SNAPS:
        expected = beat * part
        if abs(gap - expected) <= max(SNAP_SLACK_MS, SNAP_SLACK * expected):
            return name
    return "odd"

def snaps(beatmap: Beatmap) -> dict[str, float]:
    reds = [point for point in beatmap.timing if point.uninherited]
    items = [item for item in beatmap.objects if item.kind != "spinner"]
    found, at = [], 0
    for before, after in zip(items, items[1:]):
        while at + 1 < len(reds) and reds[at + 1].time <= before.time + 1:
            at += 1
        found.append(_snap(after.time - before.time, reds[at].beat_length if reds else 0.0))
    near = [name for name in found if name != "long"]
    counted = {name: sum(1 for held in near if held == name) / max(1, len(near)) for name in ("half", "quarter", "third", "sixth", "eighth", "whole", "odd")}
    dense = [name for name in near if name not in ("whole", "odd")]
    changes = sum(1 for a, b in zip(dense, dense[1:]) if a != b)
    tempos = {round(60000 / point.beat_length, 1) for point in reds if point.beat_length > 0}
    return {**counted, "triplet": counted["third"] + counted["sixth"], "change": changes / max(1, len(dense) - 1),
            "breaks": sum(1 for name in found if name == "long") / max(1, len(found)), "tempo_changes": float(max(0, len(tempos) - 1))}

def windows(moments: list[float], loads: list[float], length: float, size: float) -> dict[str, float]:
    if not moments:
        return {"median": 0.0, "p90": 0.0, "p99": 0.0, "max": 0.0, "loaded_share": 0.0, "longest_rest": 0.0}
    step = size / 2
    values, start = [], moments[0]
    while start < moments[-1] + 1e-9:
        end = start + size
        inside = [load for moment, load in zip(moments, loads) if start <= moment < end]
        values.append(sum(inside) / size)
        start += step
    peak = max(values) if values else 0.0
    loaded = [value >= LOADED * peak for value in values] if peak > 0 else []
    longest, current = 0, 0
    for busy in loaded:
        current = 0 if busy else current + 1
        longest = max(longest, current)
    found = _summary(values)
    found["loaded_share"] = sum(loaded) / len(loaded) if loaded else 0.0
    found["longest_rest"] = longest * step
    return found

def _slider_curvature(path: list[tuple[float, float]]) -> float:
    if len(path) < 3:
        return 0.0
    step = max(1, len(path) // 12)
    pts = path[::step]
    if pts[-1] != path[-1]:
        pts = pts + [path[-1]]
    total = 0.0
    for a, b, c in zip(pts, pts[1:], pts[2:]):
        d1 = math.hypot(b[0] - a[0], b[1] - a[1])
        d2 = math.hypot(c[0] - b[0], c[1] - b[1])
        if d1 < 1e-4 or d2 < 1e-4:
            continue
        ang = _angle(a, b, c)
        total += math.radians(max(0.0, 180.0 - ang))
    return total


def _weighted_peaks(sections: dict[int, float]) -> float:
    if not sections:
        return 0.0
    ordered = sorted(sections.values(), reverse=True)
    total = 0.0
    weight = 1.0
    for value in ordered:
        total += value * weight
        weight *= 0.9
    return math.sqrt(max(0.0, total)) * 0.26


def _strain(items: list[HitObject], times: list[float], gaps: list[float], spacing: list[float],
            angles: list[float], size: float, rate: float) -> dict[str, float]:
    aim_sec: dict[int, float] = {}
    aim_circ_sec: dict[int, float] = {}
    spd_sec: dict[int, float] = {}
    tot_sec: dict[int, float] = {}
    cur_aim = cur_aim_circ = cur_spd = 0.0
    for index in range(1, len(items)):
        dt = max(0.045, (times[index] - times[index - 1]) / 1000.0)
        aim_decay = 0.15 ** dt
        spd_decay = 0.30 ** dt
        jump_vel = spacing[index - 1] / max(0.05, dt)
        angle_bonus = 1.0 + (0.35 * max(0.0, (120.0 - angles[index - 2]) / 120.0) if index >= 2 else 0.0)
        prev = items[index - 1]
        slider_vel = 0.0
        if prev.kind == "slider":
            s_dur = max(0.05, (prev.end_time - prev.time) / (1000.0 * rate))
            slider_vel = (prev.length * prev.repeats) / (2.0 * max(1.0, size) * s_dur)
        cur_aim_circ = cur_aim_circ * aim_decay + jump_vel * angle_bonus
        cur_aim = cur_aim * aim_decay + jump_vel * angle_bonus + 0.65 * slider_vel
        rhythm_mult = 1.0
        if index >= 2 and gaps[index - 1] > 0 and gaps[index - 2] > 0:
            rhythm_mult += 0.35 * min(1.5, abs(math.log(gaps[index - 1] / gaps[index - 2])))
        flow_bonus = 1.0 + (0.25 * min(2.0, spacing[index - 1]) if dt <= 0.14 else 0.0)
        cur_spd = cur_spd * spd_decay + (1.0 / dt) * rhythm_mult * flow_bonus
        sec = int(times[index] // 400.0)
        if cur_aim > aim_sec.get(sec, 0.0):
            aim_sec[sec] = cur_aim
        if cur_aim_circ > aim_circ_sec.get(sec, 0.0):
            aim_circ_sec[sec] = cur_aim_circ
        if cur_spd > spd_sec.get(sec, 0.0):
            spd_sec[sec] = cur_spd
        combined = cur_aim + cur_spd
        if combined > tot_sec.get(sec, 0.0):
            tot_sec[sec] = combined
    aim_rating = _weighted_peaks(aim_sec)
    aim_circ_rating = _weighted_peaks(aim_circ_sec)
    speed_rating = _weighted_peaks(spd_sec)
    slider_factor = max(0.3, min(1.0, aim_circ_rating / max(0.1, aim_rating))) if aim_rating > 0 else 1.0
    speed_aim_ratio = speed_rating / max(0.1, aim_rating) if aim_rating > 0 else 0.0
    sec_vals = list(tot_sec.values())
    peak_conc = (max(sec_vals) / max(1e-6, _percentile(sec_vals, 0.90))) if sec_vals else 1.0
    return {
        "aim": round(aim_rating, 4),
        "speed": round(speed_rating, 4),
        "speed_aim_ratio": round(speed_aim_ratio, 4),
        "slider_factor": round(slider_factor, 4),
        "peak_concentration": round(min(5.0, peak_conc), 4),
    }


def _variety(seconds: list[float], items: list[HitObject], aim_load: list[float], tap_load: list[float],
             aim_rating: float, speed_rating: float) -> dict[str, float]:
    balance = min(aim_rating, speed_rating) / max(0.1, max(aim_rating, speed_rating)) if max(aim_rating, speed_rating) > 0 else 0.0
    if len(seconds) < 20:
        return {"style_spread": 0.0, "balance": round(balance, 4)}
    start = seconds[0]
    buckets: dict[int, list[int]] = {}
    for idx, moment in enumerate(seconds):
        buckets.setdefault(int((moment - start) // 30.0), []).append(idx)
    slider_shares, fast_shares, aim_means = [], [], []
    for idxs in buckets.values():
        if len(idxs) < 10:
            continue
        slider_shares.append(sum(1 for i in idxs if items[i].kind == "slider") / len(idxs))
        fast_shares.append(sum(1 for i in idxs if tap_load[i] >= 8.0) / len(idxs))
        aim_means.append(sum(aim_load[i] for i in idxs) / len(idxs))
    if len(aim_means) < 2:
        return {"style_spread": 0.0, "balance": round(balance, 4)}
    mean_aim = sum(aim_means) / len(aim_means)
    aim_std = math.sqrt(sum((v - mean_aim) ** 2 for v in aim_means) / len(aim_means))
    aim_cv = aim_std / max(1e-6, mean_aim)
    style_spread = 0.5 * ((max(slider_shares) - min(slider_shares)) + (max(fast_shares) - min(fast_shares))) + 0.25 * min(2.0, aim_cv)
    return {"style_spread": round(style_spread, 4), "balance": round(balance, 4)}


def analyse(beatmap: Beatmap, mods: str = "") -> dict[str, Any]:
    cs, ar, od, rate, flip = apply_mods(beatmap, mods)
    size = radius(cs)
    items = [item for item in beatmap.objects if item.kind != "spinner"]
    times = [item.time / rate for item in items]
    seconds = [moment / 1000 for moment in times]
    reds = [point for point in beatmap.timing if point.uninherited]
    gaps, distances, spacing, angles, speeds = [], [], [], [], []
    eff_beats: list[float] = []
    red_at = 0
    for index in range(1, len(items)):
        while red_at + 1 < len(reds) and reds[red_at + 1].time <= items[index - 1].time + 1:
            red_at += 1
        eff_beats.append((reds[red_at].beat_length / rate) if reds else 0.0)
        gap = max(1.0, times[index] - (items[index - 1].end_time / rate))
        jump = math.dist(_end(items[index - 1], flip), _start(items[index], flip))
        gaps.append(times[index] - times[index - 1])
        distances.append(jump)
        spacing.append(jump / (2 * size))
        speeds.append(jump / gap)
        if index >= 2:
            angles.append(_angle(_end(items[index - 2], flip), _start(items[index - 1], flip), _start(items[index], flip)))
    circles = [items[i].time / rate for i in range(len(items)) if items[i].kind == "circle"]
    chains = streams(circles)
    bins = {f"{low}-{high or 'plus'}": sum(1 for length in chains if length >= low and (high is None or length <= high))
            for low, high in STREAM_BINS}
    window_ms = preempt(ar)
    visible = []
    true_overlaps = 0
    starts = [_start(item, flip) for item in items]
    for index, moment in enumerate(times):
        visible.append(sum(1 for other in times[index:index + 40] if other - moment < window_ms))
        for j in range(index + 1, min(len(items), index + 25)):
            dt_ms = times[j] - moment
            if dt_ms > 0.95 * window_ms:
                break
            if dt_ms >= 0.35 * window_ms and math.dist(starts[index], starts[j]) < 2.5 * size:
                true_overlaps += 1
    overlaps = sum(1 for index in range(1, len(items)) if distances[index - 1] < 2 * size and gaps[index - 1] > window_ms / 2)
    low_ar_density = _percentile([float(v) for v in visible], 0.9) * max(0.0, (9.5 - ar) / 3.0)
    sliders = [item for item in items if item.kind == "slider"]
    slider_speed = [item.length * item.repeats / max(1.0, (item.end_time - item.time) / rate) for item in sliders]
    slider_curv = [_slider_curvature(item.path) for item in sliders]
    kick_sliders = 0
    quarter_ends = 0
    slider_transitions = 0
    red_s = 0
    for idx, item in enumerate(items):
        while red_s + 1 < len(reds) and reds[red_s + 1].time <= item.time + 1:
            red_s += 1
        beat_ms = (reds[red_s].beat_length / rate) if reds else 0.0
        if item.kind == "slider":
            s_dur_ms = max(0.0, (item.end_time - item.time) / rate)
            if item.repeats == 1 and ((beat_ms > 0 and s_dur_ms <= 0.30 * beat_ms) or item.length <= 2.2 * size):
                kick_sliders += 1
            if idx + 1 < len(items) and beat_ms > 0:
                slider_transitions += 1
                end_gap = times[idx + 1] - (item.end_time / rate)
                if 0.05 * beat_ms <= end_gap <= 0.34 * beat_ms:
                    quarter_ends += 1
    bpms = [60000.0 / b for b in eff_beats if b > 0]
    jump_spacings, stream_spacings, quarter_bpms = [], [], []
    is_half: list[bool] = []
    alt_bpms, alt_spacings, alt_angles = [], [], []
    alt_sliders = 0
    for idx, (gap, sp, beat_ms) in enumerate(zip(gaps, spacing, eff_beats)):
        if beat_ms <= 0:
            is_half.append(False)
            continue
        if 0.36 * beat_ms < gap <= 1.10 * beat_ms:
            jump_spacings.append(sp)
            half = 0.38 * beat_ms <= gap <= 0.62 * beat_ms
            is_half.append(half)
            if half and gap > 1.0:
                alt_bpms.append(30000.0 / gap)
                alt_spacings.append(sp)
                if idx >= 1 and idx - 1 < len(angles):
                    alt_angles.append(angles[idx - 1])
                if items[idx].kind == "slider" or items[idx + 1].kind == "slider":
                    alt_sliders += 1
        else:
            is_half.append(False)
            if 0.12 * beat_ms <= gap <= 0.36 * beat_ms and gap > 1.0:
                stream_spacings.append(sp)
                quarter_bpms.append(15000.0 / gap)
    alt_pairs = sum(1 for a, b in zip(is_half, is_half[1:]) if a and b)
    alt_share = alt_pairs / max(1, len(is_half) - 1)
    alt_chains = _half_chains(is_half)
    alt_chain_p90 = _percentile([float(length) for length in alt_chains], 0.9)
    alt_long_share = sum(length for length in alt_chains if length >= 8) / max(1, len(items))
    true_streams = _stream_chains(circles, reds, rate)
    burst_share = sum(length for length in true_streams if length <= 8) / max(1, len(circles))
    long_stream_share = sum(length for length in true_streams if length >= 12) / max(1, len(circles))
    length = (seconds[-1] - seconds[0]) if len(seconds) > 1 else 0.0
    aim_load = [0.0] + [speed for speed in speeds]
    tap_load = [0.0] + [1000 / max(1.0, gap) for gap in gaps]
    rhythm = [abs(math.log(gaps[i] / gaps[i - 1])) for i in range(1, len(gaps)) if gaps[i] > 0 and gaps[i - 1] > 0]
    strain_stats = _strain(items, times, gaps, spacing, angles, size, rate)
    variety_stats = _variety(seconds, items, aim_load, tap_load, strain_stats["aim"], strain_stats["speed"])
    return {
        "version": FEATURE_VERSION,
        "mods": mods,
        "effective": {"cs": round(cs, 3), "ar": round(ar, 3), "od": round(od, 3), "radius": round(size, 3), "rate": rate},
        "objects": len(items),
        "length_seconds": round(length, 3),
        "interval_ms": _summary(gaps),
        "distance_px": _summary(distances),
        "spacing_radii": _summary(spacing),
        "angle_deg": _summary(angles),
        "speed_px_ms": _summary(speeds),
        "rhythm_change": _summary(rhythm),
        "snaps": snaps(beatmap),
        "streams": {"chains": len(chains), "objects": sum(chains), "share": sum(chains) / max(1, len(circles)), "lengths": bins},
        "reading": {"visible": _summary([float(v) for v in visible]), "preempt_ms": round(window_ms, 1),
                    "overlaps": overlaps, "true_overlaps": true_overlaps, "low_ar_density": round(low_ar_density, 4)},
        "sliders": {"share": len(sliders) / max(1, len(items)), "speed": _summary(slider_speed),
                    "repeats": sum(item.repeats - 1 for item in sliders),
                    "kick_share": round(kick_sliders / max(1, len(sliders)), 4),
                    "curvature_p90": round(_percentile(slider_curv, 0.9), 4),
                    "quarter_end_share": round(quarter_ends / max(1, slider_transitions), 4)},
        "strain": strain_stats,
        "patterns": {
            "bpm": round(median(bpms), 2) if bpms else 0.0,
            "quarter_bpm_p90": round(_percentile(quarter_bpms, 0.9), 2),
            "jump_spacing_p90": round(_percentile(jump_spacings, 0.9), 4),
            "stream_spacing_median": round(median(stream_spacings), 4) if stream_spacings else 0.0,
            "stream_spacing_p90": round(_percentile(stream_spacings, 0.9), 4),
            "alt_share": round(alt_share, 4),
            "burst_share": round(burst_share, 4),
            "long_stream_share": round(long_stream_share, 4),
            "alt_bpm_median": round(median(alt_bpms), 2) if alt_bpms else 0.0,
            "alt_bpm_p90": round(_percentile(alt_bpms, 0.9), 2),
            "alt_chain_p90": round(alt_chain_p90, 2),
            "alt_long_share": round(alt_long_share, 4),
            "alt_spacing_median": round(median(alt_spacings), 4) if alt_spacings else 0.0,
            "alt_angle_median": round(median(alt_angles), 4) if alt_angles else 0.0,
            "alt_slider_ratio": round(alt_sliders / max(1, len(alt_bpms)), 4),
        },
        "variety": variety_stats,
        "aim_windows": {f"{int(size_s)}s": windows(seconds, aim_load, length, size_s) for size_s in WINDOWS},
        "tap_windows": {f"{int(size_s)}s": windows(seconds, tap_load, length, size_s) for size_s in WINDOWS},
    }
