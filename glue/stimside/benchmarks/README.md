# Magicside benchmarks

Throughput, batch-sweep, and cross-engine verification benchmarks for the Magicside simulator
(default term engine and stabilizer-branch engine) and its Coset comparison. They live outside
`src/` on purpose: `layering_test` rejects unclassified modules under `src/stimside`, pytest only
collects `src` (`testpaths`), and the sdist/wheel ship `src/` only. Nothing here runs in CI (except
lightweight CLI/schema smoke checks in `simulator_magic_branch_counters_test.py` when run from a
source checkout).

```bash
cd Stim/glue/stimside
export PYTHONDONTWRITEBYTECODE=1 OMP_NUM_THREADS=1 OPENBLAS_NUM_THREADS=1 MKL_NUM_THREADS=1 NUMEXPR_NUM_THREADS=1

PYTHONPATH=src taskset -c 0 python -B benchmarks/bench_magic_suite.py --reps 3 --jsonl /tmp/suite.jsonl
PYTHONPATH=src taskset -c 0 python -B benchmarks/bench_branch_p1_p3.py --mode all --rounds 3 \
    --w2m-p1e3 /path/to/w2m_p1e3.stim --w2m-loss1e3 /path/to/w2m_loss1e3.stim --jsonl /tmp/p1_p3_sweep.jsonl
PYTHONPATH=src taskset -c 0 python -B benchmarks/check_identical_shots.py --builtin
PYTHONPATH=src taskset -c 0 python -B benchmarks/check_identical_shots.py \
    --circuit /path/to/w2m_p1e3.stim --shots 102400 --batch-size 4096 --seed 101
PYTHONPATH=src taskset -c 0 python -B benchmarks/compare_magic_engines.py \
    --circuit /path/to/w2m_p1e3.stim --shots 102400 --batch-size 4096 --seed 101 --check
```

### Scripts & Suites

- **`bench_magic_suite.py`**: Runs three synthetic suites built in `_circuits.py` at batch size `B=64`,
  `seed=1`, one warm-up batch, then best of `--reps` (default 3) of `clear(); run(); get_detector_flips()`
  (numbers are warm-window shots/s):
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
- **`bench_branch_p1_p3.py`**: Fresh-subprocess, interleaved-round harness reproducing P1–P3,
  Targets 1–2 (disjoint CCZ `k=5..10` and random T `n=10, 12`), the W2m early-stop sweep
  (`p = 3e-4` to `1e-2`), and the `B = 64..16384` batch sweep across `xmem`, leaky `sc`, `rand`,
  and external W2m circuits (supplied via `--w2m-p1e3` / `--w2m-loss1e3` or `STIMSIDE_W2M_P1E3` /
  `STIMSIDE_W2M_LOSS1E3`). Writes `stimside-paper-results/2` JSONL.
- **`check_identical_shots.py`**: Verifies bit-for-bit identical measurement records between
  `_engine="branches"` and `_engine="terms", _lockstep=True` with identical seeds, reporting exact
  `shots_agreed / shots_total` and `bits_agreed / bits_total` on built-in circuits (`--builtin`)
  and external `.stim` circuits (`--circuit`, `--fast-leakage`, `--early-stop`).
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

## Stabilizer-branch engine benchmarks (IP10)

### Environment & Protocol

- **Hardware**: `AMD EPYC 7B13` (`x86_64`, 64 logical CPUs / 32 physical cores, 1 socket, `128 MiB` L3 cache, `117.9 GiB` RAM)
- **OS & Compiler**: `Linux-7.1.6-1rodete1-amd64-x86_64-with-glibc2.43`, `g++ (Debian 15.2.0-17) 15.2.0`
- **Software**: `Python 3.13.18`, `numpy 2.4.4`, `stim 1.16.dev1776288508`, `stimside 0.1.0`
- **Pinning & Isolation**: `taskset -c 0`, single-threaded BLAS/OMP, fresh subprocess per engine and
  round, 3 interleaved rounds, `cpu/wall = 0.999–1.000` on every P1–P3 run. 1-min loadavg:
  `1.09–10.97` during `bench_branch_p1_p3.py --mode all` (settling to `1.93` at completion) and
  `1.3–1.8` during the `e41c542` comparison and `bench_magic_suite.py` rounds.
- **External W2m Circuits** (kept outside `Stim`; magic stage of fault-distance-3 cultivation,
  20 qubits, 14 measurements, 14 detectors, derived from `github.com/kaavyas99/MSC_foldedH`,
  arXiv:2509.05212):
  - `w2m_p1e3.stim` (Pauli `1e-3`, no loss): SHA-256 `fc50ef7d83c19dec56408f049f952bdc173474891bb79d02830e2fa57af48c72`
  - `w2m_loss1e3.stim` (Pauli `1e-3` + atom loss `1e-3`): SHA-256 `afcd206edf9fcaa383d03c9ec209e43e4ca21c16241077b7e590bc89e2bb550d`

### Table 1 — P1–P3, Targets 1–2, & Early-Stop Summary (`taskset -c 0`, 3 interleaved rounds)

| Benchmark | Workload & Config | `terms` Median (min–max) | `branches` Median (min–max) | Speedup / Peak / RSS |
|---|---|---|---|---|
| **P1 (warm, full)** | `w2m_p1e3`, `B=4096`, `1,024,000` shots from fresh start, early stop off | `9,543.2` sps (`9,517.3–9,684.5`) | **`187,349.0`** sps (`184,319.5–188,768.4`) | **19.63×** vs terms (**2.77×** vs `e41c542` `70.5k`), `VmHWM` `152.1 MiB` |
| **P1 (warm, early stop)** | Same, `_postselected_detectors` on all 14 detectors | `9,543.2` sps (full) | **`218,667.3`** sps (`214,914.3–219,316.0`) | **22.91×** vs terms, `VmHWM` `97.0 MiB` |
| **P2 (cold store)** | `w2m_p1e3`, `B=4096`, `49,152` shots, `_BRANCH_STORE_MAX_NODES=0` | `9,585.5` sps (`9,142.9–9,711.2`) | **`52,307.8`** sps (`51,561.1–52,627.0`) | **5.46×** vs terms, `VmHWM` `72.0 MiB` |
| **P3 (loss, default)** | `w2m_loss1e3`, `B=4096`, `204,800` shots, default `LeakageUint8Magic()` | `5,496.2` sps (`fast_leakage=True`) | **`32,945.0`** sps (`32,185.8–33,598.3`) | **5.99×** vs terms (**1.70×** vs `e41c542`), peak `128`, `VmHWM` `290.9 MiB` |
| **P3 (loss, `fast_leakage`)** | Same, `LeakageUint8Magic(fast_leakage=True)` | `5,496.2` sps (`5,465.7–5,512.3`) | **`39,404.1`** sps (`39,085.0–39,706.6`) | **7.17×** vs terms (**2.04×** vs `e41c542`), **peak `8`**, `VmHWM` `238.4 MiB` |
| **P3 (loss, `fast_leakage` + early stop)** | Same, `fast_leakage=True` + early stop | `5,496.2` sps (full) | **`55,050.0`** sps (`54,302.3–55,346.9`) | **10.02×** vs terms, **peak `8`**, `34,658` states, `VmHWM` `110.8 MiB` |
| **P3 memory (491k / 1M shots)** | `w2m_loss1e3`, `fast_leakage=True`, `B=4096`, default cap `256` | — | `43,874.9` sps (`491k`) / `44,254.0` sps (`1,024k`) | **peak `8`**, `0` switched batches, `VmHWM` **`374.4 MiB`** (`491k`) / **`468.3 MiB`** (`1M`) |
| **Target 1 (disjoint CCZ)** | `k = 5, 6, 7, 8, 9, 10` disjoint `I[CCZ]` + `MX 0` | — | `0.025, 0.058, 0.120, 0.225, 0.432, 0.981` s | peaks `32..1,024` (all `< 1.0 s`) |
| **Target 2 (random T, default)** | `random_t_cx(10)` and `(12)`, default `max_components=256`, probe on | — | `0.110 s` (`69.4 MiB`) / `0.466 s` (`126.1 MiB`) | probe trips cleanly, completes via `terms` |

**Early-stop sweep on `w2m_p1e3` (`B=4096`, `204,800` shots, 3 interleaved rounds, `taskset -c 0`):**

| Pauli `p` | Full states (`clears`) | Early-stop states (`clears`) | State ratio | Full `ms/batch` | Early-stop `ms/batch` | Speedup |
|---|---:|---:|---:|---:|---:|---:|
| `3e-4` | `8,212` (`0`) | `3,538` (`0`) | `43.1%` | `18.11` | `15.95` | `1.14×` |
| `1e-3` | `30,690` (`0`) | `11,148` (`0`) | `36.3%` | `27.69` | `20.04` | `1.38×` |
| `3e-3` | `107,362` (`0`) | `34,581` (`0`) | `32.2%` | `58.57` | `27.75` | `2.11×` |
| `1e-2` | `221,358` (`2`) | `91,167` (`0`) | `41.2%` | `330.92` | `47.52` | **`6.96×`** |

*(Note: at `p=3e-4`, content-based state merging shrinks both `full`—from ~9,169 to 8,212—and `early_stop`—from ~3,659 to 3,538—deduplicating relatively more late-stage full states, which shifts the ratio slightly from 39.9% to 43.1%.)*

### Table 2 — `bench_magic_suite.py` (`B=64`, `--reps 3`, `taskset -c 0`, 3-round medians, load `1.3–1.8`)

| Suite / Workload | Coset / `live` | Magic / `compiled` | `query` | `branch` (`max_components=4096`) | Branch vs Magic/`live` | Branch `peak` / `store_nodes` |
|---|---:|---:|---:|---:|---:|---|
| `sc_d3` (leaky SC `d=3`) | `7,587.0` | `2,986.6` | — | **`4,316.4`** | **1.45×** | `1` / `1,506` |
| `sc_d5` (leaky SC `d=5`) | `3,193.1` | `802.1` | — | **`697.3`** | **0.87×** | `1` / `20,584` |
| `xmem_k0` (`d=3, k=0 T`) | `13,352.6` | `118.9` | `85.1` | **`42,672.8`** | **3.20×** | `1` / `18` |
| `xmem_k2` (`d=3, k=2 T`) | `11,611.6` | `112.8` | `83.3` | **`41,195.8`** | **3.55×** | `2` / `40` |
| `xmem_k4` (`d=3, k=4 T`) | `9,499.0` | `112.3` | `81.9` | **`40,445.1`** | **4.26×** | `4` / `75` |
| `xmem_k6` (`d=3, k=6 T`) | `9,287.7` | `105.2` | `81.7` | **`39,924.5`** | **4.30×** | `8` / `191` |
| `rand_n12` (12q, 43 T) | `190.1` | — | — | `201.8` `[terms]` | probe → `terms` | `0` (`probe_tripped=True`) / `150` |

**Honest regime notes:**
- With lazy Clifford frame advancement, cached event calls, and sparse noise sampling, `branch` now
  beats `live` (`terms`) even at `B=64` on `xmem k=0..6` (**3.20×–4.30×**) and `sc_d3` (**1.45×**).
- On **high-distance leaky Clifford circuits** (`sc_d5`, `sc_d7`), individual loss events split shots
  onto distinct paths so store reuse drops sharply; `branch` trails `Magic` (`0.87×` on `sc_d5`,
  `0.40×–0.70×` on `sc_d7` in Table 3) and both trail `CosetsideSimulator` (`3,193.1` sps on `sc_d5`).
  Use `CosetsideSimulator` (or `_engine="terms"` if mixing with Magicside APIs) for high-distance
  leaky Clifford circuits.
- On unstructured random T circuits (`rand_n10`, `rand_n12`), the probe detects branch explosion in
  `<0.5 s` and switches cleanly to the term engine.
- Default-engine regression check vs `e41c542` (3 interleaved rounds on core 0): `sc_d3` `1.05×`,
  `sc_d5` `1.02×`, `xmem k=0..6` `0.99×–1.03×` (no regression).

### Table 3 — Batch Sweep (`B = 64, 256, 1024, 4096, 16384`, `taskset -c 0`, 3 interleaved rounds, `shots/s`)

*(Fresh start per subprocess; `B=256` is the `MagicsideSampler` default; `[terms]` marks probe handoff.)*

| Workload | `B=64` (`terms` / `branch`) | `B=256` (`terms` / `branch`) | `B=1024` (`terms` / `branch`) | `B=4096` (`terms` / `branch`) | `B=16384` (`terms` / `branch`) |
|---|---|---|---|---|---|
| `xmem_k0` | `12,383` / `40,584` (**3.28×**) | `26,275` / `124,299` (**4.73×**) | `38,366` / `259,392` (**6.76×**) | `44,138` / `390,750` (**8.85×**) | `41,671` / `520,161` (**12.48×**) |
| `xmem_k2` | `11,281` / `37,531` (**3.33×**) | `22,868` / `105,053` (**4.59×**) | `32,437` / `194,493` (**6.00×**) | `33,804` / `252,525` (**7.47×**) | `29,748` / `369,814` (**12.43×**) |
| `xmem_k4` | `9,192` / `36,979` (**4.02×**) | `16,646` / `102,716` (**6.17×**) | `22,610` / `191,153` (**8.45×**) | `22,711` / `246,821` (**10.87×**) | `16,949` / `360,558` (**21.27×**) |
| `xmem_k6` | `8,927` / `35,273` (**3.95×**) | `15,913` / `98,164` (**6.17×**) | `19,461` / `179,539` (**9.23×**) | `18,634` / `231,763` (**12.44×**) | `15,570` / `345,163` (**22.17×**) |
| `sc_d3` (leaky) | `3,140` / `4,515` (**1.44×**) | `7,916` / `11,805` (**1.49×**) | `18,702` / `28,555` (**1.53×**) | `29,530` / `55,898` (**1.89×**) | `32,995` / `83,149` (**2.52×**) |
| `sc_d5` (leaky) | `806` / `795` (`0.99×`) | `1,829` / `1,498` (`0.82×`) | `3,114` / `2,522` (`0.81×`) | `4,601` / `3,713` (`0.81×`) | `4,219` / `4,558` (`1.08×`) |
| `sc_d7` (leaky) | `242` / `169` (`0.70×`) | `231` / `266` (`1.15×`) | `598` / `351` (`0.59×`) | `986` / `395` (`0.40×`) | — |
| `rand_n10` | `918` / `878` `[terms]` | `864` / `795` `[terms]` | `1,109` / `1,054` `[terms]` | — | — |
| `rand_n12` | `191` / `172` `[terms]` | `240` / `228` `[terms]` | `278` / `267` `[terms]` | — | — |
| `w2m_p3e-4` | `1,042` / `19,141` (**18.37×**) | `3,932` / `48,915` (**12.44×**) | `8,325` / `95,604` (**11.48×**) | `11,278` / `132,403` (**11.74×**) | `12,097` / `159,351` (**13.17×**) |
| `w2m_p1e-3` | `1,114` / `16,227` (**14.57×**) | `3,089` / `36,126` (**11.70×**) | `6,316` / `63,384` (**10.03×**) | `9,413` / `92,591` (**9.84×**) | `10,332` / `110,174` (**10.66×**) |
| `w2m_p3e-3` | `1,014` / `10,536` (**10.39×**) | `2,088` / `19,710` (**9.44×**) | `4,537` / `30,632` (**6.75×**) | `6,084` / `41,474` (**6.82×**) | `6,596` / `44,703` (**6.78×**) |
| `w2m_p1e-2` | `757` / `5,066` (**6.69×**) | `1,652` / `7,628` (**4.62×**) | `2,217` / `9,514` (**4.29×**) | `2,598` / `10,779` (**4.15×**) | `2,801` / `11,046` (**3.94×**) |
| `w2m_loss1e3` (`fast`) | `762` / `3,406` (**4.47×**) | `1,613` / `8,464` (**5.25×**) | `3,301` / `17,749` (**5.38×**) | `5,473` / `30,652` (**5.60×**) | `6,443` / `39,999` (**6.21×**) |

### Table 4 — Cross-Engine Identical-Shots Verification (`check_identical_shots.py`)

Same seed, `_engine="branches"` vs `_engine="terms", _lockstep=True`:

| Workload | Options | Shots Agreed | Record Bits Agreed | Mismatches |
|---|---|---:|---:|---:|
| Built-in suite (11 circuits: `xmem k=0..6`, `sc d=3,5,7`, `xmem d=7 118q`, `rand n=10`) | default, `fast_leakage`, early stop, cap=64 | `2,176 / 2,176` | `115,968 / 115,968` | `0` |
| `w2m_p1e3.stim` (`seed=101`, `102`) | full (`102,400`) + early stop (`16,384`) | `118,784 / 118,784` | `1,662,976 / 1,662,976` | `0` |
| `w2m_loss1e3.stim` (`seed=201..203`) | `fast_leakage` (`102,400`) + default (`16,384`) + `fast+es` (`16,384`) | `135,168 / 135,168` | `1,892,352 / 1,892,352` | `0` |
| **Total** | | **`256,128 / 256,128`** | **`3,671,296 / 3,671,296`** | **`0`** |

### Sanitizer Verification Recipe (V9)

```bash
# Run in a clean copy or remove cached .so/.build_id files first so CXX takes effect:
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
    src/stimside/simulator_magic_branch_leakage_test.py
```

## Related checks that are NOT here

The chi envelope (12 commuting T on 12 qubits -> chi = 4096; 8 qubits with k = 8 -> chi = 256) is
already asserted by
`simulator_magic_test.py::test_magic_chi_envelope_commuting_t_and_scaling_pattern`
(0.25 s, runs in the default suite).
