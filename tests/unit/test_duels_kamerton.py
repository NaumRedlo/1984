import pytest

from services.duels import kamerton
from services.duels.slot_model import PATHS

def _features(**values) -> dict:
    found: dict = {"objects": 1000}
    for path in PATHS:
        node = found
        *parents, leaf = path.split(".")
        for key in parents:
            node = node.setdefault(key, {})
        node[leaf] = values.get(path, 1.0)
    return found

class _Noise:

    def __init__(self, seed: int):
        self.state = seed

    def uniform(self, low: float, high: float) -> float:
        self.state = (self.state * 1103515245 + 12345) % 2 ** 31
        return low + (high - low) * self.state / 2 ** 31

def _map(kind: str, noise: _Noise) -> dict:
    jitter = lambda: noise.uniform(0.8, 1.2)
    if kind == "aim":
        return _features(**{"spacing_radii.p90": 6.0 * jitter(), "aim_windows.2s.p90": 5.0 * jitter(), "speed_px_ms.p90": 4.0 * jitter(),
                            "streams.share": 0.05 * jitter(), "effective.ar": 9.3, "effective.cs": 4.0})
    return _features(**{"streams.share": 0.7 * jitter(), "streams.lengths.16-31": 40.0 * jitter(), "streams.lengths.32-plus": 10.0 * jitter(),
                        "tap_windows.10s.p90": 9.0 * jitter(), "tap_windows.2s.p90": 9.0 * jitter(), "interval_ms.median": 0.5 * jitter(),
                        "spacing_radii.p90": 1.5 * jitter(), "spacing_radii.median": 0.5 * jitter(), "effective.ar": 9.3, "effective.cs": 4.0})

def _examples(count: int = 24, years=(2021, 2022, 2023)) -> list[kamerton.Example]:
    noise = _Noise(7)
    found = []
    for at in range(count):
        year = years[at % len(years)]
        slot, kind = [("NM1", "aim"), ("NM2", "stream"), ("DT1", "aim")][at % 3]
        plain = _map(kind, noise)
        found.append(kamerton.Example(plain, {"NFDT": plain, "NFHR": plain}, slot, 1000 + at, year))
    return found

def test_a_slot_is_a_mod_and_skills_and_a_second_slot_softens_the_target():
    assert kamerton.PARTS["HR1"] == ("HR", {"aim": 1.0}) and kamerton.PARTS["NM1"][1] == kamerton.PARTS["HR1"][1]
    assert kamerton.skill_target("HD3") == {"tech": 0.5, "alt": 0.5}
    target = kamerton.skill_target("NM1", "NM4")
    assert target == {"aim": pytest.approx(0.75), "tech": pytest.approx(0.25)}
    assert kamerton.skill_target("NM1", "HR1") == {"aim": pytest.approx(1.0)}, "the same skill in another mod is no conflict"
    assert set(kamerton.SIGNATURES) == set(kamerton.SKILLS) and all(path in PATHS for parts in kamerton.SIGNATURES.values() for path, _ in parts)

def test_the_two_layers_share_a_skill_across_mods_and_tell_aim_from_streams():
    examples = _examples()
    model = kamerton.SkillModModel.fit(examples, steps=150)
    noise = _Noise(11)
    aim, stream = _map("aim", noise), _map("stream", noise)
    aimed = model.scores(aim, {"NFDT": aim, "NFHR": aim}, 9.3, 5.2)
    streamed = model.scores(stream, {"NFDT": stream, "NFHR": stream}, 9.3, 5.2)
    assert max(aimed, key=aimed.get) in ("NM1", "DT1") and aimed["NM1"] + aimed["DT1"] > 0.5
    assert max(streamed, key=streamed.get) == "NM2"
    assert "HR2" not in aimed, "HR2 keeps its circle size rule"
    assert sum(aimed.values()) == pytest.approx(1.0)
    prediction = kamerton.decide(model, kamerton.Example(aim, {"NFDT": aim, "NFHR": aim}, "", 0, 0))
    assert prediction.slot in ("NM1", "DT1") and 0 <= prediction.margin <= prediction.probability <= 1

def test_signatures_are_measured_against_labels_and_both_models_are_compared_on_held_out_years():
    examples = _examples(30)
    truth = kamerton.signature_truth(examples)
    assert truth["aim"] > 0.9 and truth["stream"] > 0.9
    assert truth["precision"] is None, "a skill without labelled maps cannot be measured"
    found = kamerton.compare(examples, steps=60, report_to=lambda said: None)
    for scope in ("working", "catalogue"):
        assert set(found[scope]) == {"current", "skill_mod", "stacked"}
        assert {"macro_f1", "per_slot", "confident", "top2"} <= set(found[scope]["skill_mod"])
    assert found["working"]["skill_mod"]["count"] == len(examples)

def test_tied_scores_count_as_half_a_win():
    assert kamerton._auc([0.0, 0.0, 0.0, 0.0], [True, False, True, False]) == pytest.approx(0.5)
    assert kamerton._auc([0.0, 1.0, 2.0, 3.0], [False, False, True, True]) == pytest.approx(1.0)


def test_a_stacked_model_survives_saving_and_explains_with_its_skills():
    import json

    from services.duels.slot_model import SlotModel

    model = kamerton.StackedModel.fit(_examples(30), steps=60)
    body = json.loads(json.dumps(model.dump()))
    loaded = kamerton.load_model(body)
    assert isinstance(loaded, kamerton.StackedModel)
    sample = _examples(3)[0]
    before, after = kamerton.decide(model, sample), kamerton.decide(loaded, sample)
    assert before.probabilities == pytest.approx(after.probabilities) and before.slot == after.slot
    assert after.reasons and all(name in loaded.slots.paths for name, _ in after.reasons)
    assert set(kamerton.SKILL_PATHS) <= set(loaded.slots.paths) and "NFDT:skill.aim" in kamerton.SKILL_PATHS
    with pytest.raises(ValueError):
        kamerton.load_model({**body, "features": "features-v1"})
    plain = SlotModel.fit([[1.0, 2.0], [2.0, 1.0]], ["NM1", "NM2"], paths=("a", "b"))
    with pytest.raises((KeyError, TypeError, ValueError)):
        kamerton.load_model({**plain.dump(), "paths": ["a", "b"]})


def test_a_secondary_slot_is_a_second_right_answer_for_the_slot_layer_and_changes_the_fingerprint():
    from dataclasses import replace
    from services.duels.rules import SLOTS

    plain = _examples(30)
    both = [replace(example, secondary="NM4") if example.slot == "NM1" else example for example in plain]
    reserve = [
        kamerton.Example(_map("aim", _Noise(20 + i)), {"NFDT": _map("aim", _Noise(20 + i)), "NFHR": _map("aim", _Noise(20 + i))},
                         "HR1", 5000 + i, 2024)
        for i in range(6)
    ]
    alone = kamerton.StackedModel.fit(plain, steps=120)
    taught = kamerton.StackedModel.fit(both + reserve, steps=120)
    assert set(alone.slots.classes) == set(SLOTS)
    assert set(taught.slots.classes) == set(SLOTS), "reserve slots stay in SkillLayer and never crowd the 9 active duel slots"
    assert "HR1" not in taught.slots.classes
    aim = _map("aim", _Noise(5))
    base_nm4 = kamerton.decide(alone, kamerton.Example(aim, {"NFDT": aim, "NFHR": aim}, "", 0, 0)).probabilities["NM4"]
    odds = kamerton.decide(taught, kamerton.Example(aim, {"NFDT": aim, "NFHR": aim}, "", 0, 0)).probabilities
    assert odds["NM4"] > base_nm4, "secondary active slot softens the slot-layer target towards NM4"
    assert kamerton.fingerprint(plain) != kamerton.fingerprint(both), "a new secondary slot is new data to learn from"


def test_reasons_teach_the_skill_layer_and_a_borderline_map_leans_towards_its_second_slot():
    from dataclasses import replace

    from services.duels import catalog

    assert set(kamerton.REASON_SKILLS) == set(catalog.REASONS)
    assert set(skill for parts in kamerton.REASON_SKILLS.values() for skill in parts) <= set(kamerton.SKILLS)
    jumps = kamerton.skill_target("NM1", reasons=("jumps",))
    assert jumps == {"aim": pytest.approx(1.0)}, "a reason that agrees with the slot changes nothing"
    small = kamerton.skill_target("NM1", reasons=("jumps", "small_circles"))
    assert small == {"aim": pytest.approx(0.75), "precision": pytest.approx(0.25)}
    assert sum(kamerton.skill_target("HD3", "NM1", ("low_ar",)).values()) == pytest.approx(1.0)
    example = kamerton.Example({}, {}, "NM1", 1, 2024, secondary="NM4")
    assert example.skills()["tech"] == pytest.approx(kamerton.SECONDARY_SHARE)
    assert replace(example, tier="borderline").skills()["tech"] == pytest.approx(kamerton.BORDERLINE_SHARE)
    plain = _examples(12)
    graded = [replace(one, tier="exemplary") if at == 0 else one for at, one in enumerate(plain)]
    reasoned = [replace(one, reasons=("jumps",)) if at == 0 else one for at, one in enumerate(plain)]
    assert len({kamerton.fingerprint(plain), kamerton.fingerprint(graded), kamerton.fingerprint(reasoned)}) == 3


def test_a_refused_map_is_not_counted_as_admitted_and_reserved_classes_are_scored():
    from services.duels.slot_model import Prediction

    class Fixed:
        def __init__(self, *answers):
            self.answers = list(answers)

        def predict(self, features, base_ar, hr_cs, views=None):
            return self.answers.pop(0)

    held = [kamerton.Example({}, {}, slot, at, 2024, secondary="HR1" if slot == "NM1" else None) for at, slot in enumerate(("NM1", "NM1", "NM2", "FM3"))]
    model = Fixed(Prediction(None, 0.95, 0.9, {"NM1": 0.95, "NM2": 0.05}, True),
                  Prediction("NM1", 0.9, 0.8, {"NM1": 0.9, "NM2": 0.1}, False),
                  Prediction("NM2", 0.55, 0.1, {"NM2": 0.55, "NM1": 0.45}, False),
                  Prediction(None, 0.7, 0.4, {"FM3": 0.7, "NM2": 0.3}, False))
    judged = kamerton.judged_on(model, held)
    assert [one.refusal for one in judged] == ["outside", None, "below_threshold", "not_working"]
    found = kamerton.summary(judged)
    assert found["confident"] == {"count": 1, "precision": 1.0, "share": 0.25, "slots": {"NM1": {"count": 1, "right": 1}}}, \
        "the map outside the trained range is not a confident answer"
    assert found["admitted"]["checked"] == 4 and found["admitted"]["count"] == 1 and found["admitted"]["refused"] == {
        "count": 3, "share": 0.75, "outside": 1, "not_working": 1, "below_threshold": 1}
    assert found["per_slot"]["NM1"]["recall"] == 1.0, "the catalogue figures still see what the model thought"
    assert found["per_slot"]["FM3"]["f1"] == 1.0 and found["macro_f1_all"] > found["macro_f1"] - 1e-9


def test_reasons_carry_the_level_of_the_very_row_the_prediction_used():
    from services.duels import desk

    model = kamerton.StackedModel.fit(_examples(30), steps=60)
    aim = _map("aim", _Noise(3))
    prediction = kamerton.decide(model, kamerton.Example(aim, {"NFDT": aim, "NFHR": aim}, "", 0, 0))
    assert set(prediction.levels) == {name for name, _ in prediction.reasons}
    weights = model.slots.weights[model.slots.classes.index(max(prediction.probabilities, key=prediction.probabilities.get))]
    assert all(weight == pytest.approx(weights[model.slots.paths.index(name)] * prediction.levels[name]) for name, weight in prediction.reasons)
    stream = _map("stream", _Noise(3))
    explained = desk._explain(model, stream, 9.3, 5.2, {"NFDT": stream, "NFHR": stream})
    assert any(abs(reason["level"]) > 0.5 for reason in explained["reasons"]), "a stream map stands out, and the desk is told so"


def test_a_model_that_cannot_answer_is_refused_before_it_is_used():
    import json
    import math

    body = json.loads(json.dumps(kamerton.StackedModel.fit(_examples(24), steps=30).dump()))
    assert isinstance(kamerton.checked(body), kamerton.StackedModel)
    broken = [
        {**body, "skills": {**body["skills"], "weights": []}},
        {**body, "skills": {**body["skills"], "weights": [row[:-1] for row in body["skills"]["weights"]]}},
        {**body, "slots": {**body["slots"], "weights": [row[:3] for row in body["slots"]["weights"]]}},
        {**body, "slots": {**body["slots"], "bias": [math.nan] * len(body["slots"]["bias"])}},
        {**body, "slots": {**body["slots"], "spread": [0.0] * len(body["slots"]["spread"])}},
        {**body, "skills": {**body["skills"], "centre": body["skills"]["centre"][:-1]}},
    ]
    for wrong in broken:
        with pytest.raises(kamerton.BROKEN):
            kamerton.checked(wrong)


def test_kamerton_is_trusted_only_in_slots_with_enough_right_confident_answers():
    report = {"test": {"confident": {"slots": {"NM1": {"count": 10, "right": 9}, "NM2": {"count": 9, "right": 9},
                                               "NM3": {"count": 20, "right": 17}, "FM1": {"count": 40, "right": 40}}}}}
    assert kamerton.trusted(report) == frozenset({"NM1"})
    assert kamerton.trusted(None) == frozenset() and kamerton.trusted({"test": {}}) == frozenset()


def test_stacked_model_uses_quality_gate_gbdt_ensemble_and_calibrated_temperature():
    import json
    from dataclasses import replace

    from services.duels.slot_model import OTHER

    base = _examples(36)
    rejected = [
        kamerton.Example(_features(**{"effective.ar": 6.0, "effective.cs": 2.0, "length_seconds": 30.0}),
                         {"NFDT": _features(), "NFHR": _features()}, OTHER, 9000 + i, 0, decided=True, verified=True)
        for i in range(6)
    ]
    exemplary = replace(base[0], decided=True, verified=True, tier="exemplary")
    borderline = replace(base[1], decided=True, verified=True, tier="borderline")
    fb_ok = replace(base[2], feedback_verified=True)
    assert exemplary.weight() > borderline.weight() > fb_ok.weight()

    model = kamerton.StackedModel.fit(base + rejected, steps=60)
    # REJECTED maps train the separate QualityGate instead of stealing probability mass inside slot softmax.
    assert OTHER not in model.slots.classes
    assert not {"FM4", "HD4", "HR4", "DT4"} & set(model.slots.classes)
    assert model.quality is not None
    assert 0.0 <= model.gbdt_weight <= 0.70
    assert 0.70 <= model.slots.temperature <= 1.06
    assert model.quality.accepts(base[0].plain, base[0].views)
    assert not model.quality.accepts(rejected[0].plain, rejected[0].views)
    assert kamerton.decide(model, rejected[0]).slot is None

    body = json.loads(json.dumps(model.dump()))
    assert body["slots"]["temperature"] == pytest.approx(model.slots.temperature)
    assert "quality" in body
    loaded = kamerton.load_model(body)
    assert loaded.slots.temperature == pytest.approx(model.slots.temperature)
    assert loaded.quality is not None and loaded.gbdt_weight == pytest.approx(model.gbdt_weight)
    assert loaded.quality.probability(base[0].plain, base[0].views) == pytest.approx(
        model.quality.probability(base[0].plain, base[0].views)
    )
    sample = base[0]
    assert kamerton.decide(loaded, sample).probabilities == pytest.approx(kamerton.decide(model, sample).probabilities)

    # Corrupt GBDT or slot_temperatures payloads are rejected on load.
    with pytest.raises(kamerton.BROKEN):
        kamerton.checked({**body, "gbdt": {"width": 1, "classes": [], "base": [], "learning_rate": 0.1, "trees": []}})
    with pytest.raises(kamerton.BROKEN):
        kamerton.checked({**body, "slot_temperatures": {"NOT_A_SLOT": 0.9}})

    # Models without optional gbdt, slot_temperatures, temperature, or quality fields still load cleanly.
    stripped = {
        **{k: v for k, v in body.items() if k not in ("quality", "gbdt", "gbdt_weight", "slot_temperatures")},
        "slots": {k: v for k, v in body["slots"].items() if k != "temperature"},
    }
    stripped_loaded = kamerton.load_model(stripped)
    assert stripped_loaded.slots.temperature == pytest.approx(1.0)
    assert stripped_loaded.quality is None and stripped_loaded.gbdt is None and stripped_loaded.slot_temperatures is None
    # Saved models containing retired slots in classes still load cleanly.
    with_retired = {
        **stripped,
        "slots": {
            **stripped["slots"],
            "classes": list(stripped["slots"]["classes"]) + ["DT4"],
            "weights": list(stripped["slots"]["weights"]) + [[0.0] * len(stripped["slots"]["paths"])],
            "bias": list(stripped["slots"]["bias"]) + [0.0],
        },
    }
    assert "DT4" in kamerton.load_model(with_retired).slots.classes


def test_summary_tracks_confident_auto_admit_metrics_for_reserve_slots():
    from services.duels.kamerton import Judgement, summary, trusted

    judgements = [
        Judgement("DT3", None, "DT3", None, None, "not_working", ("DT3", "DT2"), reserve_sure="DT3"),
        Judgement("DT3", None, "DT3", None, None, "not_working", ("DT3", "DT2"), reserve_sure="DT3"),
        Judgement("NM2", None, "DT3", None, None, "not_working", ("DT3", "NM2"), reserve_sure="DT3"),
        Judgement("NM1", None, "NM1", "NM1", "confident", None, ("NM1", "NM3"), reserve_sure=None),
    ]
    report = summary(judgements)
    assert report["confident"]["slots"] == {"NM1": {"count": 1, "right": 1}}
    assert report["confident"]["reserve_slots"] == {"DT3": {"count": 3, "right": 2}}
    # trusted() still admits only active duel SLOTS
    assert "DT3" not in trusted({"test": report})


def test_nm3_correction_only_removes_weak_predictions_with_validation_support():
    classes = ("NM3", "NM4", "NM2")
    truths = ["NM3"] * 20 + ["NM4"] * 14
    logits = [[1.5, 0, 0]] * 20 + [[0.08, 0, -1]] * 14
    ids = list(range(len(truths)))
    assert kamerton.nm3_penalty(logits, truths, classes, ids) == 0.1
    assert kamerton.nm3_penalty(logits, truths, classes, [1] * len(ids)) == 0
    assert kamerton.nm3_penalty(logits, truths, classes, ids[:20] + [21] * 14) == 0
    # Reducing recall by ten points is too costly, even with many false positives.
    logits[:2] = [[0.07, 0, -1]] * 2
    assert kamerton.nm3_penalty(logits, truths, classes, ids) == 0


def test_nm3_offset_changes_order_after_reload_and_defaults_to_zero():
    examples = _examples()
    model = kamerton.StackedModel.fit(examples, steps=20)
    model.gbdt = None
    model.slots.weights = [[0.0] * len(row) for row in model.slots.weights]
    model.slots.bias = [0.08 if slot == "NM3" else 0.0 if slot == "NM4" else -2.0 for slot in model.slots.classes]
    body = model.dump()
    assert "nm3_offset" not in body
    assert kamerton.judge(kamerton.checked(body), examples[0]).best == "NM3"
    corrected = kamerton.checked({**body, "nm3_offset": 0.1})
    assert kamerton.judge(kamerton.checked(corrected.dump()), examples[0]).best == "NM4"
    for bad in (True, -0.5, 2.0, float("nan")):
        with pytest.raises(ValueError):
            kamerton.checked({**body, "nm3_offset": bad})


def test_gbdt_learns_splits_on_rare_classes_and_reports_feature_contributions():
    from services.duels.gbdt import MulticlassGBDT

    classes = ("NM1", "NM2", "HD2")
    rows, targets = [], []
    for i in range(30):
        rows.append([float(i % 5), 0.0, 0.0, 9.2])
        targets.append([1.0, 0.0, 0.0])
    for i in range(30):
        rows.append([0.0, float(i % 5), 0.0, 9.2])
        targets.append([0.0, 1.0, 0.0])
    for i in range(12):
        rows.append([0.0, 0.0, 5.0 + float(i % 3), 7.5])
        targets.append([0.0, 0.0, 1.0])
    gbdt = MulticlassGBDT.fit(rows, targets, classes, rounds=8)
    assert gbdt is not None
    hd2_trees = [round_trees[2] for round_trees in gbdt.trees]
    assert any(isinstance(tree, list) for tree in hd2_trees), "rare class HD2 must grow splits instead of only constant leaves"
    contrib = gbdt.contributions([0.0, 0.0, 6.0, 7.5], 2)
    assert contrib and all(isinstance(k, int) and isinstance(v, float) for k, v in contrib.items())


def test_vectorized_gbdt_handles_constant_columns_nonlinear_xor_and_roundtrip():
    from services.duels.gbdt import MulticlassGBDT

    classes = ("NM1", "NM3", "NM4")
    rows, targets = [], []
    # Nonlinear XOR-like separation on features 1 and 2, plus a constant dead column (0).
    for i in range(60):
        a = 1.0 if (i % 4 in (0, 1)) else -1.0
        b = 1.0 if (i % 2 == 0) else -1.0
        jitter = 0.05 * (i % 5)
        if a * b > 0:
            rows.append([7.0, a + jitter, b - jitter, 0.0, 0.5])
            targets.append([1.0, 0.0, 0.0])
        elif i % 3 == 0:
            rows.append([7.0, a + jitter, b + jitter, 2.0, 1.5])
            targets.append([0.0, 0.0, 1.0])
        else:
            rows.append([7.0, a - jitter, b + jitter, -2.0, -1.5])
            targets.append([0.0, 1.0, 0.0])

    gbdt = MulticlassGBDT.fit(rows, targets, classes, rounds=18)
    assert gbdt is not None
    loaded = MulticlassGBDT.load(gbdt.dump(), 5, classes)
    for r, tgt in zip(rows, targets):
        s1 = gbdt.raw_scores(r)
        s2 = loaded.raw_scores(r)
        assert s1 == pytest.approx(s2)
        assert max(range(3), key=s1.__getitem__) == tgt.index(1.0)


def test_normaliser_keeps_cs_tail_distinguishable_on_peaked_columns():
    from services.duels.slot_model import Normaliser, Z_LIMIT

    rows = [[4.0] for _ in range(70)] + [[4.2] for _ in range(15)] + [[5.0] for _ in range(8)] + [[6.0] for _ in range(7)]
    norm = Normaliser.fit(rows)
    z5 = norm.apply([5.0])[0]
    z6 = norm.apply([6.0])[0]
    assert z5 < Z_LIMIT and z5 < z6, "peaked IQR must not clip CS 5.0 and CS 6.0 to identical Z_LIMIT"


def test_gate_valid_and_hr2_upper_cs_ceiling():
    plain_ok = _features(**{"effective.ar": 8.2, "effective.cs": 6.2})
    hr_ok = _features(**{"effective.ar": 10.0, "effective.cs": 8.06})
    hr_extreme = _features(**{"effective.ar": 10.0, "effective.cs": 8.84})
    hr_low = _features(**{"effective.ar": 10.0, "effective.cs": 5.46})
    high_ar = _features(**{"effective.ar": 9.6, "effective.cs": 4.2})

    assert kamerton.Example(plain_ok, {"NFHR": hr_ok}, "HR2", 1, 2024, stars=6.0).gate_valid()
    assert not kamerton.Example(plain_ok, {"NFHR": hr_extreme}, "HR2", 2, 2024, stars=6.0).gate_valid()
    assert not kamerton.Example(plain_ok, {"NFHR": hr_low}, "HR2", 3, 2024, stars=6.0).gate_valid()
    assert not kamerton.Example(high_ar, {"NFHR": hr_low}, "HD2", 4, 2024, stars=6.0).gate_valid()

    model = kamerton.StackedModel.fit(_examples(30), steps=60)
    extreme = kamerton.Example(_map("aim", _Noise(9)), {"NFDT": _map("aim", _Noise(9)), "NFHR": hr_extreme}, "", 0, 0)
    pred = kamerton.decide(model, extreme)
    assert pred.probabilities.get("HR2", 0.0) == 0.0


def test_per_slot_temperature_never_sharpens_below_base_temp():
    from services.duels.slot_model import calibrate_slot_temperatures

    classes = ("NM1", "HD2", "NM2")
    logits, truths = [], []
    # Clean maps with moderate margin (gap ~2.2) pass at temp=0.88 but also easily pass at base_temp=1.0;
    # the calibrator must not artificially lower temperature below base_temp=1.0.
    for _ in range(18):
        logits.append([0.0, 2.5, 0.0])
        truths.append("HD2")
    for _ in range(12):
        logits.append([2.5, 0.0, 0.0])
        truths.append("NM1")

    temps = calibrate_slot_temperatures(logits, truths, classes, base_temp=1.0)
    assert all(t >= 1.0 for t in temps.values())

    temps_low_base = calibrate_slot_temperatures(logits, truths, classes, base_temp=0.78)
    assert all(t >= 1.0 for t in temps_low_base.values())
