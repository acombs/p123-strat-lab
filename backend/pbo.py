"""Probability of Backtest Overfitting via Combinatorially Symmetric Cross-Validation.

Bailey, Borwein, Lopez de Prado & Zhu (2014). Vectorized batched implementation:
  - Uses BLAS matmul on per-block sufficient statistics (50–150× faster than per-combo loops).
  - Handles zero-variance blocks cleanly with finite Sharpe 0.0 (never emits -inf).
  - Uses unbiased midrank tie-breaking (averages over tied IS winners and OOS ties),
    preventing artificial PBO = 1.0 when perturbation variants produce identical returns.
"""

from __future__ import annotations

import itertools
import math

import numpy as np


def _iter_sampled_combos(splits: int, half: int, max_combos: int):
    """Yield up to `max_combos` evenly strided combinations without materializing
    the full combinatoric list in memory.
    """
    total = math.comb(splits, half)
    gen = itertools.combinations(range(splits), half)
    if total <= max_combos:
        yield from gen
        return

    step = total / max_combos
    next_k = 0
    target = 0
    for idx, combo in enumerate(gen):
        if idx == target:
            yield combo
            next_k += 1
            if next_k >= max_combos:
                break
            target = int(next_k * step)


def _compute_sharpe_batch(s: np.ndarray, ss: np.ndarray, n: np.ndarray) -> np.ndarray:
    """Compute finite per-period Sharpe for batch (B, N) from sums, sq-sums, and counts (B, 1)."""
    mean = s / n
    denom = np.maximum(n - 1.0, 1.0)
    var = np.maximum((ss - (s * s) / n) / denom, 0.0)
    sd = np.sqrt(var)
    # Finite 0.0 when variance is zero (constant returns) — never -np.inf.
    return np.where(sd > 1e-12, mean / np.where(sd > 1e-12, sd, 1.0), 0.0)


def cscv(matrix: np.ndarray, splits: int = 16, max_combos: int = 20_000) -> dict:
    m = np.asarray(matrix, dtype=np.float64)
    if m.ndim != 2:
        raise ValueError("matrix must be 2D")
    T, N = m.shape
    if N < 2:
        raise ValueError("need at least 2 configurations")
    if splits < 4 or splits % 2:
        raise ValueError("splits must be an even integer >= 4")
    if T < splits * 2:
        raise ValueError(f"need at least {splits * 2} periods for {splits} splits, got {T}")
    if not np.all(np.isfinite(m)):
        m = np.nan_to_num(m, nan=0.0, posinf=0.0, neginf=0.0)

    blocks = np.array_split(np.arange(T), splits)
    bs = np.array([m[b].sum(axis=0) for b in blocks], dtype=np.float64)           # (S, N)
    bss = np.array([(m[b] ** 2).sum(axis=0) for b in blocks], dtype=np.float64)   # (S, N)
    bn = np.array([len(b) for b in blocks], dtype=np.float64)                      # (S,)

    total_n = float(bn.sum())
    total_s = bs.sum(axis=0, keepdims=True)     # (1, N)
    total_ss = bss.sum(axis=0, keepdims=True)   # (1, N)

    half = splits // 2
    n_combos = min(math.comb(splits, half), max_combos)
    omegas = np.empty(n_combos, dtype=np.float64)
    oos_win = np.empty(n_combos, dtype=np.float64)

    batch_size = 512
    combo_iter = _iter_sampled_combos(splits, half, max_combos)
    offset = 0
    eps_tie = 1e-12

    while offset < n_combos:
        batch_combos = list(itertools.islice(combo_iter, batch_size))
        if not batch_combos:
            break
        b_len = len(batch_combos)
        M = np.zeros((b_len, splits), dtype=np.float64)
        rows_idx = np.arange(b_len)[:, None]
        M[rows_idx, np.asarray(batch_combos, dtype=np.intp)] = 1.0

        n_is = (M @ bn)[:, None]         # (B, 1)
        s_is = M @ bs                    # (B, N)
        ss_is = M @ bss                  # (B, N)
        n_oos = total_n - n_is
        s_oos = total_s - s_is
        ss_oos = total_ss - ss_is

        is_perf = _compute_sharpe_batch(s_is, ss_is, n_is)      # (B, N)
        oos_perf = _compute_sharpe_batch(s_oos, ss_oos, n_oos)  # (B, N)

        is_max = is_perf.max(axis=1, keepdims=True)
        tied_mask = (is_max - is_perf) <= eps_tie               # (B, N)
        tie_counts = tied_mask.sum(axis=1)

        # Fast vectorized path when IS winner is unique (most rows)
        best_idx = np.argmax(is_perf, axis=1)
        win_oos = oos_perf[np.arange(b_len), best_idx]          # (B,)
        win_oos_col = win_oos[:, None]
        lt = (oos_perf < (win_oos_col - eps_tie)).sum(axis=1)
        eq = (np.abs(oos_perf - win_oos_col) <= eps_tie).sum(axis=1)
        midrank = lt + 0.5 * (eq + 1.0)                         # 1-based midrank in [1, N]
        batch_omega = midrank / (N + 1.0)

        # Unbiased averaging whenever multiple variants tie for the IS maximum
        tied_rows = np.flatnonzero(tie_counts > 1)
        for r in tied_rows:
            winners = np.flatnonzero(tied_mask[r])
            row_oos = oos_perf[r]
            w_vals = row_oos[winners]
            w_lt = (row_oos[None, :] < (w_vals[:, None] - eps_tie)).sum(axis=1)
            w_eq = (np.abs(row_oos[None, :] - w_vals[:, None]) <= eps_tie).sum(axis=1)
            w_mid = w_lt + 0.5 * (w_eq + 1.0)
            batch_omega[r] = float(np.mean(w_mid / (N + 1.0)))
            win_oos[r] = float(np.mean(w_vals))

        omegas[offset: offset + b_len] = batch_omega
        oos_win[offset: offset + b_len] = win_oos
        offset += b_len

    omegas = np.clip(omegas[:offset], 1e-6, 1.0 - 1e-6)
    oos_win = oos_win[:offset]
    logits_a = np.log(omegas / (1.0 - omegas))

    hist, edges = np.histogram(logits_a, bins=15)
    mean_oos_ann = float(np.mean(oos_win)) * math.sqrt(252.0)
    return {
        "pbo": round(float((logits_a <= 0.0).mean()), 3),
        "nCombos": int(offset),
        "nConfigs": int(N),
        "nPeriods": int(T),
        "splits": int(splits),
        "medianRank": round(float(np.median(omegas)), 3),
        "medianLogit": round(float(np.median(logits_a)), 3),
        "meanOosSharpeOfWinnerAnn": round(mean_oos_ann, 3) if math.isfinite(mean_oos_ann) else 0.0,
        "logitHistogram": [
            {"lo": round(float(edges[i]), 2), "hi": round(float(edges[i + 1]), 2), "count": int(hist[i])}
            for i in range(len(hist))
        ],
    }
