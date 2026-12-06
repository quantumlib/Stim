# Copyright 2026 Google LLC
"""Reproducible P1-P3, early-stop, target, and batch-sweep harness for Magicside (branches vs terms).

All external W2m circuits stay outside the repository and are passed via CLI flags
(--w2m-p1e3, --w2m-loss1e3) or environment variables (STIMSIDE_W2M_P1E3, STIMSIDE_W2M_LOSS1E3).

Examples:
    PYTHONPATH=src taskset -c 0 python -B benchmarks/bench_branch_p1_p3.py \\
        --mode p1-p3 --w2m-p1e3 /path/to/w2m_p1e3.stim --w2m-loss1e3 /path/to/w2m_loss1e3.stim
    PYTHONPATH=src taskset -c 0 python -B benchmarks/bench_branch_p1_p3.py \\
        --mode sweep --w2m-p1e3 /path/to/w2m_p1e3.stim --w2m-loss1e3 /path/to/w2m_loss1e3.stim
    PYTHONPATH=src taskset -c 0 python -B benchmarks/bench_branch_p1_p3.py --mode targets
"""

from __future__ import annotations

import argparse
import hashlib
import json
import os
from pathlib import Path
import platform
import resource
import statistics
import subprocess
import sys
import time
import warnings

import numpy as np
import stim

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
from _circuits import build_leakage_surface_code, random_t_cx, xmem_t

import stimside
from stimside import LeakageUint8Magic, MagicsideSimulator

_NOISE_SCALE_OPS = frozenset({
    "X_ERROR", "Y_ERROR", "Z_ERROR", "DEPOLARIZE1", "DEPOLARIZE2",
    "PAULI_CHANNEL_1", "PAULI_CHANNEL_2", "CORRELATED_ERROR", "E", "ELSE_CORRELATED_ERROR",
    "M", "MZ", "MX", "MY", "MR", "MRZ", "MRX", "MRY",
})


def scale_pauli_noise(circuit: stim.Circuit, factor: float) -> stim.Circuit:
    """Scale Pauli and readout error rates in `circuit` by `factor` (E/ELSE chains via absolute probs)."""
    if factor == 1.0:
        return circuit
    out = stim.Circuit()
    chain_abs: list[float] = []
    rem_old = 1.0
    for op in circuit.flattened():
        args = op.gate_args_copy()
        if op.name in ("E", "CORRELATED_ERROR", "ELSE_CORRELATED_ERROR") and args:
            if op.name != "ELSE_CORRELATED_ERROR":
                chain_abs, rem_old = [], 1.0
            p0 = float(args[0])
            q_old = p0 * rem_old
            rem_old *= 1.0 - p0
            q_new = q_old * factor
            denom = max(1e-15, 1.0 - sum(chain_abs))
            cond = min(1.0, q_new / denom)
            chain_abs.append(q_new)
            out.append(op.name, op.targets_copy(), [cond], tag=op.tag)
        elif args and op.name in _NOISE_SCALE_OPS:
            scaled = [min(1.0, float(a) * factor) for a in args]
            if op.name in ("PAULI_CHANNEL_1", "PAULI_CHANNEL_2") and sum(scaled) > 1.0:
                s = sum(scaled)
                scaled = [x / s for x in scaled]
            out.append(op.name, op.targets_copy(), scaled, tag=op.tag)
        else:
            out.append(op)
    return out


def _vm_hwm_mib() -> float:
    try:
        for line in Path("/proc/self/status").read_text(encoding="utf-8").splitlines():
            if line.startswith("VmHWM:"):
                return float(line.split()[1]) / 1024.0
    except OSError:
        pass
    ru = resource.getrusage(resource.RUSAGE_SELF).ru_maxrss
    return float(ru) / (1024.0 * 1024.0 if sys.platform == "darwin" else 1024.0)


def _git_sha() -> str:
    try:
        res = subprocess.run(
            ["git", "-C", str(Path(__file__).resolve().parent), "rev-parse", "HEAD"],
            capture_output=True, text=True, timeout=5, check=False,
        )
        if res.returncode == 0 and len(res.stdout.strip()) == 40:
            return res.stdout.strip()
    except (OSError, subprocess.SubprocessError):
        pass
    return "unknown"


def _pinned_cores() -> list[int]:
    if hasattr(os, "sched_getaffinity"):
        try:
            return sorted(os.sched_getaffinity(0))
        except OSError:
            return []
    return []


def _build_workload(spec: dict) -> tuple[stim.Circuit, str, bool]:
    kind = spec["kind"]
    if kind == "file":
        c = stim.Circuit.from_file(spec["path"])
        c = scale_pauli_noise(c, float(spec.get("noise_scale", 1.0)))
        return c, Path(spec["path"]).name, bool(spec.get("has_loss", False))
    if kind == "xmem":
        return xmem_t(int(spec["k"])), "benchmarks/_circuits.py:xmem_t", False
    if kind == "sc":
        d = int(spec["d"])
        return build_leakage_surface_code(d, d), "benchmarks/_circuits.py:build_leakage_surface_code", True
    if kind == "rand":
        return random_t_cx(int(spec["n"])), "benchmarks/_circuits.py:random_t_cx", False
    if kind == "disjoint_ccz":
        k = int(spec["k"])
        c = stim.Circuit()
        c.append("R", range(3 * k))
        c.append("H", range(3 * k))
        c.append("I", range(3 * k), tag="CCZ")
        c.append("MX", [0])
        return c, "benchmarks/bench_branch_p1_p3.py:disjoint_ccz", False
    raise ValueError(f"Unknown workload kind: {kind}")


def _run_worker(cfg: dict) -> dict:
    """Execute one isolated measurement in a fresh subprocess and return a schema v2 record."""
    warnings.simplefilter("ignore")
    if cfg.get("cold_store"):
        import stimside.simulator_magic as sm
        sm._BRANCH_STORE_MAX_NODES = 0

    circ, wfile, has_loss = _build_workload(cfg["workload"])
    engine = str(cfg["engine"])
    bsz = int(cfg["batch_size"])
    n_batches = int(cfg["batches"])
    seed = int(cfg["seed"])
    early_stop = bool(cfg.get("early_stop", False))
    fast_leakage = bool(cfg.get("fast_leakage", False)) if has_loss else None
    probe = bool(cfg.get("probe", engine == "branches"))
    max_comp = cfg.get("max_components", None)
    post_dets = list(range(circ.num_detectors)) if (early_stop and circ.num_detectors > 0) else None

    load_before = [round(x, 3) for x in os.getloadavg()]
    t_all0 = time.perf_counter()
    c_all0 = time.process_time()
    handler = LeakageUint8Magic(fast_leakage=bool(fast_leakage)) if has_loss else None
    kw: dict = {
        "batch_size": bsz,
        "seed": seed,
        "op_handler": handler,
        "_engine": engine,
        "_postselected_detectors": post_dets,
    }
    if engine == "branches":
        kw["_probe"] = probe
        kw["max_components"] = max_comp

    sim = MagicsideSimulator(circ, **kw)
    t_construct = time.perf_counter() - t_all0

    n_det = int(circ.num_detectors)
    accepted = 0
    first_det = [0] * (n_det + 1)
    b0_time = 0.0
    t_run0 = time.perf_counter()
    for b_i in range(n_batches):
        if b_i > 0:
            sim.clear()
        tb0 = time.perf_counter()
        sim.run()
        if n_det > 0:
            dets = sim.get_detector_flips()
        if b_i == 0:
            b0_time = time.perf_counter() - tb0
        if n_det > 0:
            any_d = dets.any(axis=1)
            accepted += int((~any_d).sum())
            fd = np.where(any_d, dets.argmax(axis=1), n_det)
            h = np.bincount(fd, minlength=n_det + 1)
            for idx, v in enumerate(h.tolist()):
                first_det[idx] += int(v)
        else:
            accepted += bsz
            first_det[0] += bsz
    t_run = time.perf_counter() - t_run0
    t_total = time.perf_counter() - t_all0
    c_total = time.process_time() - c_all0
    load_after = [round(x, 3) for x in os.getloadavg()]

    total_shots = bsz * n_batches
    after_b0_dt = max(1e-12, t_run - b0_time)
    steady_sps = float(bsz * (n_batches - 1) / after_b0_dt) if n_batches > 1 else float(total_shots / max(1e-12, t_run))

    is_branch = engine == "branches"
    cnt = sim._branch_counters() if is_branch else None
    pk_hist = cnt["branches_hist"] if cnt else {}
    peak_b = max((int(k) for k in pk_hist), default=0) if cnt else None
    fr = cnt["faults_realized"] if cnt else None

    return {
        "schema": "stimside-paper-results/2",
        "figure": cfg.get("figure", "bench_branch_p1_p3"),
        "engine": {
            "name": "magicside_branches" if is_branch else "magicside_terms",
            "version": f"stimside@{_git_sha()}",
            "package_version": stimside.__version__,
            "options": {
                "batch_size": bsz,
                "engine_requested": engine,
                "early_stop": early_stop,
                "fast_leakage": fast_leakage,
                "max_components": (256 if max_comp is None else max_comp) if is_branch else None,
                "cold_store": bool(cfg.get("cold_store", False)),
                "probe": probe if is_branch else None,
            },
        },
        "workload": {
            "id": cfg["workload_id"],
            "file": wfile,
            "sha256": hashlib.sha256(str(circ).encode("utf-8")).hexdigest(),
            "qubits": int(circ.num_qubits),
            "params": cfg.get("params", {}),
        },
        "machine": {
            "env_file": None,
            "cores": _pinned_cores(),
            "loadavg_before": load_before,
            "loadavg_after": load_after,
            "platform": platform.platform(),
            "python": platform.python_version(),
            "numpy": np.__version__,
            "stim": stim.__version__,
        },
        "run": {
            "seed": seed,
            "batch_size": bsz,
            "batches": n_batches,
            "shots": total_shots,
            "seconds_total": round(t_total, 6),
            "seconds_run": round(t_run, 6),
            "seconds_construct": round(t_construct, 6),
            "seconds_batch0": round(b0_time, 6),
            "cpu_wall_ratio": round(c_total / max(1e-12, t_total), 4),
            "rss_mb": round(_vm_hwm_mib(), 2),
        },
        "metrics": {
            "shots_per_s": round(total_shots / max(1e-12, t_total), 2),
            "steady_shots_per_s": round(steady_sps, 2),
            "ms_per_batch": round(1000.0 * t_run / n_batches, 3),
            "accepted": accepted,
            "first_det": first_det,
            "engine_used": cnt["engine_used"] if cnt else "terms",
            "probe_tripped": (bool(cnt["probe"]["tripped"]) if isinstance(cnt["probe"], dict) else False) if cnt else None,
            "switched_batches": int(cnt["switched_batches"]) if cnt else None,
            "parked_shots": int(cnt["parked_shots"]) if cnt else (int(np.count_nonzero(~sim._alive)) if sim._alive is not None else 0),
            "store_states": int(cnt["store_nodes"]) if cnt else None,
            "store_bytes": int(cnt["store_bytes_estimate"]) if cnt else None,
            "store_clears": int(cnt["store_clears"]) if cnt else None,
            "peak_branches": peak_b,
            "faults_by_type": (
                {"P": int(fr["pauli_faults"]), "L": None, "S2": int(fr["skipped_gates"]), "S3": int(fr["skipped_cczs"])}
                if fr else None
            ),
            "shots_with_fault": int(fr["shots_with_fault"]) if fr else None,
        },
        "status": "ok",
    }


def _spawn_worker(cfg: dict) -> dict:
    env = {
        **os.environ,
        "PYTHONDONTWRITEBYTECODE": "1",
        "OMP_NUM_THREADS": "1",
        "OPENBLAS_NUM_THREADS": "1",
        "MKL_NUM_THREADS": "1",
        "NUMEXPR_NUM_THREADS": "1",
    }
    proc = subprocess.run(
        [sys.executable, "-B", __file__, "--worker-json", json.dumps(cfg)],
        capture_output=True, text=True, env=env, timeout=600, check=False,
    )
    if proc.returncode != 0:
        raise RuntimeError(f"worker failed (rc={proc.returncode}):\n{proc.stderr[-2000:]}")
    return json.loads(proc.stdout.strip().splitlines()[-1])


def _interleaved(configs: list[dict], rounds: int, base_seed: int, records: list[dict]) -> dict[str, list[dict]]:
    by_label: dict[str, list[dict]] = {c["label"]: [] for c in configs}
    for r in range(rounds):
        for cfg in configs:
            c = dict(cfg)
            c["seed"] = base_seed + r
            rec = _spawn_worker(c)
            records.append(rec)
            by_label[cfg["label"]].append(rec)
    return by_label


def _med(recs: list[dict], path: tuple[str, ...]) -> float:
    vals = []
    for r in recs:
        cur: object = r
        for k in path:
            cur = cur[k]  # type: ignore[index]
        vals.append(float(cur))  # type: ignore[arg-type]
    return float(statistics.median(vals))


def _run_p1_p3(w2m_p: Path, w2m_l: Path, rounds: int, records: list[dict]) -> None:
    print(f"=== P1-P3 & Early-Stop Benchmarks ({rounds} interleaved rounds, cores={_pinned_cores()}) ===")
    # P1: w2m_p1e3, B=4096, 250 batches (1,024,000 shots)
    p1_cfgs = [
        {"label": "p1_terms", "figure": "P1", "workload_id": "w2m_p1e3", "workload": {"kind": "file", "path": str(w2m_p)},
         "engine": "terms", "batch_size": 4096, "batches": 250, "params": {"p": 1e-3, "p_loss": 0.0}},
        {"label": "p1_branch_full", "figure": "P1", "workload_id": "w2m_p1e3", "workload": {"kind": "file", "path": str(w2m_p)},
         "engine": "branches", "batch_size": 4096, "batches": 250, "probe": True, "params": {"p": 1e-3, "p_loss": 0.0}},
        {"label": "p1_branch_es", "figure": "P1", "workload_id": "w2m_p1e3", "workload": {"kind": "file", "path": str(w2m_p)},
         "engine": "branches", "batch_size": 4096, "batches": 250, "probe": True, "early_stop": True, "params": {"p": 1e-3, "p_loss": 0.0}},
    ]
    res = _interleaved(p1_cfgs, rounds, 101, records)
    t_sps = _med(res["p1_terms"], ("metrics", "shots_per_s"))
    b_sps = _med(res["p1_branch_full"], ("metrics", "shots_per_s"))
    be_sps = _med(res["p1_branch_es"], ("metrics", "shots_per_s"))
    print(f"P1 (1M shots, B=4096): terms={t_sps:,.1f} sps | branch_full={b_sps:,.1f} ({b_sps/t_sps:.2f}x, rss={_med(res['p1_branch_full'], ('run','rss_mb')):.1f} MiB) | branch_es={be_sps:,.1f} ({be_sps/t_sps:.2f}x)")

    # P2: cold store (12 batches = 49,152 shots)
    p2_cfgs = [
        {"label": "p2_terms", "figure": "P2", "workload_id": "w2m_p1e3", "workload": {"kind": "file", "path": str(w2m_p)},
         "engine": "terms", "batch_size": 4096, "batches": 12, "params": {"p": 1e-3, "cold": True}},
        {"label": "p2_branch_cold", "figure": "P2", "workload_id": "w2m_p1e3", "workload": {"kind": "file", "path": str(w2m_p)},
         "engine": "branches", "batch_size": 4096, "batches": 12, "cold_store": True, "probe": False, "params": {"p": 1e-3, "cold": True}},
    ]
    res2 = _interleaved(p2_cfgs, rounds, 201, records)
    t2 = _med(res2["p2_terms"], ("metrics", "shots_per_s"))
    b2 = _med(res2["p2_branch_cold"], ("metrics", "shots_per_s"))
    print(f"P2 (cold 49k shots, B=4096): terms={t2:,.1f} sps | branch_cold={b2:,.1f} ({b2/t2:.2f}x, rss={_med(res2['p2_branch_cold'], ('run','rss_mb')):.1f} MiB)")

    # P3 + Target 7/9: w2m_loss1e3, B=4096, 50 batches (204,800 shots) for terms/default/fast
    # (see --mode p3mem for the 120-batch / 250-batch memory check)
    p3_cfgs = [
        {"label": "p3_terms_fast", "figure": "P3", "workload_id": "w2m_loss1e3", "workload": {"kind": "file", "path": str(w2m_l), "has_loss": True},
         "engine": "terms", "batch_size": 4096, "batches": 50, "fast_leakage": True, "params": {"p": 1e-3, "p_loss": 1e-3}},
        {"label": "p3_branch_def", "figure": "P3", "workload_id": "w2m_loss1e3", "workload": {"kind": "file", "path": str(w2m_l), "has_loss": True},
         "engine": "branches", "batch_size": 4096, "batches": 50, "fast_leakage": False, "probe": True, "params": {"p": 1e-3, "p_loss": 1e-3}},
        {"label": "p3_branch_fast", "figure": "P3", "workload_id": "w2m_loss1e3", "workload": {"kind": "file", "path": str(w2m_l), "has_loss": True},
         "engine": "branches", "batch_size": 4096, "batches": 50, "fast_leakage": True, "probe": True, "params": {"p": 1e-3, "p_loss": 1e-3}},
        {"label": "p3_branch_fast_es", "figure": "P3", "workload_id": "w2m_loss1e3", "workload": {"kind": "file", "path": str(w2m_l), "has_loss": True},
         "engine": "branches", "batch_size": 4096, "batches": 50, "fast_leakage": True, "early_stop": True, "probe": True, "params": {"p": 1e-3, "p_loss": 1e-3}},
    ]
    res3 = _interleaved(p3_cfgs, rounds, 301, records)
    t3 = _med(res3["p3_terms_fast"], ("metrics", "shots_per_s"))
    for lbl in ("p3_branch_def", "p3_branch_fast", "p3_branch_fast_es"):
        sps = _med(res3[lbl], ("metrics", "shots_per_s"))
        rss = _med(res3[lbl], ("run", "rss_mb"))
        pk = max(r["metrics"]["peak_branches"] for r in res3[lbl])
        st = int(_med(res3[lbl], ("metrics", "store_states")))
        print(f"P3 {lbl:18s}: {sps:9,.1f} sps ({sps/t3:.2f}x vs terms {t3:,.1f}) peak={pk} states={st:,} rss={rss:.1f} MiB")

    # Early-stop sweep on w2m Pauli 3e-4, 1e-3, 3e-3, 1e-2 (50 batches = 204,800 shots, B=4096)
    print("=== Early-Stop Sweep (w2m, B=4096, 204,800 shots) ===")
    for p_val in (3e-4, 1e-3, 3e-3, 1e-2):
        scale = p_val / 1e-3
        es_cfgs = [
            {"label": f"es_full_{p_val}", "figure": "early_stop", "workload_id": f"w2m_p{p_val:g}",
             "workload": {"kind": "file", "path": str(w2m_p), "noise_scale": scale},
             "engine": "branches", "batch_size": 4096, "batches": 50, "probe": False, "early_stop": False, "params": {"p": p_val}},
            {"label": f"es_on_{p_val}", "figure": "early_stop", "workload_id": f"w2m_p{p_val:g}",
             "workload": {"kind": "file", "path": str(w2m_p), "noise_scale": scale},
             "engine": "branches", "batch_size": 4096, "batches": 50, "probe": False, "early_stop": True, "params": {"p": p_val}},
        ]
        re = _interleaved(es_cfgs, rounds, 401, records)
        sf = _med(re[f"es_full_{p_val}"], ("metrics", "store_states"))
        se = _med(re[f"es_on_{p_val}"], ("metrics", "store_states"))
        mf = _med(re[f"es_full_{p_val}"], ("metrics", "ms_per_batch"))
        me = _med(re[f"es_on_{p_val}"], ("metrics", "ms_per_batch"))
        cf = int(_med(re[f"es_full_{p_val}"], ("metrics", "store_clears")))
        ce = int(_med(re[f"es_on_{p_val}"], ("metrics", "store_clears")))
        print(
            f"p={p_val:5.0e}: states full={sf:7.0f} (clears={cf}) es={se:7.0f} (clears={ce}, {100*se/max(1,sf):4.1f}%) | "
            f"ms/batch full={mf:6.2f} es={me:6.2f} ({mf/me:.2f}x)"
        )


def _run_p3_mem(w2m_l: Path, rounds: int, records: list[dict]) -> None:
    print(f"=== P3 Memory Check (w2m_loss1e3, fast_leakage=True, B=4096, {rounds} round(s), cores={_pinned_cores()}) ===")
    cfgs = [
        {"label": "p3_mem_491k", "figure": "P3_mem", "workload_id": "w2m_loss1e3",
         "workload": {"kind": "file", "path": str(w2m_l), "has_loss": True},
         "engine": "branches", "batch_size": 4096, "batches": 120, "fast_leakage": True, "probe": True,
         "params": {"p": 1e-3, "p_loss": 1e-3, "shots": 491520}},
        {"label": "p3_mem_1m", "figure": "P3_mem", "workload_id": "w2m_loss1e3",
         "workload": {"kind": "file", "path": str(w2m_l), "has_loss": True},
         "engine": "branches", "batch_size": 4096, "batches": 250, "fast_leakage": True, "probe": True,
         "params": {"p": 1e-3, "p_loss": 1e-3, "shots": 1024000}},
    ]
    res = _interleaved(cfgs, rounds, 351, records)
    for lbl in ("p3_mem_491k", "p3_mem_1m"):
        sps = _med(res[lbl], ("metrics", "shots_per_s"))
        rss = _med(res[lbl], ("run", "rss_mb"))
        pk = max(r["metrics"]["peak_branches"] for r in res[lbl])
        sw = max(r["metrics"]["switched_batches"] for r in res[lbl])
        st = int(_med(res[lbl], ("metrics", "store_states")))
        sb = _med(res[lbl], ("metrics", "store_bytes")) / (1024.0 * 1024.0)
        cl = int(_med(res[lbl], ("metrics", "store_clears")))
        print(
            f"P3mem {lbl:12s}: {sps:9,.1f} sps | peak={pk} switched={sw} "
            f"states={st:,} store={sb:.1f} MiB clears={cl} rss={rss:.1f} MiB"
        )


def _run_targets(rounds: int, records: list[dict]) -> None:
    print(f"=== Target 1 (Disjoint CCZ k=5..10) & Target 2 (Random T n=10, 12) ({rounds} rounds) ===")
    for k in (5, 6, 7, 8, 9, 10):
        cfgs = [{
            "label": f"ccz_{k}", "figure": "target1", "workload_id": f"disjoint_ccz_k{k}",
            "workload": {"kind": "disjoint_ccz", "k": k}, "engine": "branches",
            "batch_size": 64, "batches": 1, "probe": False, "max_components": 2048, "params": {"k": k},
        }]
        res = _interleaved(cfgs, rounds, 501, records)[f"ccz_{k}"]
        print(f"disjoint_ccz k={k:2d}: batch0={_med(res, ('run','seconds_total')):.3f}s peak={res[0]['metrics']['peak_branches']}")
    for n in (10, 12):
        cfgs = [{
            "label": f"rand_{n}", "figure": "target2", "workload_id": f"rand_n{n}",
            "workload": {"kind": "rand", "n": n}, "engine": "branches",
            "batch_size": 64, "batches": 1, "probe": True, "max_components": None, "params": {"n": n},
        }]
        res = _interleaved(cfgs, rounds, 601, records)[f"rand_{n}"]
        m = res[0]["metrics"]
        print(f"rand_t_cx n={n:2d} (default): total={_med(res, ('run','seconds_total')):.3f}s rss={_med(res, ('run','rss_mb')):.1f} MiB probe_tripped={m['probe_tripped']} engine_used={m['engine_used']}")


def _run_sweep(w2m_p: Path | None, w2m_l: Path | None, rounds: int, records: list[dict]) -> None:
    print(f"=== Batch Sweep B in [64, 256, 1024, 4096, 16384] ({rounds} interleaved rounds, cores={_pinned_cores()}) ===")
    workloads: list[tuple[str, dict, int]] = [
        ("xmem_k0", {"kind": "xmem", "k": 0}, 16384),
        ("xmem_k2", {"kind": "xmem", "k": 2}, 16384),
        ("xmem_k4", {"kind": "xmem", "k": 4}, 16384),
        ("xmem_k6", {"kind": "xmem", "k": 6}, 16384),
        ("sc_d3", {"kind": "sc", "d": 3}, 16384),
        ("sc_d5", {"kind": "sc", "d": 5}, 4096),
        ("sc_d7", {"kind": "sc", "d": 7}, 2048),
        ("rand_n10", {"kind": "rand", "n": 10}, 512),
        ("rand_n12", {"kind": "rand", "n": 12}, 256),
    ]
    if w2m_p is not None:
        for p_val in (3e-4, 1e-3, 3e-3, 1e-2):
            workloads.append((f"w2m_p{p_val:g}", {"kind": "file", "path": str(w2m_p), "noise_scale": p_val / 1e-3}, 32768))
    if w2m_l is not None:
        workloads.append(("w2m_loss1e3", {"kind": "file", "path": str(w2m_l), "has_loss": True}, 32768))

    for wid, wspec, target_shots in workloads:
        for bsz in (64, 256, 1024, 4096, 16384):
            if wid.startswith("rand_") and bsz > 1024:
                continue
            if wid == "sc_d7" and bsz > 4096:
                continue
            nb = max(2, target_shots // bsz)
            fl = bool(wspec.get("has_loss", False))
            cfgs = [
                {"label": "terms", "figure": "sweep", "workload_id": wid, "workload": wspec,
                 "engine": "terms", "batch_size": bsz, "batches": nb, "fast_leakage": fl, "params": {"batch_size": bsz}},
                {"label": "branches", "figure": "sweep", "workload_id": wid, "workload": wspec,
                 "engine": "branches", "batch_size": bsz, "batches": nb, "fast_leakage": fl,
                 "probe": wid.startswith("rand_"), "params": {"batch_size": bsz}},
            ]
            res = _interleaved(cfgs, rounds, 701, records)
            ts = _med(res["terms"], ("metrics", "shots_per_s"))
            bs = _med(res["branches"], ("metrics", "shots_per_s"))
            eu = res["branches"][0]["metrics"]["engine_used"]
            tag = " [terms]" if eu == "terms" else ""
            print(f"{wid:14s} B={bsz:5d} ({nb:3d}x): terms={ts:9,.1f}  branch={bs:9,.1f} ({bs/ts:5.2f}x){tag}")


def main(argv: list[str] | None = None) -> int:
    ap = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    ap.add_argument("--worker-json", type=str, default=None, help=argparse.SUPPRESS)
    ap.add_argument("--mode", choices=("p1-p3", "p3mem", "sweep", "targets", "all"), default="targets")
    ap.add_argument("--rounds", type=int, default=3)
    ap.add_argument("--w2m-p1e3", type=Path, default=None)
    ap.add_argument("--w2m-loss1e3", type=Path, default=None)
    ap.add_argument("--jsonl", type=Path, default=None)
    args = ap.parse_args(argv)

    if args.worker_json is not None:
        print(json.dumps(_run_worker(json.loads(args.worker_json))))
        return 0

    w2m_p = args.w2m_p1e3 or (Path(os.environ["STIMSIDE_W2M_P1E3"]) if os.environ.get("STIMSIDE_W2M_P1E3") else None)
    w2m_l = args.w2m_loss1e3 or (Path(os.environ["STIMSIDE_W2M_LOSS1E3"]) if os.environ.get("STIMSIDE_W2M_LOSS1E3") else None)
    records: list[dict] = []
    if args.mode in ("targets", "all"):
        _run_targets(args.rounds, records)
    if args.mode in ("p1-p3", "all"):
        if w2m_p is None or w2m_l is None:
            ap.error("--mode p1-p3 requires --w2m-p1e3 and --w2m-loss1e3 (or STIMSIDE_W2M_P1E3 / STIMSIDE_W2M_LOSS1E3)")
        _run_p1_p3(w2m_p, w2m_l, args.rounds, records)
    if args.mode == "p3mem":
        if w2m_l is None:
            ap.error("--mode p3mem requires --w2m-loss1e3 (or STIMSIDE_W2M_LOSS1E3)")
        _run_p3_mem(w2m_l, args.rounds, records)
    if args.mode in ("sweep", "all"):
        _run_sweep(w2m_p, w2m_l, args.rounds, records)
    if args.jsonl is not None:
        args.jsonl.parent.mkdir(parents=True, exist_ok=True)
        with args.jsonl.open("w", encoding="utf-8") as f:
            for rec in records:
                f.write(json.dumps(rec, allow_nan=False) + "\n")
    return 0


if __name__ == "__main__":
    sys.exit(main())
