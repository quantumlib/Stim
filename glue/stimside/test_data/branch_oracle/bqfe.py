"""Phase-exact stabilizer state as a quadratic form expansion, on Python ints used as bit vectors.

Same representation and the same algorithms as qfe_ref.py (a verbatim copy of the recipe's phase_qfe_reference.py),
rewritten so that one update costs microseconds instead of a few hundred.

    |s> = 2^(-d/2) sum_{u in F_2^d} i^Q(u) |h + A u>,     Q(u) = sum_j ell_j u_j + 2 sum_{j<k} gam_jk u_j u_k   (mod 4)

h          int, bit q = qubit q
cols[j]    int, column j of A
ell[j]     int in Z_4
gam[j]     int, row j of gamma (bit k = gam_jk; symmetric; zero diagonal)
piv[j]     row index with A[piv[j], k] = delta_jk (principal rows)

Pauli labels: P = i^kappa X(x) Z(z) with x, z ints (Z acts first). Additions of bit vectors are modulo 2.
New here, not in qfe_ref: definite (eigenvalue test), generators, canon (canonical form for merging), overlap.
"""
import math

RT2 = math.sqrt(2.0)
IP = (1 + 0j, 1j, -1 + 0j, -1j)
IPC = (1 + 0j, -1j, -1 + 0j, 1j)


def pmul(a, b):
    """Label of the product a * b."""
    return (a[0] ^ b[0], a[1] ^ b[1], (a[2] + b[2] + 2 * (a[1] & b[0]).bit_count()) & 3)


def anti(a, b):
    """1 if the two Paulis anticommute."""
    return ((a[0] & b[1]) ^ (a[1] & b[0])).bit_count() & 1


def herm(x, z, negative=False):
    """Label of +-(tensor product of letters X, Y, Z) with X part x and Z part z."""
    return (x, z, ((x & z).bit_count() + (2 if negative else 0)) & 3)


def neg(a):
    return (a[0], a[1], (a[2] + 2) & 3)


class Q:
    __slots__ = ("n", "h", "cols", "ell", "gam", "piv")

    def __init__(s, n, h=0, cols=None, ell=None, gam=None, piv=None):
        s.n, s.h = n, h
        s.cols = [] if cols is None else cols
        s.ell = [] if ell is None else ell
        s.gam = [] if gam is None else gam
        s.piv = [] if piv is None else piv

    def copy(s):
        return Q(s.n, s.h, s.cols[:], s.ell[:], s.gam[:], s.piv[:])

    # ------------------------------------------------------------ column operations (the state does not change)
    def _col_add(s, a, b):
        """Column b += column a, with Q pulled back under the reindexing (qfe_ref._col_add)."""
        g = s.gam
        ga = g[a]
        s.cols[b] ^= s.cols[a]
        s.ell[b] = (s.ell[b] + s.ell[a] + 2 * ((ga >> b) & 1)) & 3
        m = ga & ~((1 << a) | (1 << b))
        if m:
            g[b] ^= m
            bb = 1 << b
            while m:
                lo = m & -m
                g[lo.bit_length() - 1] ^= bb
                m ^= lo
        if s.ell[a] & 1:
            g[a] ^= 1 << b
            g[b] ^= 1 << a

    def _make_principal(s, c, row):
        bit = 1 << row
        cols = s.cols
        for j in range(len(cols)):
            if j != c and cols[j] & bit:
                s._col_add(c, j)
        s.piv[c] = row

    def _delete(s, j):
        del s.cols[j], s.ell[j], s.piv[j], s.gam[j]
        lo = (1 << j) - 1
        s.gam = [(g & lo) | ((g >> (j + 1)) << j) for g in s.gam]

    def _restrict(s, lam, eps):
        """Condition on lam.u = eps and normalize (qfe_ref._restrict); returns the amplitude factor."""
        low = lam & -lam
        j = low.bit_length() - 1
        m = lam ^ low
        while m:
            lo = m & -m
            s._col_add(j, lo.bit_length() - 1)
            m ^= lo
        f = IP[(eps * s.ell[j]) & 3] / RT2
        if eps:
            s.h ^= s.cols[j]
            gj = s.gam[j]
            ell = s.ell
            while gj:
                lo = gj & -gj
                k = lo.bit_length() - 1
                ell[k] = (ell[k] + 2) & 3
                gj ^= lo
        s._delete(j)
        return f

    def _add_parity(s, alpha, const, r):
        delta = -alpha if const else alpha
        ell = s.ell
        m = r
        while m:
            lo = m & -m
            k = lo.bit_length() - 1
            ell[k] = (ell[k] + delta) & 3
            m ^= lo
        if alpha & 1:
            g = s.gam
            m = r
            while m:
                lo = m & -m
                g[lo.bit_length() - 1] ^= r ^ lo
                m ^= lo

    def _eliminate_zero(s, j):
        """Column j is zero: sum it out (qfe_ref._eliminate_zero); returns g with old = g * new."""
        c = s.ell[j]
        g = s.gam[j]
        lam = (g & ((1 << j) - 1)) | ((g >> (j + 1)) << j)
        s._delete(j)
        if c & 1:
            s._add_parity(-c, 0, lam)
            return (1 + IP[c]) / RT2
        if lam:
            return RT2 * s._restrict(lam, c >> 1)
        return RT2 if c == 0 else 0j

    # ------------------------------------------------------------ public updates
    def pauli(s, x, z, kappa=0):
        """Apply i^kappa X(x) Z(z); returns the scalar factor."""
        f = IP[(kappa + 2 * (z & s.h).bit_count()) & 3]
        if z:
            ell = s.ell
            for j, c in enumerate(s.cols):
                if (c & z).bit_count() & 1:
                    ell[j] = (ell[j] + 2) & 3
        s.h ^= x
        return f

    def qturn(s, x, z, kappa):
        """Apply exp(+i pi P/4) for the Hermitian P = i^kappa X(x) Z(z); returns the scalar factor."""
        cols = s.cols
        d0 = len(cols)
        t = 0
        if z:
            for j, c in enumerate(cols):
                if (c & z).bit_count() & 1:
                    t |= 1 << j
        sv = 0
        if x:
            for j, p in enumerate(s.piv):
                if (x >> p) & 1:
                    sv |= 1 << j
        cols.append(x)
        s.ell.append((kappa + 1 + 2 * (z & s.h).bit_count()) & 3)
        s.piv.append(-1)
        g = s.gam
        nb = 1 << d0
        m = t
        while m:
            lo = m & -m
            g[lo.bit_length() - 1] |= nb
            m ^= lo
        g.append(t)
        m = sv
        while m:
            lo = m & -m
            s._col_add(lo.bit_length() - 1, d0)
            m ^= lo
        col = cols[d0]
        if col:
            s._make_principal(d0, (col & -col).bit_length() - 1)
            return 1.0
        return s._eliminate_zero(d0)

    def zproject(s, z, sigma, m):
        """Project on (-1)^sigma Z(z) = (-1)^m; returns the amplitude factor (0: impossible, discard the object)."""
        lam = 0
        for j, c in enumerate(s.cols):
            if (c & z).bit_count() & 1:
                lam |= 1 << j
        eps = m ^ sigma ^ ((z & s.h).bit_count() & 1)
        if not lam:
            return 1.0 if eps == 0 else 0.0
        return s._restrict(lam, eps)

    def project(s, lab, m):
        """Project on the Hermitian Pauli lab = (-1)^m. Pi|old> = c|new>, |new> normalized; returns c.
        If c = 0 (impossible outcome) the object must be discarded."""
        x, z, k = lab
        if not x:
            return s.zproject(z, (k >> 1) & 1, m)
        p = x & -x
        f = s.qturn(x, z ^ p, k + 1)                   # Pi_P = R(-Q) Pi_{Z_p} R(Q), Q = i P Z_p
        g = s.zproject(p, 0, m)
        if g == 0:
            return 0.0
        return f * g * s.qturn(x, z ^ p, k + 3)

    # ------------------------------------------------------------ queries
    def qphase(s, v):
        """Q(v) mod 4."""
        e = 0
        ell, gam = s.ell, s.gam
        m = v
        while m:
            lo = m & -m
            j = lo.bit_length() - 1
            e += ell[j] + (gam[j] & v).bit_count()
            m ^= lo
        return e & 3

    def definite(s, lab):
        """+1 or -1 if the Hermitian Pauli lab has a definite value on the state, else 0.
        P|s> is the state with u -> u+v (x = A v) and phase i^(Q(v) + kappa + 2 z.h + 2 t.v + 2 (lambda(v) + t).u),
        t = A^T z, lambda(v)_j = (ell_j mod 2) v_j + (gam v)_j. Definite iff x = A v and lambda(v) = t."""
        x, z, k = lab
        v = 0
        if x:
            av = 0
            cols = s.cols
            for j, p in enumerate(s.piv):
                if (x >> p) & 1:
                    v |= 1 << j
                    av ^= cols[j]
            if av != x:
                return 0
        e = k + 2 * (z & s.h).bit_count()
        ell, gam = s.ell, s.gam
        for j, c in enumerate(s.cols):
            tj = (c & z).bit_count() & 1
            vj = (v >> j) & 1
            gv = (gam[j] & v).bit_count()
            if (tj ^ gv ^ (ell[j] & vj)) & 1:
                return 0
            if vj:
                e += ell[j] + gv + 2 * tj
        return 1 if (e & 3) == 0 else -1

    def generators(s):
        """n Hermitian Pauli labels with eigenvalue +1 that generate the stabilizer group."""
        n, cols, piv, ell, gam, h = s.n, s.cols, s.piv, s.ell, s.gam, s.h
        out = []
        pm = 0
        for p in piv:
            pm |= 1 << p
        for r in range(n):                                  # Z(b), A^T b = 0
            if (pm >> r) & 1:
                continue
            b = 1 << r
            for j, c in enumerate(cols):
                if (c >> r) & 1:
                    b |= 1 << piv[j]
            out.append((0, b, 2 * ((b & h).bit_count() & 1)))
        for j, c in enumerate(cols):                        # X(A_j) Z(c_j), A^T c_j = lambda(e_j)
            cz = 0
            for k, p in enumerate(piv):
                bit = (gam[k] >> j) & 1
                if k == j:
                    bit ^= ell[j] & 1
                if bit:
                    cz |= 1 << p
            out.append((c, cz, (-(ell[j] + 2 * (cz & h).bit_count() + 2 * (ell[j] & 1))) & 3))
        return out

    def _permute(s, order):
        inv = [0] * len(order)
        for k, o in enumerate(order):
            inv[o] = k
        s.cols = [s.cols[o] for o in order]
        s.ell = [s.ell[o] for o in order]
        ng = []
        for o in order:
            g, out = s.gam[o], 0
            while g:
                lo = g & -g
                out |= 1 << inv[lo.bit_length() - 1]
                g ^= lo
            ng.append(out)
        s.gam = ng

    def canon(s):
        """Bring the representation to its canonical form (reduced column echelon A with pivots at the lowest rows,
        columns sorted by pivot, h zero on the pivot rows). Returns f with old state = f * new state.
        Two states equal up to a phase have equal key() after canon(); two equal states have equal key() and are
        then identical, phase included (the form has no free constant)."""
        cols = s.cols
        d = len(cols)
        piv = s.piv
        reduced = d == 0 or all(piv[j] < piv[j + 1] for j in range(d - 1))
        if reduced and d:
            pm = 0
            for p in piv:
                pm |= 1 << p
            reduced = all((cols[j] & pm) == (1 << piv[j]) and not (cols[j] & ((1 << piv[j]) - 1)) for j in range(d))
        if not reduced:
            free = list(range(d))
            newpiv = [-1] * d
            for r in range(s.n):
                bit = 1 << r
                jj = -1
                for j in free:
                    if cols[j] & bit:
                        jj = j
                        break
                if jj < 0:
                    continue
                free.remove(jj)
                newpiv[jj] = r
                for k in range(d):
                    if k != jj and cols[k] & bit:
                        s._col_add(jj, k)
                if not free:
                    break
            order = sorted(range(d), key=newpiv.__getitem__)
            if order != list(range(d)):
                s._permute(order)
            s.piv = sorted(newpiv)
        v = 0
        h = s.h
        for j, p in enumerate(s.piv):
            if (h >> p) & 1:
                v |= 1 << j
        if not v:
            return 1.0
        e = s.qphase(v)                                     # u -> u + v: Q'(u) = Q(u) + 2 lambda(v).u, old = i^Q(v) new
        ell, gam, cols = s.ell, s.gam, s.cols
        av = 0
        for j in range(len(cols)):
            if (v >> j) & 1:
                av ^= cols[j]
            if (((gam[j] & v).bit_count()) ^ (ell[j] & (v >> j) & 1)) & 1:
                ell[j] = (ell[j] + 2) & 3
        s.h = h ^ av
        return IP[e]

    def key(s):
        return (s.h, tuple(s.cols), tuple(s.ell), tuple(s.gam))

    def check(s):
        d = len(s.cols)
        assert len(s.ell) == len(s.gam) == len(s.piv) == d
        assert len(set(s.piv)) == d and s.h >> s.n == 0
        for j in range(d):
            assert s.cols[j] >> s.n == 0 and 0 <= s.ell[j] < 4
            assert not (s.gam[j] >> j) & 1 and s.gam[j] >> d == 0
            for k in range(d):
                assert ((s.cols[k] >> s.piv[j]) & 1) == (1 if j == k else 0)
                assert ((s.gam[j] >> k) & 1) == ((s.gam[k] >> j) & 1)

    def dense(s):
        """State vector as a (2,)*n array with axis q = qubit q (tests only)."""
        import numpy as np
        n, d = s.n, len(s.cols)
        out = np.zeros(1 << n, complex)
        amp = 2.0 ** (-d / 2)
        for u in range(1 << d):
            x = s.h
            m = u
            while m:
                lo = m & -m
                x ^= s.cols[lo.bit_length() - 1]
                m ^= lo
            idx = int(format(x, f"0{n}b")[::-1], 2)
            out[idx] = IP[s.qphase(u)] * amp
        return out.reshape((2,) * n)


def same_phase(a, b):
    """<a|b> for two states that are equal up to a phase."""
    dlt = a.h ^ b.h
    v = 0
    av = 0
    for j, p in enumerate(a.piv):
        if (dlt >> p) & 1:
            v |= 1 << j
            av ^= a.cols[j]
    assert av == dlt and len(a.cols) == len(b.cols), "states differ"
    return IPC[a.qphase(v)]


def overlap(a, b):
    """<a|b>: project a copy of b on the generators of a that have no definite value on it."""
    c, f = None, 1.0
    for g in a.generators():
        ev = (c or b).definite(g)
        if ev < 0:
            return 0j
        if ev == 0:
            if c is None:
                c = b.copy()
            f *= c.project(g, 0)
            if f == 0:
                return 0j
    return f * same_phase(a, c or b)
