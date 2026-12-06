#!/usr/bin/env python3
"""Standalone mutation-check runner for the stabilizer-branch engine.

Injects the three deliberate errors from the stabilizer-branch engine plan into
isolated temporary copies of ``glue/stimside`` (never modifying the working
checkout) and verifies that the fast tier of the seven branch test files passes
on the unmutated baseline and kills every mutant:

1. ``split`` (``src/stimside/_native/branch_kernels.hpp``):
   Negates the second branch weight (``mm == 1U``) inside ``resolve_one``,
   decomposing ``A|psi>`` instead of ``|psi>``.
2. ``absorb`` (``src/stimside/_native/branch_kernels.hpp``):
   Flips ``&& inner_m`` to ``&& !inner_m`` on the absorbed-measurement frame
   XOR inside ``mbr_batch_step_meas``.
3. ``skipsign`` (``src/stimside/_magic/branch_backend.py``):
   Drops the inverse quarter-turn sign flip (``flip = 0`` instead of
   ``2 if inverse else 0``) when un-applying a skipped Clifford gate.

Usage (from ``glue/stimside``)::

    python tools/branch_mutants/run_branch_mutants.py
    python tools/branch_mutants/run_branch_mutants.py --mutants skipsign --skip-baseline
"""

from __future__ import annotations

import argparse
import dataclasses
import os
import re
import shutil
import subprocess
import sys
import tempfile
import time
from pathlib import Path

PACKAGE_ROOT = Path(__file__).resolve().parents[2]

BRANCH_TEST_FILES: tuple[str, ...] = (
    "src/stimside/_native/branch_state_test.py",
    "src/stimside/_native/branch_kernels_test.py",
    "src/stimside/_magic/branch_resolve_test.py",
    "src/stimside/_magic/branch_store_test.py",
    "src/stimside/simulator_magic_branch_test.py",
    "src/stimside/simulator_magic_branch_counters_test.py",
    "src/stimside/simulator_magic_branch_leakage_test.py",
)

_FAIL_RE = re.compile(r"^(FAILED|ERROR)\s+(\S+)", re.MULTILINE)


@dataclasses.dataclass(frozen=True)
class MutantSpec:
    """Single-site source mutation with an exact unique-match anchor."""

    name: str
    rel_path: str
    description: str
    old: str
    new: str


MUTANTS: tuple[MutantSpec, ...] = (
    MutantSpec(
        name="split",
        rel_path="src/stimside/_native/branch_kernels.hpp",
        description="Negate second split-branch weight (mm == 1U) in resolve_one",
        old=(
            "            f = cmul(f, canon(qc));\n"
            "            const uint32_t qc_id = store.intern_canonical(std::move(qc));\n"
            "            const int32_t rc = resolve_one_cached(\n"
        ),
        new=(
            "            f = cmul(f, canon(qc));\n"
            "            if (mm == 1U) { f.re = -f.re; f.im = -f.im; }  // MUTANT split\n"
            "            const uint32_t qc_id = store.intern_canonical(std::move(qc));\n"
            "            const int32_t rc = resolve_one_cached(\n"
        ),
    ),
    MutantSpec(
        name="absorb",
        rel_path="src/stimside/_native/branch_kernels.hpp",
        description="Flip inner_m polarity on absorbed-measurement frame XOR in mbr_batch_step_meas",
        old=(
            "            if (r.meas_type == mbr::kMeasAbsorbed && inner_m) {\n"
            "                mbr::xor_frame_words(fx_s, fz_s, r.absorb_x, r.absorb_z, nw);\n"
            "            }\n"
            "            nodes[s] = inner_m ? r.child1 : r.child0;\n"
            "            const int16_t cpk = inner_m ? r.pk1 : r.pk0;\n"
        ),
        new=(
            "            if (r.meas_type == mbr::kMeasAbsorbed && !inner_m) {  // MUTANT absorb\n"
            "                mbr::xor_frame_words(fx_s, fz_s, r.absorb_x, r.absorb_z, nw);\n"
            "            }\n"
            "            nodes[s] = inner_m ? r.child1 : r.child0;\n"
            "            const int16_t cpk = inner_m ? r.pk1 : r.pk0;\n"
        ),
    ),
    MutantSpec(
        name="skipsign",
        rel_path="src/stimside/_magic/branch_backend.py",
        description="Drop inverse sign flip (flip = 0) on skipped Clifford gate quarter-turns",
        old="        k, flip = len(seq), (2 if inverse else 0)\n",
        new="        k, flip = len(seq), 0  # MUTANT skipsign\n",
    ),
)

MUTANT_BY_NAME: dict[str, MutantSpec] = {m.name: m for m in MUTANTS}


def _copy_clean_package(src_pkg: Path, dst_pkg: Path) -> None:
    """Copy ``glue/stimside`` excluding compiled binaries, caches, and build artifacts."""
    ignore = shutil.ignore_patterns(
        "__pycache__",
        "*.pyc",
        "*.pyo",
        "*.so",
        "*.dylib",
        "*.pyd",
        "*.dll",
        ".*build_id*",
        ".pytest_cache",
        "build",
        "dist",
        "*.egg-info",
        ".benchmarks",
    )
    shutil.copytree(src_pkg, dst_pkg, ignore=ignore)


def _check_unique_patterns(pkg_root: Path, selected: list[MutantSpec]) -> list[str]:
    """Return error strings for any mutant whose anchor does not match exactly once."""
    errors: list[str] = []
    for spec in selected:
        target = pkg_root / spec.rel_path
        if not target.is_file():
            errors.append(f"{spec.name}: missing target file {spec.rel_path}")
            continue
        text = target.read_text(encoding="utf-8")
        count = text.count(spec.old)
        if count != 1:
            errors.append(
                f"{spec.name}: expected exactly 1 match in {spec.rel_path}, found {count}"
            )
    return errors


def _inject_mutant(pkg_root: Path, spec: MutantSpec) -> None:
    """Apply ``spec`` in-place inside an isolated copy, asserting exact count == 1."""
    target = pkg_root / spec.rel_path
    text = target.read_text(encoding="utf-8")
    count = text.count(spec.old)
    if count != 1:
        raise RuntimeError(
            f"Mutant {spec.name!r}: expected 1 match in {target}, found {count}"
        )
    target.write_text(text.replace(spec.old, spec.new, 1), encoding="utf-8")


def _run_fast_branch_tests(
    pkg_dir: Path, tmp_dir: Path, *, maxfail: int
) -> tuple[int, float, list[str], str]:
    """Run the fast tier of the 7 branch test files in ``pkg_dir`` with isolated ``TMPDIR``."""
    env = os.environ.copy()
    env.update(
        {
            "PYTHONDONTWRITEBYTECODE": "1",
            "OMP_NUM_THREADS": "1",
            "OPENBLAS_NUM_THREADS": "1",
            "MKL_NUM_THREADS": "1",
            "NUMEXPR_NUM_THREADS": "1",
            "PYTHONPATH": str(pkg_dir / "src"),
            "TMPDIR": str(tmp_dir),
        }
    )
    cmd: list[str] = [
        sys.executable,
        "-B",
        "-m",
        "pytest",
        "-q",
        "-p",
        "no:cacheprovider",
        "-m",
        "not slow",
        "--tb=short",
    ]
    if maxfail > 0:
        cmd.append(f"--maxfail={maxfail}")
    cmd.extend(BRANCH_TEST_FILES)

    t0 = time.perf_counter()
    proc = subprocess.run(
        cmd,
        cwd=str(pkg_dir),
        env=env,
        capture_output=True,
        text=True,
        check=False,
    )
    dt = time.perf_counter() - t0
    combined = proc.stdout + ("\n" + proc.stderr if proc.stderr else "")
    failing_nodes = [f"{kind} {node}" for kind, node in _FAIL_RE.findall(combined)]
    return proc.returncode, dt, failing_nodes, combined


def _parse_args(argv: list[str] | None = None) -> argparse.Namespace:
    parser = argparse.ArgumentParser(
        description="Run the 3 stabilizer-branch engine deliberate-error mutants in isolated temp copies."
    )
    parser.add_argument(
        "--mutants",
        nargs="+",
        choices=tuple(MUTANT_BY_NAME),
        default=list(MUTANT_BY_NAME),
        help="Subset of mutants to run (default: all three).",
    )
    parser.add_argument(
        "--skip-baseline",
        action="store_true",
        help="Skip the unmutated baseline pass before injecting mutants.",
    )
    parser.add_argument(
        "--maxfail",
        type=int,
        default=10,
        help="Stop pytest after N failures per mutant (0 = run all; default: 10).",
    )
    return parser.parse_args(argv)


def main(argv: list[str] | None = None) -> int:
    args = _parse_args(argv)
    seen: set[str] = set()
    selected: list[MutantSpec] = []
    for name in args.mutants:
        if name not in seen:
            seen.add(name)
            selected.append(MUTANT_BY_NAME[name])

    # Step 1: Pre-check exact pattern uniqueness on the unmutated package tree.
    pattern_errors = _check_unique_patterns(PACKAGE_ROOT, selected)
    if pattern_errors:
        for err in pattern_errors:
            print(f"[ERROR] {err}", file=sys.stderr)
        return 2

    # Step 2: Baseline check on an isolated clean copy.
    if not args.skip_baseline:
        print("[baseline] running fast branch test suite in isolated copy...", flush=True)
        with tempfile.TemporaryDirectory(prefix="stimside_branch_mut_base_") as work:
            work_path = Path(work)
            pkg_copy = work_path / "stimside"
            tmp_dir = work_path / "tmp"
            tmp_dir.mkdir()
            _copy_clean_package(PACKAGE_ROOT, pkg_copy)
            rc, dt, fails, output = _run_fast_branch_tests(pkg_copy, tmp_dir, maxfail=0)
            if rc != 0:
                print(
                    f"[baseline] FAILED (rc={rc}, {dt:.1f}s); aborting before mutation runs.",
                    file=sys.stderr,
                )
                for line in fails[:10]:
                    print(f"  {line}", file=sys.stderr)
                tail = "\n".join(output.strip().splitlines()[-20:])
                if tail:
                    print(tail, file=sys.stderr)
                return 3
            summary = output.strip().splitlines()[-1] if output.strip() else "ok"
            print(f"[baseline] PASSED ({dt:.1f}s): {summary}", flush=True)

    # Step 3: Inject and test each mutant in its own isolated clean copy.
    killed = 0
    survived: list[str] = []
    for spec in selected:
        print(f"[mutant:{spec.name}] {spec.description}", flush=True)
        with tempfile.TemporaryDirectory(prefix=f"stimside_branch_mut_{spec.name}_") as work:
            work_path = Path(work)
            pkg_copy = work_path / "stimside"
            tmp_dir = work_path / "tmp"
            tmp_dir.mkdir()
            _copy_clean_package(PACKAGE_ROOT, pkg_copy)
            _inject_mutant(pkg_copy, spec)
            rc, dt, fails, output = _run_fast_branch_tests(
                pkg_copy, tmp_dir, maxfail=args.maxfail
            )
            if rc != 0:
                killed += 1
                print(
                    f"[mutant:{spec.name}] KILLED (rc={rc}, {dt:.1f}s, {len(fails)} failing test(s)):",
                    flush=True,
                )
                for node in fails:
                    print(f"  - {node}", flush=True)
                if not fails:
                    tail = "\n".join(output.strip().splitlines()[-10:])
                    print(tail, flush=True)
            else:
                survived.append(spec.name)
                print(f"[mutant:{spec.name}] SURVIVED (rc=0, {dt:.1f}s)!", file=sys.stderr)

    print(f"\nSummary: killed {killed}/{len(selected)} mutants.", flush=True)
    if survived:
        print(f"SURVIVED: {', '.join(survived)}", file=sys.stderr)
        return 1
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
