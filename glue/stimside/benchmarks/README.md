# Magicside benchmarks

Throughput, batch-sweep, and cross-engine verification benchmarks for the Magicside simulator
(default term engine and stabilizer-branch engine) and its Coset comparison. They live outside
`src/` on purpose: `layering_test` rejects unclassified modules under `src/stimside`, pytest only
collects `src` (`testpaths`), and the sdist/wheel ship `src/` only. Nothing here runs in CI (except
lightweight CLI/schema smoke checks in `simulator_magic_branch_counters_test.py` when run from a
source checkout).

## Reproducing every table (single-core pinned commands)

```bash
cd Stim/glue/stimside
export PYTHONDONTWRITEBYTECODE=1 OMP_NUM_THREADS=1 OPENBLAS_NUM_THREADS=1 MKL_NUM_THREADS=1 NUMEXPR_NUM_THREADS=1

# Table 1 (Targets 1-2, P1-P3, early-stop sweep) + Table 3 (B=64..16384 fresh-start sweep):
PYTHONPATH=src taskset -c 0 python -B benchmarks/bench_branch_p1_p3.py --mode all --rounds 3 \
    --w2m-p1e3 /path/to/w2m_p1e3.stim --w2m-loss1e3 /path/to/w2m_loss1e3.stim --jsonl /tmp/p1_p3_sweep.jsonl

# Table 1 P3 memory row (491,520 and 1,024,000 shots on w2m_loss1e3, fast_leakage=True):
PYTHONPATH=src taskset -c 0 python -B benchmarks/bench_branch_p1_p3.py --mode p3mem --rounds 3 \
    --w2m-loss1e3 /path/to/w2m_loss1e3.stim --jsonl /tmp/p3mem.jsonl

# Table 2 (warm-window best-of-3 reps at B=64):
PYTHONPATH=src taskset -c 0 python -B benchmarks/bench_magic_suite.py --reps 3 --jsonl /tmp/suite.jsonl

# Table 4 (all 6 identical-shots verification commands: 256,128 shots / 3,671,296 bits):
PYTHONPATH=src taskset -c 0 python -B benchmarks/check_identical_shots.py --builtin
PYTHONPATH=src taskset -c 0 python -B benchmarks/check_identical_shots.py \
    --circuit /path/to/w2m_p1e3.stim --shots 102400 --batch-size 4096 --seed 101
PYTHONPATH=src taskset -c 0 python -B benchmarks/check_identical_shots.py \
    --circuit /path/to/w2m_p1e3.stim --shots 16384 --batch-size 4096 --seed 102 --early-stop
PYTHONPATH=src taskset -c 0 python -B benchmarks/check_identical_shots.py \
    --circuit /path/to/w2m_loss1e3.stim --shots 102400 --batch-size 4096 --seed 201 --fast-leakage
PYTHONPATH=src taskset -c 0 python -B benchmarks/check_identical_shots.py \
    --circuit /path/to/w2m_loss1e3.stim --shots 16384 --batch-size 4096 --seed 202
PYTHONPATH=src taskset -c 0 python -B benchmarks/check_identical_shots.py \
    --circuit /path/to/w2m_loss1e3.stim --shots 16384 --batch-size 4096 --seed 203 --fast-leakage --early-stop

# Statistical & throughput cross-check on any external .stim circuit:
PYTHONPATH=src taskset -c 0 python -B benchmarks/compare_magic_engines.py \
    --circuit /path/to/w2m_p1e3.stim --shots 102400 --batch-size 4096 --seed 101 --check

# Branch-engine deliberate-error mutation check (3 mutants: split, absorb, skipsign):
python -B tools/branch_mutants/run_branch_mutants.py
```

**Reproducing the `e41c542` baseline comparisons:** export `e41c542` into a temporary directory
via `git archive e41c542 glue/stimside | tar -x -C /tmp/stimside_e41c542`, then from
`/tmp/stimside_e41c542/glue/stimside` run `PYTHONPATH=src taskset -c 0 python -B benchmarks/bench_magic_suite.py --reps 3`
for the default-engine regression check, and 3 rounds of 250 batches (`B=4096`, seeds `102..104`,
`_engine="branches"`) on `w2m_p1e3.stim` (P1) and 50 batches (`B=4096`, seeds `302..304`, default
`LeakageUint8Magic()`, `_engine="branches"`) on `w2m_loss1e3.stim` (P3).

### Scripts & Suites

- **`bench_magic_suite.py`**: Runs three synthetic suites built in `_circuits.py` at batch size `B=64`,
  `seed=1`, one warm-up batch, then **best of `--reps` (default 3) in a single process** of
  `clear(); run(); get_detector_flips()` (stdout prints warm-window `steady_shots_per_s`; `--jsonl`
  writes both end-to-end `shots_per_s` and warm-window `steady_shots_per_s`):
  - `sc`: leaky rotated surface code `d=3, 5` (`Coset`, `Magic` term engine, and `branch` engine).
  - `xmem`: X-memory `d=3`, 3 rounds, `+ k = 0, 2, 4, 6` T gates (`live` = default term engine,
    `compiled` = `fault_mode="SELECTOR"`, `query` = `backend="QUERY"`, and `branch` =
    `_engine="branches", max_components=4096`).
  - `rand`: random `T+CX` on `n=12` qubits (43 non-cancelling T gates; `live` vs `branch`). On
    unstructured random T circuits, the branch engine's probe trips cleanly and hands execution to
    the term engine (printed with `[terms]` and recorded with `engine_used="terms"`,
    `probe_tripped=true` so plots treat it as a term-engine row).
  - Optional `--jsonl PATH` (alias `--json-lines`) writes one JSON object per `(workload, engine)`
    entry (24 lines for all 3 suites) conforming to the **`stimside-paper-results/2`** schema
    (`engine.options` includes `engine_requested`, `early_stop`, `fast_leakage`—`null` without
    loss—and `max_components`; `metrics` includes `engine_used`, `probe_tripped`,
    `switched_batches`, `parked_shots`, `store_states`, `store_bytes`, `store_clears`,
    `peak_branches`, `faults_by_type`, `shots_with_fault`, and `branch_counters`). Note that
    `run.rss_mb` in `--jsonl` is process-wide `ru_maxrss` across entries; use fresh subprocesses
    (as in `bench_branch_p1_p3.py` below) for isolated memory measurements.
- **`bench_branch_p1_p3.py`**: Fresh-subprocess, interleaved-round harness reproducing P1–P3
  (`--mode p1-p3`), P3 491k/1M memory check (`--mode p3mem`), Targets 1–2 (`--mode targets`), the
  W2m early-stop sweep (`p = 3e-4` to `1e-2`), and the `B = 64..16384` fresh-start batch sweep
  (`--mode sweep`) across `xmem`, leaky `sc`, `rand`, and external W2m circuits (supplied via
  `--w2m-p1e3` / `--w2m-loss1e3` or `STIMSIDE_W2M_P1E3` / `STIMSIDE_W2M_LOSS1E3`). Writes
  `stimside-paper-results/2` JSONL.
- **`check_identical_shots.py`**: Verifies bit-for-bit identical measurement records between
  `_engine="branches"` and `_engine="terms", _lockstep=True` with identical seeds, reporting exact
  `shots_agreed / shots_total`, `bits_agreed / bits_total`, and `switched_batches` on built-in
  circuits (`--builtin`) and external `.stim` circuits (`--circuit`, `--fast-leakage`,
  `--early-stop`).
- **`compare_magic_engines.py`**: Statistical and throughput comparison of `_engine="terms"` vs
  `_engine="branches"` on any external `.stim` circuit (`--circuit <path>`) on acceptance rate
  (`|z| < 3.0`), first-detection histogram (chi-square `p > 0.01`), throughput, and counters.
  External cultivation circuits derived from `github.com/kaavyas99/MSC_foldedH` (arXiv:2509.05212)
  stay strictly outside the `Stim` repository because the upstream repository carries no license.

## Measuring correctly (the machine is noisy)

- Pin to a dedicated core (`taskset -c 0`), fix single-threaded BLAS (`OMP_NUM_THREADS=1
  OPENBLAS_NUM_THREADS=1 MKL_NUM_THREADS=1 NUMEXPR_NUM_THREADS=1`), and record `os.getloadavg()`
  before and after every run. Compare **ratios** (`branches/terms`, before/after) by interleaving
  fresh subprocesses across at least 3 rounds and reporting medians.
- Throughput is a performance reference only: no unit test asserts on it.

## Stabilizer-branch engine benchmarks (post-audit fix round, commit `0fb88e9`)

### Environment & Protocol

- **Measured commit**: `0fb88e9` (includes R9 lean leakage paths `7c5c438`, Flipside skip-gate
  `8eed90c`, and post-audit fixes R1–R6 including D6 bit-for-bit state merging; `src/stimside`
  production code is unchanged in R7). Baseline comparisons below use clean exports of `e41c542`.
- **Hardware**: `AMD EPYC 7B13` (`x86_64`, 64 logical CPUs / 32 physical cores, 1 socket, `128 MiB` L3 cache, `117.9 GiB` RAM)
- **OS & Compiler**: `Linux-7.1.6-1rodete1-amd64-x86_64-with-glibc2.43`, `g++ (Debian 15.2.0-17) 15.2.0`
- **Software**: `Python 3.13.18`, `numpy 2.4.4`, `stim 1.16.dev1776288508`, `stimside 0.1.0`
- **Pinning & Isolation**: `taskset -c 0`, single-threaded BLAS/OMP, pre-built native libraries in
  clean `git archive` exports outside the working checkout. Fresh subprocess per engine and round
  (3 interleaved rounds) in `bench_branch_p1_p3.py`, with `cpu/wall = 0.9993–0.9996` on every
  P1–P3 / P3mem run. Recorded 1-min loadavg:
  - `bench_magic_suite.py` (`0fb88e9` and `e41c542`): `0.62–1.04`
  - `bench_branch_p1_p3.py --mode all` + `--mode p3mem`: `0.73–7.44` (`0.73` at start, `1.48` after
    `--mode all`, `1.29` after `--mode p3mem`)
  - `e41c542` P1/P3 baseline (3 rounds): `0.40–1.92`
- **External W2m Circuits** (kept outside `Stim`; magic stage of fault-distance-3 cultivation,
  20 qubits, 14 measurements, 14 detectors, derived from `github.com/kaavyas99/MSC_foldedH`,
  arXiv:2509.05212):
  - `w2m_p1e3.stim` (Pauli `1e-3`, no loss): SHA-256 `fc50ef7d83c19dec56408f049f952bdc173474891bb79d02830e2fa57af48c72`
  - `w2m_loss1e3.stim` (Pauli `1e-3` + atom loss `1e-3`): SHA-256 `afcd206edf9fcaa383d03c9ec209e43e4ca21c16241077b7e590bc89e2bb550d`

### Table 1 — P1–P3, Targets 1–2, & Early-Stop Summary (`0fb88e9`, `taskset -c 0`, 3 interleaved rounds)

*(Every throughput is end-to-end from a fresh start including construction, probe, and batch 0.
Early-stop speedups compare `branches` **with early stop** against `terms` **without early stop**;
early stop in the term engine was not benchmarked. Same-machine re-measured `e41c542` 3-round
baselines on core 0: P1 = `69,901.1` sps [`69,287.0–70,688.8`], P3 = `20,032.9` sps
[`19,859.9–20,104.5`]; improvement-plan target baselines: P1 = `65,600` sps, P3 = `18,100` sps.
Note: an earlier IP10 README quoted `2.77×` for `187,349 / 70,500`; the exact quotient was
`2.66×`.)*

| Benchmark | Workload & Config | `terms` Median (min–max) | `branches` Median (min–max) | Speedup / Peak / RSS |
|---|---|---|---|---|
| **P1 (warm, full)** | `w2m_p1e3`, `B=4096`, `1,024,000` shots (250 batches), early stop off | `10,149.9` sps (`10,087.0–10,309.6`) | **`194,027.9`** sps (`190,980.0–196,283.3`) | **19.12×** vs terms (**2.78×** vs `e41c542` `69.9k`; **2.96×** vs plan `65.6k`), `72,633` states, `VmHWM` `154.5 MiB` |
| **P1 (warm, early stop)** | Same, `_postselected_detectors` on all 14 detectors | `10,149.9` sps (no early stop) | **`225,766.4`** sps (`220,151.7–226,842.9`) | **22.24×** vs terms (no early stop), `28,645` states, `VmHWM` `97.7 MiB` |
| **P2 (cold store)** | `w2m_p1e3`, `B=4096`, `49,152` shots (12 batches), `_BRANCH_STORE_MAX_NODES=0` | `9,919.6` sps (`9,730.9–10,096.9`) | **`52,024.3`** sps (`51,769.7–52,911.8`) | **5.24×** vs terms, `11` clears, `VmHWM` `72.3 MiB` |
| **P3 (loss, default)** | `w2m_loss1e3`, `B=4096`, `204,800` shots (50 batches), default `LeakageUint8Magic()` | `6,068.6` sps (`fast_leakage=True`) | **`37,025.6`** sps (`36,024.3–37,191.1`) | **6.10×** vs terms (**1.85×** vs `e41c542` `20.0k`; **2.05×** vs plan `18.1k`), peak `128`, `156,713` states, `VmHWM` `299.9 MiB` |
| **P3 (loss, `fast_leakage`)** | Same, `LeakageUint8Magic(fast_leakage=True)` | `6,068.6` sps (`6,040.4–6,177.6`) | **`43,756.7`** sps (`43,624.1–44,390.8`) | **7.21×** vs terms (**2.18×** vs `e41c542` `20.0k`; **2.42×** vs plan `18.1k`), **peak `8`**, `141,166` states, `VmHWM` `250.5 MiB` |
| **P3 (loss, `fast_leakage` + early stop)** | Same, `fast_leakage=True` + early stop | `6,068.6` sps (no early stop) | **`72,503.2`** sps (`70,756.1–72,726.6`) | **11.95×** vs terms (no early stop; **3.62×** vs `e41c542` `20.0k`), **peak `8`**, `36,092` states, `VmHWM` `111.2 MiB` |
| **P3 memory (`--mode p3mem`)** | `w2m_loss1e3`, `fast_leakage=True`, `B=4096`, default cap `256`, `491,520` / `1,024,000` shots | — | `49,987.6` sps (`491k`) / `49,687.4` sps (`1M`) | **peak `8`**, `0` switched, `262,229` states (`0` clears) / `239,619` states (`1` clear), `VmHWM` **`405.7 MiB`** (`491k`) / **`449.2 MiB`** (`1M`) |
| **Target 1 (disjoint CCZ)** | `k = 5, 6, 7, 8, 9, 10` disjoint `I[CCZ]` + `MX 0` (`B=64`, `max_components=2048`, `_probe=False`) | — | `0.025, 0.058, 0.122, 0.230, 0.432, 0.983` s | peaks `32..1,024` (all `< 1.0 s`) |
| **Target 2 (random T, default)** | `random_t_cx(10)` and `(12)`, default `max_components=256`, probe on (`B=64`) | — | `0.107 s` (`70.3 MiB`) / `0.471 s` (`125.9 MiB`) | probe trips cleanly, completes via `terms` |

**Early-stop sweep on `w2m_p1e3` (`0fb88e9`, `B=4096`, `204,800` shots / 50 batches, 3 interleaved rounds, `taskset -c 0`):**

| Pauli `p` | Full states (`clears`) | Early-stop states (`clears`) | State ratio | Full `ms/batch` | Early-stop `ms/batch` | Speedup |
|---|---:|---:|---:|---:|---:|---:|
| `3e-4` | `8,355` (`0`) | `3,586` (`0`) | `42.9%` | `17.68` | `16.19` | `1.09×` |
| `1e-3` | `31,412` (`0`) | `11,299` (`0`) | `36.0%` | `26.96` | `19.68` | `1.37×` |
| `3e-3` | `110,608` (`0`) | `35,282` (`0`) | `31.9%` | `57.98` | `26.79` | `2.16×` |
| `1e-2` | `226,806` (`2`) | `92,804` (`0`) | `40.9%` | `320.26` | `45.27` | **`7.07×`** |

**Target 10 & Target 11 assessment:** Target 11 is met (`2.16× >= 1.4×` at `3e-3`, `7.07× >= 4×`
with `0` store clears at `1e-2`). **Target 10 (`<= 40%` stored states across `3e-4..3e-3`) is
missed at `p=3e-4` (`42.9%`, vs `<= 40%` target)** and met at `1e-3` (`36.0%`) and `3e-3`
(`31.9%`), because merging of bit-identical states deduplicates a higher fraction of late-stage
states in the full run than in the shorter early-stop prefixes.

### Table 2 — `bench_magic_suite.py` (`0fb88e9`, `B=64`, `--reps 3`, warm-window best-of-3 in one process, `taskset -c 0`, load `0.62–1.04`)

*(Protocol differs from Table 3: `bench_magic_suite.py` runs 1 warm-up batch and reports the **best
of 3** multi-batch reps (2–10 batches/rep) in one process (`steady_shots_per_s`), whereas Table 3 measures
fresh-start 3-round subprocess medians including construction and cold batches. That protocol
difference explains why `sc_d5` at `B=64` reads `0.85×` here vs `0.94×` in Table 3, and why
`rand_n12` `branch [terms]` shows `206.6` sps after probe handoff in a warm window vs `178` sps
from a fresh start in Table 3.)*

| Suite / Workload | Coset / `live` | Magic / `compiled` | `query` | `branch` (`max_components=4096`) | Branch vs Magic/`live` | Branch `peak` / `store_nodes` |
|---|---:|---:|---:|---:|---:|---|
| `sc_d3` (leaky SC `d=3`) | `8,832.9` | `3,439.5` | — | **`5,238.8`** | **1.52×** | `1` / `2,003` |
| `sc_d5` (leaky SC `d=5`) | `3,870.1` | `903.5` | — | **`767.4`** | **0.85×** | `1` / `25,718` |
| `xmem_k0` (`d=3, k=0 T`) | `13,570.7` | `121.2` | `86.9` | **`43,017.5`** | **3.17×** | `1` / `18` |
| `xmem_k2` (`d=3, k=2 T`) | `11,990.5` | `118.1` | `84.8` | **`40,739.5`** | **3.40×** | `2` / `40` |
| `xmem_k4` (`d=3, k=4 T`) | `9,905.9` | `114.1` | `83.0` | **`40,317.6`** | **4.07×** | `4` / `75` |
| `xmem_k6` (`d=3, k=6 T`) | `9,488.0` | `107.1` | `83.4` | **`40,124.6`** | **4.23×** | `8` / `191` |
| `rand_n12` (12q, 43 T) | `194.1` | — | — | `206.6` `[terms]` | probe → `terms` | `0` (`probe_tripped=True`) / `150` |

**Default term-engine regression check (`0fb88e9` vs `e41c542`, `bench_magic_suite.py --reps 3`, `taskset -c 0`, load `0.62–1.04`):**

| Workload | `e41c542` `terms` (sps) | `0fb88e9` `terms` (sps) | Ratio (`0fb88e9 / e41c542`) |
|---|---:|---:|---:|
| `sc_d3` (leaky SC `d=3`) | `3,011.3` | `3,439.5` | **`1.14×`** (R9 lean leakage paths) |
| `sc_d5` (leaky SC `d=5`) | `802.3` | `903.5` | **`1.13×`** (R9 lean leakage paths) |
| `xmem_k0` | `12,144.9` | `13,570.7` | **`1.12×`** |
| `xmem_k2` | `11,665.1` | `11,990.5` | **`1.03×`** |
| `xmem_k4` | `9,694.6` | `9,905.9` | **`1.02×`** |
| `xmem_k6` | `9,219.2` | `9,488.0` | **`1.03×`** |
| `rand_n12` | `191.7` | `194.1` | **`1.01×`** |

**Honest regime notes:**
- With lazy Clifford frame advancement, cached event calls, sparse noise sampling, and R9 lean
  leakage paths, `branch` beats `live` (`terms`) even at `B=64` on `xmem k=0..6` (**3.17×–4.23×**
  warm-window; **3.12×–3.91×** fresh-start) and `sc_d3` (**1.52×** warm-window; **1.48×**
  fresh-start).
- On **high-distance leaky Clifford circuits** (`sc_d5`, `sc_d7`), individual loss events split
  shots onto distinct paths so store reuse drops sharply; `branch` generally trails `Magic`
  (`0.71×–0.94×` on `sc_d5` across `B=64..16384`; `0.35×–0.66×` on `sc_d7` at `B=64, 1024, 4096`,
  with `B=256` near parity at `1.09×` due to non-monotonic `terms` throughput under cache/load
  effects), and both trail `CosetsideSimulator` (`3,870.1` sps on `sc_d5` at `B=64`). Use
  `CosetsideSimulator` (or `_engine="terms"` if mixing with Magicside APIs) for high-distance
  leaky Clifford circuits.
- On unstructured random T circuits (`rand_n10`, `rand_n12`), the probe detects branch explosion in
  `<0.5 s` and switches cleanly to the term engine, with `~1–12%` probe/handoff overhead on short
  fresh-start batches (Table 3).

### Table 3 — Fresh-Start Batch Sweep (`0fb88e9`, `B = 64..16384`, `taskset -c 0`, 3 interleaved rounds, `shots/s`)

*(Fresh subprocess per engine and round, including construction and cold first batch; `B=256` is
the `MagicsideSampler` default; `[terms]` marks probe handoff. **Per-cell shot budgets** via
`nb = max(2, target_shots // B)`: **`32,768` shots** for all `w2m_*` rows — i.e., `8` batches at
`B=4096` and `2` batches at `B=16384` — **`16,384`** for `xmem_k*` and `sc_d3`, **`4,096`** for
`sc_d5`, **`2,048`** for `sc_d7`, **`512`** for `rand_n10`, and **`256`** for `rand_n12`. Because
the sweep runs only 8 batches from a fresh start at `B=4096` on `w2m_p1e3` and `w2m_loss1e3`, store
warm-up occupies a much larger fraction of wall time than in Table 1's 250-batch P1 (`1,024,000`
shots, `194,027.9` sps) and 50-batch P3 (`204,800` shots, `43,756.7` sps) runs.)*

| Workload (`target_shots`) | `B=64` (`terms` / `branch`) | `B=256` (`terms` / `branch`) | `B=1024` (`terms` / `branch`) | `B=4096` (`terms` / `branch`) | `B=16384` (`terms` / `branch`) |
|---|---|---|---|---|---|
| `xmem_k0` (`16,384`) | `13,233` / `41,253` (**3.12×**) | `27,028` / `127,451` (**4.72×**) | `40,272` / `273,243` (**6.78×**) | `44,716` / `388,768` (**8.69×**) | `41,942` / `532,165` (**12.69×**) |
| `xmem_k2` (`16,384`) | `11,742` / `38,295` (**3.26×**) | `23,546` / `107,237` (**4.55×**) | `33,476` / `198,805` (**5.94×**) | `37,370` / `257,704` (**6.90×**) | `32,584` / `373,544` (**11.46×**) |
| `xmem_k4` (`16,384`) | `9,552` / `37,296` (**3.90×**) | `17,674` / `104,304` (**5.90×**) | `22,766` / `191,339` (**8.40×**) | `22,913` / `247,711` (**10.81×**) | `18,140` / `367,152` (**20.24×**) |
| `xmem_k6` (`16,384`) | `9,225` / `36,039` (**3.91×**) | `16,653` / `100,757` (**6.05×**) | `21,005` / `185,338` (**8.82×**) | `20,626` / `237,889` (**11.53×**) | `17,054` / `349,924` (**20.52×**) |
| `sc_d3` (`16,384`, leaky) | `3,723` / `5,509` (**1.48×**) | `9,288` / `13,618` (**1.47×**) | `20,878` / `31,964` (**1.53×**) | `30,903` / `59,355` (**1.92×**) | `37,060` / `90,964` (**2.45×**) |
| `sc_d5` (`4,096`, leaky) | `900` / `843` (`0.94×`) | `1,953` / `1,512` (`0.77×`) | `3,348` / `2,473` (`0.74×`) | `4,760` / `3,379` (`0.71×`) | `4,716` / `4,245` (`0.90×`) |
| `sc_d7` (`2,048`, leaky) | `262` / `173` (`0.66×`) | `238` / `260` (`1.09×`) | `621` / `352` (`0.57×`) | `1,103` / `384` (`0.35×`) | — |
| `rand_n10` (`512`) | `933` / `879` (`0.94×`) `[terms]` | `913` / `827` (`0.91×`) `[terms]` | `1,159` / `1,099` (`0.95×`) `[terms]` | — | — |
| `rand_n12` (`256`) | `201` / `178` (`0.89×`) `[terms]` | `243` / `230` (`0.95×`) `[terms]` | `282` / `278` (`0.99×`) `[terms]` | — | — |
| `w2m_p3e-4` (`32,768`) | `1,066` / `20,801` (**19.51×**) | `4,066` / `51,167` (**12.58×**) | `8,431` / `96,233` (**11.41×**) | `11,546` / `135,684` (**11.75×**) | `12,598` / `162,447` (**12.89×**) |
| `w2m_p1e-3` (`32,768`) | `1,107` / `16,262` (**14.69×**) | `3,146` / `36,703` (**11.67×**) | `6,595` / `65,886` (**9.99×**) | `9,908` / `91,529` (**9.24×**) | `10,699` / `108,544` (**10.15×**) |
| `w2m_p3e-3` (`32,768`) | `1,028` / `10,956` (**10.66×**) | `2,198` / `21,162` (**9.63×**) | `4,673` / `32,423` (**6.94×**) | `6,261` / `41,443` (**6.62×**) | `6,802` / `45,265` (**6.65×**) |
| `w2m_p1e-2` (`32,768`) | `766` / `5,240` (**6.84×**) | `1,684` / `7,767` (**4.61×**) | `2,297` / `9,962` (**4.34×**) | `2,619` / `10,827` (**4.13×**) | `2,840` / `11,347` (**4.00×**) |
| `w2m_loss1e3` (`32,768`, `fast`) | `909` / `4,916` (**5.41×**) | `1,813` / `11,149` (**6.15×**) | `3,601` / `20,559` (**5.71×**) | `5,789` / `32,803` (**5.67×**) | `6,848` / `43,595` (**6.37×**) |

### Table 4 — Cross-Engine Identical-Shots Verification (`0fb88e9`, `check_identical_shots.py`)

Same seed, `_engine="branches"` vs `_engine="terms", _lockstep=True` (all 6 commands above; every
row ran with `switched_batches = 0`):

| Workload | Options | Shots Agreed | Record Bits Agreed | Mismatches |
|---|---|---:|---:|---:|
| Built-in suite (11 circuits: `xmem k=0..6`, `sc d=3,5,7`, `xmem d=7 118q`, `rand n=10`) | default, `fast_leakage`, early stop, cap=64 | `2,176 / 2,176` | `115,968 / 115,968` | `0` |
| `w2m_p1e3.stim` (`seed=101`, `102`) | full (`102,400`) + early stop (`16,384`) | `118,784 / 118,784` | `1,662,976 / 1,662,976` | `0` |
| `w2m_loss1e3.stim` (`seed=201..203`) | `fast_leakage` (`102,400`) + default (`16,384`) + `fast+es` (`16,384`) | `135,168 / 135,168` | `1,892,352 / 1,892,352` | `0` |
| **Total** | | **`256,128 / 256,128`** | **`3,671,296 / 3,671,296`** | **`0`** |

### Largest Measured Numerical Deviations & Target 14 Code Size (`0fb88e9`)

- **V5 (beyond 20 axes, 21–24 qubits vs independent dense statevector `_DenseSV24`):** largest Born
  probability difference **`1.27e-11`** (`ccz8`: `1.27e-11`, `ccz7`: `4.38e-13`, `ccz5_t6`:
  `4.60e-14`, `ident24`: `0.00e+00`; bound `< 1e-10`).
- **V7 (`run_direct` replay on mixed sparse noise + `M(0.2)` and `xmem_t(6)`):** largest per-step
  Born probability difference **`2.22e-16`**, largest quantum log-mass difference **`1.78e-15`**,
  largest total log-mass difference **`1.78e-15`** (`circ_mix` with `M(0.2)`: `2.22e-16` /
  `8.88e-16` / `1.78e-15`; `xmem_t(6)`: `2.22e-16` / `1.78e-15` / `1.78e-15`; bound `< 1e-10`).
- **T14c authors' `w2m_p1e3.stim` replay (16 shots, `requested_outcomes` pinned):** largest
  per-step Born probability difference **`9.99e-16`**, largest quantum log-mass difference
  **`1.22e-15`**, largest total log-mass difference **`1.33e-15`**.
- **T14a (`320` random `n=1..8` states vs vendored `bqfe` oracle):** largest dense amplitude
  difference **`0.00e+00`**, largest scalar phase/factor difference **`3.14e-16`** (bound `< 1e-12`).
- **T14c (`16q` 256 shots + `20` random `n=3..6` circuits vs vendored `bsm` oracle):** largest
  probability difference **`1.11e-15`** (`5.00e-16` on `16q`, `1.11e-15` on `20` random), largest
  branch state weight difference **`1.45e-15`** (`5.02e-16` on `16q`, `1.45e-15` on `20` random;
  bound `< 1e-12`).
- **Target 14 line counts (`wc -l` at `0fb88e9`):**
  - `src/stimside/_native/branch_kernels.hpp`: **`4,470`** lines (target ~4,200 — **missed**, +270)
  - `src/stimside/_native/branch_kernels.py`: **`838`** lines (target ~950 — **met**)
  - `src/stimside/_magic/branch_backend.py`: **`987`** lines (target ~850 — **missed**, +137)
  - Context files: `src/stimside/_magic/sparse_noise.py`: `699` lines; `src/stimside/simulator_magic.py`: `3,790` lines.

### Sanitizer Verification Recipe (V9)

```bash
# Run in a clean export (with an isolated TMPDIR so branch_test_api also builds fresh under CXX):
export TMPDIR=/tmp/stimside_asan_tmp && mkdir -p "$TMPDIR"
export CXX="g++ -fsanitize=address,undefined -fno-omit-frame-pointer -g"
export LD_PRELOAD="$(g++ -print-file-name=libasan.so) $(g++ -print-file-name=libstdc++.so.6)"
export ASAN_OPTIONS=detect_leaks=0 UBSAN_OPTIONS=print_stacktrace=1
PYTHONPATH=src python -B -m pytest -q -o cache_dir=/tmp/pytest_asan \
    src/stimside/_native/branch_state_test.py \
    src/stimside/_native/branch_kernels_test.py \
    src/stimside/_magic/branch_resolve_test.py \
    src/stimside/_magic/branch_store_test.py \
    src/stimside/simulator_magic_branch_test.py \
    src/stimside/simulator_magic_branch_counters_test.py \
    src/stimside/simulator_magic_branch_leakage_test.py \
    src/stimside/_native/magic_engine_block_hostile_test.py \
    src/stimside/simulator_magic_block_engine_test.py
```

## Related checks that are NOT here

The chi envelope (12 commuting T on 12 qubits -> chi = 4096; 8 qubits with k = 8 -> chi = 256) is
already asserted by
`simulator_magic_test.py::test_magic_chi_envelope_commuting_t_and_scaling_pattern`
(0.25 s, runs in the default suite).
