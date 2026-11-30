"""Trimmed test-data oracle: moving-frame stabilizer-branch engine on bqfe states.

Vendored from the Python prototype strictly as differential test data (excluded from wheels).
"""
import cmath
import collections
import itertools
import math

import numpy as np
import stim

from bqfe import Q, anti, neg, overlap, pmul


def pauli(n, d):
    p = stim.PauliString(n)
    for q, l in d.items():
        p[q] = l
    return p


def apply_letters(v, lets):
    """Apply Hermitian Pauli letters; lets = [(axis, xbit, zbit)]."""
    out = v
    for j, x, z in lets:
        if x:
            out = np.flip(out, axis=j)
        if z:
            sh = [1] * out.ndim
            sh[j] = 2
            out = out * np.array([-1j, 1j] if x else [1.0, -1.0]).reshape(sh)
    return out


def _is_clifford_sparse(O):
    if not O:
        return True
    if len(O) < 15:
        return False
    odd = set()
    for x in O:
        bits = [j for j in range(x.bit_length()) if x >> j & 1]
        for k in (1, 2, 3):
            for sub in itertools.combinations(bits, k):
                odd ^= {sub}
    return not odd


def quotient(O, lam):
    low = lam & -lam
    out = set()
    for x in O:
        if x & low:
            x ^= lam
        if x:
            out ^= {x}
    return out

_MASKS, _SPLIT = {}, {}


def _masks(r):
    """Bit masks on 2^r indices: M[j] = indices with bit j clear; W = indices of weight 1, 2 or 3."""
    m = _MASKS.get(r)
    if m is None:
        full = (1 << (1 << r)) - 1
        M = [full // ((1 << (2 << j)) - 1) * ((1 << (1 << j)) - 1) for j in range(r)]
        W = 0
        for k in (1, 2, 3):
            for sub in itertools.combinations(range(r), k):
                W |= 1 << sum(1 << j for j in sub)
        m = _MASKS[r] = (M, W)
    return m


def is_clifford(O):
    """Same answer as wbranch.is_clifford: every monomial of degree 1..3 has an even number of supersets in O. Computed
    with a superset-sum transform on a 2^r-bit integer instead of a loop over all small subsets of every element."""
    if not O:
        return True
    if len(O) < 15:
        return False
    r = max(O).bit_length()
    if r > 20:
        return _is_clifford_sparse(O)
    M, W = _masks(r)
    F = 0
    for x in O:
        F |= 1 << x
    for j in range(r):
        F ^= (F >> (1 << j)) & M[j]
    return not (F & W)


def _chain(O, depth):
    if is_clifford(O):
        return []
    if depth == 0:
        return None
    x0 = min(O)
    for lam in [x0] + [x0 ^ y for y in sorted(O) if y != x0]:    # x0 must vanish or pair up with some y
        r = _chain(quotient(O, lam), depth - 1)
        if r is not None:
            return [lam] + r
    return None


def choose_split(O, maxdepth=5):
    """wbranch.choose_split with the fast test, memoized by O."""
    key = frozenset(O)
    res = _SPLIT.get(key)
    if res is None:
        for d in range(1, maxdepth + 1):
            r = _chain(O, d)
            if r is not None:
                res = (r[0], d)
                break
        else:
            res = (min(O), 0)
        _SPLIT[key] = res
    return res

W8 = cmath.exp(1j * math.pi / 4)
W8P = [W8 ** k for k in range(8)]
RT2 = math.sqrt(2.0)
TINY = 1e-13
CLIFF1 = ("H", "S", "S_DAG", "X", "Y", "Z")
GINV = {"H": "H", "S": "S_DAG", "S_DAG": "S", "X": "X", "Y": "Y", "Z": "Z", "CX": "CX", "CZ": "CZ"}
TAB = {g: stim.Tableau.from_named_gate(g) for g in GINV}


def lab(ps):
    """Hermitian stim.PauliString -> label (x, z, kappa)."""
    xs, zs = ps.to_numpy()
    x = int.from_bytes(np.packbits(xs, bitorder="little").tobytes(), "little")
    z = int.from_bytes(np.packbits(zs, bitorder="little").tobytes(), "little")
    s = ps.sign
    assert s == 1 or s == -1, "Hermitian Pauli expected"
    return (x, z, ((x & z).bit_count() + (0 if s == 1 else 2)) & 3)


def norm_lab(l):
    """Label with sign + and whether it was negated."""
    x, z, k = l
    if ((k - (x & z).bit_count()) & 3) == 2:
        return (x, z, (k + 2) & 3), True
    return l, False


def frame_lab(x, z):
    return (x, z, (x & z).bit_count() & 3)


# ---------------------------------------------------------------------------------------------- shared frame
class Frame:
    """Everything the moving frame needs, computed once per circuit."""

    def __init__(s, n, ops):
        s.n, s.ops = n, list(ops)
        V = stim.Tableau(n)
        s.axes, s.skip, s.meas, s.corr, s.single = {}, {}, {}, {}, {}
        s.Vafter = []                                       # V_{t+1}, to pull back faults that follow op t
        P = lambda d: pauli(n, d)
        for t, op in enumerate(s.ops):
            k = op[0]
            if k in ("T", "T_DAG"):
                s.axes[t] = [(lab(V(P({op[1]: "Z"}))), 1 if k == "T" else -1)]
            elif k == "CCZ":
                a, b, c = op[1:]
                terms = (((a,), 1), ((b,), 1), ((c,), 1), ((a, b), -1), ((a, c), -1), ((b, c), -1), ((a, b, c), 1))
                s.axes[t] = [(lab(V(P({x: "Z" for x in sub}))), e) for sub, e in terms]
            elif k in ("CX", "CZ"):
                A = P({op[1]: "Z"})
                B = P({op[2]: "Z" if k == "CZ" else "X"})
                s.skip[t] = (W8, [neg(lab(V(A))), neg(lab(V(B))), lab(V(A * B))])   # omega R(-A) R(-B) R(AB)
            elif k == "M":
                assert op[2] == "Z"
                s.meas[t] = lab(V(P({op[1]: "Z"})))
            elif k == "CORR":
                s.corr[t] = (lab(V(P({op[1]: "X"}))), lab(V(P({op[1]: "Z"}))))
            if k in GINV:
                V.prepend(TAB[GINV[k]], list(op[1:]))
            s.Vafter.append(V.copy())

    def pull_after(s, t, E):
        """Label of V_{t+1}(E) for a physical Pauli E (stim.PauliString) applied after op t."""
        return lab(s.Vafter[t](E))


# ---------------------------------------------------------------------------------------------- engine
class Cache:
    def __init__(s):
        s.flush, s.proj, s.ov = {}, {}, {}
        s.hit, s.miss = collections.Counter(), collections.Counter()


def _spow(q, B, k):
    """S_B^k on q (phase i^k on the -1 eigenspace of the Hermitian label B); returns the scalar."""
    k &= 3
    if k == 0:
        return 1.0
    if k == 1:
        return W8 * q.qturn(*neg(B))
    if k == 2:
        return q.pauli(*B)
    return W8P[7] * q.qturn(*B)


class MF:
    __slots__ = ("n", "b", "pend", "pk", "cache", "kmax", "cnt")

    def __init__(s, n, branches, pend, cache):
        s.n, s.b, s.pend, s.pk, s.cache = n, branches, pend, None, cache
        s.kmax = len(branches)
        s.cnt = collections.Counter()

    @classmethod
    def from_snapshot(cls, n, snap, cache):
        return cls(n, [[w, q.copy()] for w, q in snap[0]], [[l, e] for l, e in snap[1]], cache)

    def snapshot(s):
        return (tuple((w, q.copy()) for w, q in s.b), tuple((it[0], it[1]) for it in s.pend))

    def _scale(s, f):
        for br in s.b:
            br[0] *= f

    # ---- Paulis, rotations, skipped gates
    def pauli(s, E):
        x, z, k = E
        for br in s.b:
            q = br[1]
            f = q.pauli(x, z, k)
            br[0] *= f * q.canon()
        if s.pend:
            ph = 0
            for it in s.pend:
                if anti(it[0], E):
                    ph += it[1]
                    it[1] = (-it[1]) & 7
            if ph & 7:
                s._scale(W8P[ph & 7])
            s.pk = None

    def rotate(s, axes):
        new, ph = [], 0
        for l, e in axes:
            l, ng = norm_lab(l)
            if ng:                                          # D(-P, e) = omega^e D(P, -e)
                ph += e
                e = -e
            new.append((l, e & 7))
        if ph & 7:
            s._scale(W8P[ph & 7])
        if s.pend and any(anti(l, it[0]) for l, _ in new for it in s.pend):
            s.cnt["flush_at_rotation"] += 1
            s.flush()
        for l, e in new:
            for it in s.pend:
                if it[0][0] == l[0] and it[0][1] == l[1]:
                    it[1] = (it[1] + e) & 7
                    break
            else:
                s.pend.append([l, e])
        s.pend = [it for it in s.pend if it[1]]
        s.pk = None

    def skip_clifford(s, sk):
        scal, labs = sk
        for br in s.b:
            q = br[1]
            f = scal
            for l in labs:
                f *= q.qturn(*l)
            br[0] *= f * q.canon()
        if s.pend:
            ph = 0
            for it in s.pend:
                P = it[0]
                for l in labs:                              # R(A) P R(A)^dag = i A P when A, P anticommute
                    if anti(l, P):
                        P = pmul(l, P)
                        P = (P[0], P[1], (P[2] + 1) & 3)
                P, ng = norm_lab(P)
                if ng:
                    ph += it[1]
                    it[1] = (-it[1]) & 7
                it[0] = P
            if ph & 7:
                s._scale(W8P[ph & 7])
            s.pk = None

    # ---- resolve
    def flush(s):
        if not s.pend:
            return
        pend = s.pend
        pk = s.pk or tuple((l[0], l[1], l[2], e) for l, e in pend)
        s.pend, s.pk = [], None
        s.cnt["flush"] += 1
        C = s.cache
        out = []
        for w, q in s.b:
            key = (q.key(), pk)
            res = C.flush.get(key)
            if res is None:
                C.miss["flush"] += 1
                res = s._flush_one(q, pend, pk)
                C.flush[key] = res
            else:
                C.hit["flush"] += 1
            for f, qo in res:
                out.append([w * f, qo.copy()])
        s.kmax = max(s.kmax, len(out))
        s.b = s._merge(out)

    def _flush_one(s, q, pend, pk):
        n = s.n
        GX, GZ = [0] * n, [0] * n
        for i, (gx, gz, _) in enumerate(q.generators()):
            bit = 1 << i
            m = gx
            while m:
                lo = m & -m
                GX[lo.bit_length() - 1] |= bit
                m ^= lo
            m = gz
            while m:
                lo = m & -m
                GZ[lo.bit_length() - 1] |= bit
                m ^= lo
        basis, indef, coef, const = {}, [], {}, 0
        nb = 1 << n
        for P, e in pend:
            x, z, _ = P
            pat = 0
            m = x
            while m:
                lo = m & -m
                pat ^= GZ[lo.bit_length() - 1]
                m ^= lo
            m = z
            while m:
                lo = m & -m
                pat ^= GX[lo.bit_length() - 1]
                m ^= lo
            v = pat | (x << n) | (z << (2 * n))
            R, xx, kap = P, 0, 0
            while v:
                hit = basis.get(v & -v)
                if hit is None:
                    break
                v ^= hit[0]
                R = pmul(R, hit[1])
                if hit[2] < 0:
                    kap ^= hit[3]
                else:
                    xx ^= 1 << hit[2]
            if v:
                low = v & -v
                if low < nb:                                # no definite value on this branch: a new variable
                    basis[low] = (v, R, len(indef), 0)
                    xx ^= 1 << len(indef)
                    indef.append(R)
                else:                                       # commutes with every generator: +-R stabilizes the branch
                    ev = q.definite(R)
                    assert ev != 0
                    val = 1 if ev < 0 else 0
                    basis[low] = (v, R, -1, val)
                    kap ^= val
            else:
                assert R[0] == 0 and R[1] == 0 and not (R[2] & 1)
                kap ^= (R[2] >> 1) & 1
            const += e * kap
            if xx:
                coef[xx] = (coef.get(xx, 0) + e * (1 - 2 * kap)) % 8
        O = {xv for xv, c in coef.items() if c & 1}
        if not is_clifford(O):
            lam, _ = choose_split(O)
            A = None
            for j in range(len(indef)):
                if lam >> j & 1:
                    A = indef[j] if A is None else pmul(A, indef[j])
            res = []
            for mm in (0, 1):
                qc = q.copy()
                f = qc.project(A, mm)
                assert abs(abs(f) * RT2 - 1) < 1e-9, f
                f *= qc.canon()
                key = (qc.key(), pk)                        # children of different parents can coincide: share them
                sub = s.cache.flush.get(key)
                if sub is None:
                    s.cache.miss["flush"] += 1
                    sub = s.cache.flush[key] = s._flush_one(qc, pend, pk)
                else:
                    s.cache.hit["flush"] += 1
                for f2, q2 in sub:
                    res.append((f * f2, q2))
            return res
        r = len(indef)
        mu1, mu2 = [0] * r, {}
        for xv, c in coef.items():
            bits = [j for j in range(r) if xv >> j & 1]
            for j in bits:
                mu1[j] = (mu1[j] + c) % 8
            for ij in itertools.combinations(bits, 2):
                mu2[ij] = (mu2.get(ij, 0) - 2 * c) % 8
        q = q.copy()
        f = W8P[const % 8]
        for j in range(r):
            assert mu1[j] % 2 == 0
            f *= _spow(q, indef[j], mu1[j] // 2)
        for (i, j), c in mu2.items():
            assert c % 4 == 0
            if c:                                           # (-1)^(a_i a_j) = S_i S_j S_ij^dag
                f *= _spow(q, indef[i], 1) * _spow(q, indef[j], 1) * _spow(q, pmul(indef[i], indef[j]), 3)
        f *= q.canon()
        return [(f, q)]

    # ---- merging, overlaps
    @staticmethod
    def _merge(lst):
        groups = {}
        for w, q in lst:
            if abs(w) < TINY:
                continue
            k = q.key()
            g = groups.get(k)
            if g is None:
                groups[k] = [w, q]
            else:
                g[0] += w
        return [g for g in groups.values() if abs(g[0]) > TINY]

    def _ov(s, a, b):
        if a.cols == b.cols and a.h != b.h:                 # same direction space, different coset: disjoint supports
            return 0j
        key = (a.key(), b.key())
        C = s.cache
        v = C.ov.get(key)
        if v is None:
            C.miss["ov"] += 1
            v = overlap(a, b)
            C.ov[key] = v
        else:
            C.hit["ov"] += 1
        return v

    def _norm2(s, lst):
        tot = sum(abs(w) ** 2 for w, _ in lst)
        for i in range(len(lst)):
            wi, qi = lst[i]
            for j in range(i + 1, len(lst)):
                ov = s._ov(qi, lst[j][1])
                if ov != 0:
                    tot += 2 * (wi.conjugate() * lst[j][0] * ov).real
        return float(tot)

    def norm2(s):
        return s._norm2(s.b)

    def _proj(s, q, M, m):
        key = (q.key(), M, m)
        C = s.cache
        r = C.proj.get(key)
        if r is None:
            C.miss["proj"] += 1
            q2 = q.copy()
            f = q2.project(M, m)
            r = (0.0, None) if f == 0 else (f * q2.canon(), q2)
            C.proj[key] = r
        else:
            C.hit["proj"] += 1
        return r[0], (None if r[1] is None else r[1].copy())

    # ---- measurement
    def measure(s, M, rng=None, force=None):
        """Measure the Hermitian label M. Returns (outcome, probability of that outcome)."""
        if s.pend and any(anti(it[0], M) for it in s.pend):
            s.cnt["flush_at_measure"] += 1
            s.flush()
        ex = [q.definite(M) for _, q in s.b]
        if 0 not in ex and min(ex) == max(ex):
            m = int(ex[0] < 0)
            s.cnt["meas_same"] += 1
            return (m, 1.0) if force is None or force == m else (int(force), 0.0)

        def side(m):
            out = []
            for (w, q), ev in zip(s.b, ex):
                if ev == 0:
                    f, q2 = s._proj(q, M, m)
                    if q2 is not None:
                        out.append([w * f, q2])
                elif (ev == 1) == (m == 0):
                    out.append([w, q])
            return s._merge(out)

        s.cnt["meas_norm"] += 1
        if force is None:
            new = side(0)
            p = s._norm2(new)
            m = int(rng.random() >= p)
            if m:
                new = side(1)
                p1 = s._norm2(new)
                assert abs(p + p1 - 1) < 1e-8, (p, p1)
                p = p1
        else:
            m = int(force)
            new = side(m)
            p = s._norm2(new)
        if p < 1e-13:
            return m, 0.0
        r = 1 / math.sqrt(p)
        for br in new:
            br[0] *= r
        s.b = new
        s.kmax = max(s.kmax, len(new))
        return m, p

    # ---- small-n readout
    def dense(s):
        """D~ sum_b w_b |Q_b>, axis q = qubit q (moving-frame coordinates; tests only)."""
        n = s.n
        v = sum(w * q.dense() for w, q in s.b)
        for (x, z, k), e in s.pend:
            Pv = (1j ** (k - (x & z).bit_count())) * apply_letters(
                v, [(j, (x >> j) & 1, (z >> j) & 1) for j in range(n) if (x >> j) & 1 or (z >> j) & 1])
            v = (1 + W8P[e]) / 2 * v + (1 - W8P[e]) / 2 * Pv
        return v


# ---------------------------------------------------------------------------------------------- reference and one-shot driver
def build_reference(frame, cache=None):
    """Run the noiseless circuit once. snaps[t] = engine state before op t (snaps[len(ops)] after the last op)."""
    n, ops = frame.n, frame.ops
    cache = cache or Cache()
    eng = MF(n, [[1 + 0j, Q(n)]], [], cache)
    snaps = []
    for t, op in enumerate(ops):
        snaps.append(eng.snapshot())
        k = op[0]
        if k in ("T", "T_DAG", "CCZ"):
            eng.rotate(frame.axes[t])
        elif k == "M":
            m, p = eng.measure(frame.meas[t], force=0)
            assert abs(p - 1) < 1e-9, ("the reference measurement is not deterministic", t, p)
    snaps.append(eng.snapshot())
    return snaps, eng
