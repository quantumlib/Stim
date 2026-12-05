# Copyright 2026 Google LLC
"""Check bit-for-bit identical shots between branch mode and lockstep term mode.

Usage:
    PYTHONPATH=src python -B benchmarks/check_identical_shots.py --builtin
    PYTHONPATH=src python -B benchmarks/check_identical_shots.py \\
        --circuit /path/to/circuit.stim --shots 102400 --batch-size 4096 --seed 101
"""

from __future__ import annotations

import argparse
import json
import os
from pathlib import Path
import sys
import time
import warnings

import numpy as np
import stim

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
from _circuits import build_leakage_surface_code, random_t_cx, xmem_t

from stimside import LeakageUint8Magic, MagicsideSimulator

_LEAKAGE_TAG_PREFIXES = (
    "LEAKAGE_",
    "CONDITIONED_ON_",
)


def has_leakage_tags(circuit: stim.Circuit) -> bool:
    for op in circuit.flattened():
        if op.tag and any(op.tag.startswith(p) for p in _LEAKAGE_TAG_PREFIXES):
            return True
    return False


def check_circuit(
    name: str,
    circuit: stim.Circuit,
    *,
    shots: int,
    batch_size: int,
    seed: int,
    use_leakage: bool | None = None,
    fast_leakage: bool = False,
    early_stop: bool = False,
    max_components: int | None = None,
) -> dict:
    if batch_size < 1 or shots < 1:
        raise ValueError("shots and batch_size must be >= 1")
    n_batches = (shots + batch_size - 1) // batch_size
    actual_shots = n_batches * batch_size
    leaky = has_leakage_tags(circuit) if use_leakage is None else bool(use_leakage)
    post_dets = list(range(circuit.num_detectors)) if (early_stop and circuit.num_detectors > 0) else None

    def _make(engine: str) -> MagicsideSimulator:
        handler = LeakageUint8Magic(fast_leakage=fast_leakage) if leaky else None
        kw: dict = {
            "batch_size": batch_size,
            "seed": seed,
            "op_handler": handler,
            "_engine": engine,
            "_postselected_detectors": post_dets,
        }
        if engine == "branches":
            kw["_probe"] = False
            kw["max_components"] = max_components
        else:
            kw["_lockstep"] = True
        return MagicsideSimulator(circuit, **kw)

    t0 = time.perf_counter()
    sim_b = _make("branches")
    sim_t = _make("terms")
    shots_agreed = 0
    bits_agreed = 0
    bits_total = 0
    first_mismatch: dict | None = None

    for b_idx in range(n_batches):
        if b_idx > 0:
            sim_b.clear()
            sim_t.clear()
        sim_b.run()
        sim_t.run()
        rb = sim_b.get_final_measurement_records()
        rt = sim_t.get_final_measurement_records()
        eq = rb == rt
        shot_ok = np.all(eq, axis=1)
        shots_agreed += int(np.count_nonzero(shot_ok))
        bits_agreed += int(np.count_nonzero(eq))
        bits_total += int(eq.size)
        if first_mismatch is None and not bool(np.all(shot_ok)):
            bad_s = int(np.flatnonzero(~shot_ok)[0])
            bad_m = int(np.flatnonzero(~eq[bad_s])[0])
            first_mismatch = {
                "batch": b_idx,
                "shot": b_idx * batch_size + bad_s,
                "record": bad_m,
                "branch_bit": int(rb[bad_s, bad_m]),
                "term_bit": int(rt[bad_s, bad_m]),
            }

    elapsed = time.perf_counter() - t0
    cnt = sim_b._branch_counters()
    return {
        "name": name,
        "qubits": int(circuit.num_qubits),
        "records_per_shot": int(circuit.num_measurements),
        "leakage": leaky,
        "fast_leakage": bool(fast_leakage) if leaky else None,
        "early_stop": bool(early_stop),
        "seed": int(seed),
        "batch_size": int(batch_size),
        "shots_total": int(actual_shots),
        "shots_agreed": int(shots_agreed),
        "bits_total": int(bits_total),
        "bits_agreed": int(bits_agreed),
        "mismatches": int(bits_total - bits_agreed),
        "first_mismatch": first_mismatch,
        "switched_batches": int(cnt["switched_batches"]),
        "seconds": round(elapsed, 3),
    }


def _builtin_suite(seed: int) -> list[tuple[str, stim.Circuit, int, int, bool, bool]]:
    """Return `(name, circuit, shots, batch_size, fast_leakage, early_stop)` built-in checks."""
    return [
        ("xmem_k0", xmem_t(0), 256, 64, False, False),
        ("xmem_k2", xmem_t(2), 256, 64, False, False),
        ("xmem_k4", xmem_t(4), 256, 64, False, False),
        ("xmem_k6", xmem_t(6), 256, 64, False, False),
        ("xmem_k6_early_stop", xmem_t(6), 256, 64, False, True),
        ("sc_d3_leak", build_leakage_surface_code(3, 3), 256, 64, False, False),
        ("sc_d3_leak_fast", build_leakage_surface_code(3, 3), 256, 64, True, False),
        ("sc_d5_leak", build_leakage_surface_code(5, 5), 128, 64, False, False),
        ("sc_d7_leak", build_leakage_surface_code(7, 7), 64, 64, False, False),
        ("xmem_d7_k2_118q", xmem_t(2, distance=7, rounds=3, p=0.001), 64, 64, False, False),
        ("rand_n10_cap64_switch", random_t_cx(10, layers=6, p_t=0.25, seed=seed), 128, 64, False, False),
    ]


def main(argv: list[str] | None = None) -> int:
    ap = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    ap.add_argument("--circuit", type=Path, default=None, help="Path to an external .stim circuit.")
    ap.add_argument("--builtin", action="store_true", help="Run built-in cross-engine suite.")
    ap.add_argument("--shots", type=int, default=4096, help="Total shots for --circuit (rounded up to batch size).")
    ap.add_argument("--batch-size", type=int, default=1024, help="Batch size for --circuit.")
    ap.add_argument("--seed", type=int, default=101, help="Base seed.")
    ap.add_argument("--fast-leakage", action="store_true", help="Use fast_leakage=True when circuit has loss tags.")
    ap.add_argument("--early-stop", action="store_true", help="Enable _postselected_detectors on all detectors.")
    ap.add_argument("--max-components", type=int, default=None, help="Override branch max_components (default 256).")
    ap.add_argument("--json-out", type=Path, default=None, help="Optional path to write JSON summary.")
    args = ap.parse_args(argv)
    if args.circuit is None and not args.builtin:
        ap.error("pass --circuit PATH and/or --builtin")

    warnings.simplefilter("ignore")
    results: list[dict] = []
    if args.circuit is not None:
        circ = stim.Circuit.from_file(str(args.circuit))
        results.append(
            check_circuit(
                args.circuit.name,
                circ,
                shots=args.shots,
                batch_size=args.batch_size,
                seed=args.seed,
                fast_leakage=args.fast_leakage,
                early_stop=args.early_stop,
                max_components=args.max_components,
            )
        )
    if args.builtin:
        for idx, (name, circ, shots, bsz, fl, es) in enumerate(_builtin_suite(args.seed)):
            mc = 64 if "cap64" in name else args.max_components
            results.append(
                check_circuit(
                    name, circ, shots=shots, batch_size=bsz, seed=args.seed + idx,
                    fast_leakage=fl, early_stop=es, max_components=mc,
                )
            )

    tot_shots = sum(r["shots_total"] for r in results)
    tot_agreed = sum(r["shots_agreed"] for r in results)
    tot_bits = sum(r["bits_total"] for r in results)
    tot_bits_agreed = sum(r["bits_agreed"] for r in results)
    for r in results:
        status = "PASS" if r["mismatches"] == 0 else "FAIL"
        print(
            f"[{status}] {r['name']:24s} shots={r['shots_agreed']}/{r['shots_total']} "
            f"bits={r['bits_agreed']}/{r['bits_total']} switched={r['switched_batches']} ({r['seconds']:.2f}s)"
        )
    print(f"TOTAL: shots={tot_agreed}/{tot_shots} bits={tot_bits_agreed}/{tot_bits} mismatches={tot_bits - tot_bits_agreed}")

    if args.json_out is not None:
        args.json_out.parent.mkdir(parents=True, exist_ok=True)
        args.json_out.write_text(
            json.dumps(
                {
                    "total_shots": tot_shots,
                    "shots_agreed": tot_agreed,
                    "total_bits": tot_bits,
                    "bits_agreed": tot_bits_agreed,
                    "results": results,
                },
                indent=2,
            )
            + "\n",
            encoding="utf-8",
        )
    return 0 if tot_bits == tot_bits_agreed else 1


if __name__ == "__main__":
    sys.exit(main())
