import math
from dataclasses import dataclass
from typing import Any, Optional, Union

try:
    import numpy as np
except ImportError:
    np = None

TreeNode = Union[float, list[Any]]

NUM_BINS = 24
MAX_DEPTH = 4
L2_REG = 3.0
MIN_CHILD_WEIGHT = 4.0
MIN_GAIN = 0.03
LEARNING_RATE = 0.08
SUBSAMPLE = 0.80
COLSAMPLE = 0.55
MIN_ROWS = 24


def _eval_tree(node: TreeNode, row: list[float]) -> float:
    while isinstance(node, list):
        feat, thresh, left, right = node
        node = left if row[feat] <= thresh else right
    return float(node)


def _check_tree(node: Any, width: int, depth: int = 0) -> TreeNode:
    if depth > 8:
        raise ValueError("gbdt tree is too deep")
    if isinstance(node, (int, float)) and not isinstance(node, bool) and math.isfinite(node):
        return float(node)
    if isinstance(node, list) and len(node) == 4:
        feat, thresh, left, right = node
        if isinstance(feat, bool) or not isinstance(feat, int) or not 0 <= feat < width:
            raise ValueError("gbdt feature index out of range")
        if isinstance(thresh, bool) or not isinstance(thresh, (int, float)) or not math.isfinite(thresh):
            raise ValueError("gbdt threshold is not finite")
        return [feat, float(thresh), _check_tree(left, width, depth + 1), _check_tree(right, width, depth + 1)]
    raise ValueError("gbdt tree node does not fit the model")


def _build_bins(X: "np.ndarray") -> tuple["np.ndarray", list["np.ndarray"], "np.ndarray"]:
    n_samples, n_features = X.shape
    binned = np.zeros((n_samples, n_features), dtype=np.int32)
    thresholds: list["np.ndarray"] = []
    n_cuts = np.zeros(n_features, dtype=np.int32)
    quantiles = np.linspace(1.0 / (NUM_BINS + 1), NUM_BINS / (NUM_BINS + 1), NUM_BINS)
    for j in range(n_features):
        col = X[:, j]
        uniq = np.unique(col)
        if len(uniq) <= 1:
            thresholds.append(np.empty(0, dtype=np.float64))
            continue
        if len(uniq) <= NUM_BINS + 1:
            cuts = 0.5 * (uniq[:-1] + uniq[1:])
        else:
            cuts = np.unique(np.quantile(col, quantiles))
        thresholds.append(cuts.astype(np.float64))
        n_cuts[j] = len(cuts)
        binned[:, j] = np.searchsorted(cuts, col, side="right").astype(np.int32)
    return binned, thresholds, n_cuts


def _fit_tree(binned: "np.ndarray", thresholds: list["np.ndarray"], n_cuts: "np.ndarray",
              bin_grid: "np.ndarray", max_bins: int,
              g: "np.ndarray", h: "np.ndarray", indices: "np.ndarray",
              feat_subset: "np.ndarray", depth: int,
              max_depth: int, l2: float, min_child: float, min_gain: float) -> TreeNode:
    g_sub = g[indices]
    h_sub = h[indices]
    G = float(np.sum(g_sub))
    H = float(np.sum(h_sub))
    leaf_val = max(-2.5, min(2.5, -G / (H + l2)))
    if depth >= max_depth or len(indices) < 6 or H < 2.0 * min_child:
        return round(leaf_val, 5)

    active_feats = feat_subset[n_cuts[feat_subset] > 0]
    k_feats = len(active_feats)
    if k_feats == 0:
        return round(leaf_val, 5)

    parent_score = (G * G) / (H + l2)
    sub_bins = binned[indices][:, active_feats]
    offsets = (np.arange(k_feats, dtype=np.int32) * max_bins)[None, :]
    flat = (sub_bins + offsets).ravel()
    total_slots = k_feats * max_bins
    g_rep = np.repeat(g_sub, k_feats)
    h_rep = np.repeat(h_sub, k_feats)
    g_hist = np.bincount(flat, weights=g_rep, minlength=total_slots).reshape(k_feats, max_bins)
    h_hist = np.bincount(flat, weights=h_rep, minlength=total_slots).reshape(k_feats, max_bins)
    g_left = np.cumsum(g_hist[:, :-1], axis=1)
    h_left = np.cumsum(h_hist[:, :-1], axis=1)
    g_right = G - g_left
    h_right = H - h_left
    valid = (bin_grid < n_cuts[active_feats][:, None]) & (h_left >= min_child) & (h_right >= min_child)
    if not np.any(valid):
        return round(leaf_val, 5)

    gains = (g_left * g_left) / (h_left + l2) + (g_right * g_right) / (h_right + l2) - parent_score
    gains = np.where(valid, gains, -1.0)
    best_flat = int(np.argmax(gains))
    best_f_pos, best_bin = divmod(best_flat, max_bins - 1)
    if float(gains[best_f_pos, best_bin]) <= min_gain:
        return round(leaf_val, 5)

    best_feat = int(active_feats[best_f_pos])
    mask = sub_bins[:, best_f_pos] <= best_bin
    left_idx = indices[mask]
    right_idx = indices[~mask]
    if len(left_idx) == 0 or len(right_idx) == 0:
        return round(leaf_val, 5)

    left_node = _fit_tree(binned, thresholds, n_cuts, bin_grid, max_bins, g, h, left_idx, feat_subset, depth + 1, max_depth, l2, min_child, min_gain)
    right_node = _fit_tree(binned, thresholds, n_cuts, bin_grid, max_bins, g, h, right_idx, feat_subset, depth + 1, max_depth, l2, min_child, min_gain)
    thresh = round(float(thresholds[best_feat][best_bin]), 5)
    return [best_feat, thresh, left_node, right_node]


def _eval_tree_batch(node: TreeNode, X: "np.ndarray") -> "np.ndarray":
    if not isinstance(node, list):
        return np.full(X.shape[0], float(node), dtype=np.float64)
    feat, thresh, left, right = node
    mask = X[:, feat] <= thresh
    out = np.empty(X.shape[0], dtype=np.float64)
    if np.any(mask):
        out[mask] = _eval_tree_batch(left, X[mask])
    if np.any(~mask):
        out[~mask] = _eval_tree_batch(right, X[~mask])
    return out


@dataclass
class MulticlassGBDT:
    width: int
    classes: tuple[str, ...]
    base: list[float]
    learning_rate: float
    trees: list[list[TreeNode]]  # [round][class]

    @classmethod
    def fit(cls, rows: list[list[float]], targets: list[list[float]], classes: tuple[str, ...],
            sample_weights: Optional[list[float]] = None, rounds: int = 40,
            learning_rate: float = LEARNING_RATE, max_depth: int = MAX_DEPTH,
            l2: float = L2_REG, min_child: float = MIN_CHILD_WEIGHT,
            min_gain: float = MIN_GAIN, seed: int = 1984) -> Optional["MulticlassGBDT"]:
        if np is None or len(rows) < MIN_ROWS or len(classes) < 2 or rounds < 1:
            return None
        X = np.asarray(rows, dtype=np.float64)
        Y = np.asarray(targets, dtype=np.float64)
        n_samples, width = X.shape
        n_classes = len(classes)
        sw = np.asarray(sample_weights if sample_weights is not None else [1.0] * n_samples, dtype=np.float64)
        sw_sum = float(np.sum(sw)) or 1.0
        priors = np.sum(Y * sw[:, None], axis=0) / sw_sum
        priors = np.clip(priors, 1e-4, 1.0)
        base = np.log(priors)
        base = base - float(np.mean(base))

        binned, thresholds, n_cuts = _build_bins(X)
        max_bins = NUM_BINS + 1
        bin_grid = np.arange(NUM_BINS, dtype=np.int32)[None, :]
        scores = np.tile(base, (n_samples, 1))
        rng = np.random.default_rng(seed + width * 17 + n_classes * 7)
        all_idx = np.arange(n_samples, dtype=np.int32)
        n_sub = max(12, int(round(n_samples * SUBSAMPLE)))
        n_col = max(4, int(round(width * COLSAMPLE)))
        eff_min_child = min(min_child, max(1.5, n_sub * 0.012))

        rounds_out: list[list[TreeNode]] = []
        for _ in range(rounds):
            shifted = scores - np.max(scores, axis=1, keepdims=True)
            exp = np.exp(shifted)
            probs = exp / np.sum(exp, axis=1, keepdims=True)
            sub_idx = rng.choice(all_idx, size=n_sub, replace=False) if n_sub < n_samples else all_idx
            round_trees: list[TreeNode] = []
            for k in range(n_classes):
                p_k = probs[:, k]
                g_k = (p_k - Y[:, k]) * sw
                h_k = np.maximum(1e-4, 2.0 * p_k * (1.0 - p_k) * sw)
                class_min_child = min(eff_min_child, max(0.5, 0.12 * float(np.sum(h_k[sub_idx]))))
                feat_sub = rng.choice(width, size=n_col, replace=False) if n_col < width else np.arange(width)
                tree = _fit_tree(binned, thresholds, n_cuts, bin_grid, max_bins, g_k, h_k, sub_idx, feat_sub, 0,
                                 max_depth, l2, class_min_child, min_gain)
                round_trees.append(tree)
                scores[:, k] += learning_rate * _eval_tree_batch(tree, X)
            rounds_out.append(round_trees)

        return cls(width, classes, [round(float(v), 5) for v in base], float(learning_rate), rounds_out)

    def raw_scores(self, row: list[float]) -> list[float]:
        out = list(self.base)
        lr = self.learning_rate
        for round_trees in self.trees:
            for k, tree in enumerate(round_trees):
                out[k] += lr * _eval_tree(tree, row)
        return out

    def contributions(self, row: list[float], class_idx: int) -> dict[int, float]:
        found: dict[int, float] = {}
        if not 0 <= class_idx < len(self.classes):
            return found
        lr = self.learning_rate
        for round_trees in self.trees:
            node = round_trees[class_idx]
            path: list[int] = []
            while isinstance(node, list):
                feat, thresh, left, right = node
                path.append(feat)
                node = left if row[feat] <= thresh else right
            if path:
                share = (lr * float(node)) / len(path)
                for feat in path:
                    found[feat] = found.get(feat, 0.0) + share
        return found

    def dump(self) -> dict[str, Any]:
        return {
            "width": self.width,
            "classes": list(self.classes),
            "base": self.base,
            "learning_rate": self.learning_rate,
            "trees": self.trees,
        }

    @classmethod
    def load(cls, body: dict[str, Any], expected_width: int, expected_classes: tuple[str, ...]) -> "MulticlassGBDT":
        width = body.get("width")
        classes = tuple(body.get("classes") or ())
        if isinstance(width, bool) or width != expected_width or classes != expected_classes:
            raise ValueError("gbdt dimensions do not fit the model")
        lr = body.get("learning_rate")
        if isinstance(lr, bool) or not isinstance(lr, (int, float)) or not 0.0 < float(lr) <= 2.0:
            raise ValueError("gbdt learning rate does not fit the model")
        base_raw = body.get("base")
        if not isinstance(base_raw, list) or len(base_raw) != len(classes) \
                or not all(isinstance(v, (int, float)) and not isinstance(v, bool) and math.isfinite(v) for v in base_raw):
            raise ValueError("gbdt base scores do not fit the model")
        trees_raw = body.get("trees")
        if not isinstance(trees_raw, list) or not trees_raw:
            raise ValueError("gbdt trees do not fit the model")
        trees: list[list[TreeNode]] = []
        for round_raw in trees_raw:
            if not isinstance(round_raw, list) or len(round_raw) != len(classes):
                raise ValueError("gbdt round does not fit the model")
            trees.append([_check_tree(node, width) for node in round_raw])
        return cls(width, classes, [float(v) for v in base_raw], float(lr), trees)
