"""Trimmed test-data oracle: batched stabilizer-branch state machine (`Machine`).

Vendored from the Python prototype (`bhs.Hybrid` setup/sampling + `bsm.Machine`) strictly as
differential test data (excluded from wheels).
"""
import collections
import math
import time

import numpy as np

import bqfe
import mfe
from mfe import pauli

U64 = np.uint64
ONE = U64(1)
TINYP = 1e-12
KIND_P, KIND_L, KIND_F = 0, 1, 2
OPT = {"d1": "1", "idle": "1", "d2": "2", "d3": "3", "x": "X", "flip": "F", "loss": "L"}
ROT = ("T", "T_DAG", "CCZ")


def kinds_probs(p, pidle, ploss):
    return {"d1": p, "d2": p, "d3": p, "x": p, "flip": p, "idle": pidle, "loss": ploss}


class Hybrid:
    def __init__(s, n, ops, sites, probs_of_kind):
        assert n <= 64
        s.n, s.ops, s.sites = n, list(ops), sites
        s.frame = mfe.Frame(n, ops)
        s.cache = mfe.Cache()
        s.snaps, ref = mfe.build_reference(s.frame, s.cache)
        s.T = len(ops)
        s.mops = [t for t, op in enumerate(ops) if op[0] == "M"]
        s.midx = {t: j for j, t in enumerate(s.mops)}
        s.nM = len(s.mops)
        # per-op data for the frame stage
        s.axes_xz = {t: [(U64(l[0]), U64(l[1])) for l, _ in ax] for t, ax in s.frame.axes.items()}
        s.meas_xz = {t: (U64(l[0]), U64(l[1])) for t, l in s.frame.meas.items()}
        s.corr_xz = {t: (U64(l[0][0]), U64(l[0][1])) for t, l in s.frame.corr.items()}
        # per-site fault tables: option offset, option count, kind, label, qubit or measurement index
        s.site_op = np.array([t for t, _, _ in sites], dtype=np.int64)
        s.site_p = np.array([probs_of_kind[k] for _, k, _ in sites])
        offs, cnt, kind, lx, lz, lab, aux = [], [], [], [], [], [], []
        for t, k, qs in sites:
            offs.append(len(kind))
            if OPT[k] in "123":
                m = int(OPT[k])
                combos = [c for c in np.ndindex(*(4,) * m) if any(c)]
                for c in combos:
                    E = pauli(n, {q: "IXYZ"[l] for q, l in zip(qs, c) if l})
                    L = s.frame.pull_after(t, E)
                    kind.append(KIND_P), lx.append(L[0]), lz.append(L[1]), lab.append(L), aux.append(-1)
                cnt.append(len(combos))
            elif OPT[k] == "X":
                L = s.frame.pull_after(t, pauli(n, {qs[0]: "X"}))
                kind.append(KIND_P), lx.append(L[0]), lz.append(L[1]), lab.append(L), aux.append(-1)
                cnt.append(1)
            elif OPT[k] == "F":
                kind.append(KIND_F), lx.append(0), lz.append(0), lab.append(None), aux.append(s.midx[t])
                cnt.append(1)
            else:
                kind.append(KIND_L), lx.append(0), lz.append(0), lab.append(None), aux.append(qs[0])
                cnt.append(1)
        s.opt_off, s.opt_cnt = np.array(offs), np.array(cnt)
        s.opt_kind, s.opt_aux = np.array(kind), np.array(aux)
        s.opt_lx, s.opt_lz = np.array(lx, dtype=U64), np.array(lz, dtype=U64)
        s.opt_lab = lab
        groups = collections.defaultdict(list)
        for i, p in enumerate(s.site_p):
            if p > 0:
                groups[float(p)].append(i)
        s.groups = [(p, np.array(ix)) for p, ix in groups.items()]
        s.cnt = collections.Counter()

    # ------------------------------------------------------------------ 1. sampling
    def sample(s, N, rng):
        shots, sites = [], []
        for p, ix in s.groups:
            M = len(ix) * N
            est = int(M * p + 8 * math.sqrt(M * p) + 16)
            pos = np.cumsum(rng.geometric(p, size=est)) - 1
            while pos[-1] < M - 1:
                more = np.cumsum(rng.geometric(p, size=est)) + pos[-1]
                pos = np.concatenate([pos, more])
            pos = pos[pos < M]
            sites.append(ix[pos // N])
            shots.append(pos % N)
        site = np.concatenate(sites) if sites else np.zeros(0, np.int64)
        shot = np.concatenate(shots) if shots else np.zeros(0, np.int64)
        opt = s.opt_off[site] + (rng.random(len(site)) * s.opt_cnt[site]).astype(np.int64)
        return shot, site, opt


class Machine(Hybrid):
    def __init__(s, n, ops, sites, probs_of_kind, max_nodes=300000):
        super().__init__(n, ops, sites, probs_of_kind)          # sampling tables, frame, reference snapshots
        fr = s.frame
        s.max_nodes = max_nodes
        s.opmask, gens, s.masks = {}, {}, {}
        for t, op in enumerate(s.ops):
            k = op[0]
            if k in ("CX", "CZ", "CCZ"):
                m = 0
                for q in op[1:]:
                    m |= 1 << q
                s.opmask[t] = U64(m)
            if k in ("T", "T_DAG"):
                gens[t], s.masks[t] = [fr.axes[t][0][0]], (1,)
            elif k == "CCZ":                                    # axes: a, b, c, ab, ac, bc, abc
                gens[t], s.masks[t] = [fr.axes[t][i][0] for i in range(3)], (1, 2, 4, 3, 5, 6, 7)
            elif k in ("CX", "CZ"):                             # labels: -A, -B, AB
                gens[t], s.masks[t] = list(fr.skip[t][1][:2]), (1, 2, 3)
        s.gen_xz = {t: [(U64(l[0]), U64(l[1])) for l in g] for t, g in gens.items()}
        s.reset_memo()

    # ------------------------------------------------------------------ the shared store of exact states
    def reset_memo(s):
        s.cache = mfe.Cache()
        s.nodes = [mfe.MF(s.n, [[1 + 0j, bqfe.Q(s.n)]], [], s.cache)]
        s.trans, s.mtab = {}, {}
        s.ref_end = None

    def _copy(s, nid):
        e = s.nodes[nid]
        return mfe.MF(s.n, [[w, q.copy()] for w, q in e.b], [[l, x] for l, x in e.pend], s.cache)

    def _new(s, eng):
        s.nodes.append(eng)
        return len(s.nodes) - 1

    def _flip(s, t, labs, sb):
        return [bqfe.neg(l) if (m & sb).bit_count() & 1 else l for l, m in zip(labs, s.masks[t])]

    def _rot(s, nid, t, sb):
        key = (nid, t, sb)
        c = s.trans.get(key)
        if c is None:
            s.cnt["new_rot"] += 1
            eng = s._copy(nid)
            ax = s.frame.axes[t]
            eng.rotate(list(zip(s._flip(t, [l for l, _ in ax], sb), [e for _, e in ax])))
            c = s.trans[key] = s._new(eng)
        return c

    def _skip(s, nid, t, sb):
        key = (nid, t, sb)
        c = s.trans.get(key)
        if c is None:
            s.cnt["new_skip"] += 1
            eng = s._copy(nid)
            scal, labs = s.frame.skip[t]
            eng.skip_clifford((scal, s._flip(t, labs, sb)))
            c = s.trans[key] = s._new(eng)
        return c

    def _meas(s, nid, t):
        """(p0, child if m' = 0, child if m' = 1) for the inner measurement of op t; -1 for an impossible child."""
        key = (nid, t)
        r = s.mtab.get(key)
        if r is None:
            s.cnt["new_meas"] += 1
            M = s.frame.meas[t]
            e0 = s._copy(nid)
            _, p0 = e0.measure(M, force=0)
            if p0 >= 1 - TINYP:
                r = (1.0, s._new(e0), -1)
            else:
                e1 = s._copy(nid)
                _, p1 = e1.measure(M, force=1)
                assert abs(p0 + p1 - 1) < 1e-8, (p0, p1)
                r = (0.0, -1, s._new(e1)) if p0 <= TINYP else (p0, s._new(e0), s._new(e1))
            s.mtab[key] = r
        return r

    def _reference_end(s):
        """Node of the noiseless shot after the last op (sign bits 0, inner outcomes 0)."""
        nid = 0
        for t, op in enumerate(s.ops):
            if op[0] in ROT:
                nid = s._rot(nid, t, 0)
            elif op[0] == "M":
                p0, c0, _ = s._meas(nid, t)
                assert p0 == 1.0
                nid = c0
        return nid

    # ------------------------------------------------------------------ one batch
    def _signs(s, t, fx, fz):
        sb = None
        for i, (gx, gz) in enumerate(s.gen_xz[t]):
            b = (np.bitwise_count((fx & gz) ^ (fz & gx)) & 1).astype(np.int64)
            sb = b if sb is None else sb | (b << i)
        return sb

    @staticmethod
    def _map(keys, t, fn):
        uk, inv = np.unique(keys, return_inverse=True)
        new = np.array([fn(int(k) >> 3, t, int(k) & 7) for k in uk], np.int64)
        return new[inv]

    def run_batch(s, N, rng, times=None, probs=False):
        if len(s.nodes) > s.max_nodes:
            s.reset_memo()
            s.cnt["memo_resets"] += 1
        if s.ref_end is None:
            s.ref_end = s._reference_end()
        t0 = time.perf_counter()
        shot, site, opt = s.sample(N, rng)
        t1 = time.perf_counter()
        faulty = np.unique(shot)
        Nf = len(faulty)
        loc = np.searchsorted(faulty, shot)
        hop = s.site_op[site]
        order = np.argsort(hop, kind="stable")
        bnd = np.searchsorted(hop[order], np.arange(s.T + 1))
        kind, lxs, lzs, aux = s.opt_kind[opt], s.opt_lx[opt], s.opt_lz[opt], s.opt_aux[opt]
        fx, fz = np.zeros(Nf, U64), np.zeros(Nf, U64)
        last, lost = np.zeros(Nf, U64), np.zeros(Nf, U64)
        node = np.zeros(Nf, np.int64)
        rec = np.zeros((Nf, s.nM), np.uint8)
        flip = np.zeros((Nf, s.nM), np.uint8)
        herald = np.zeros((Nf, s.nM), np.uint8)
        ptrue = np.ones((Nf, s.nM)) if probs else None
        for t in range(s.T):
            op = s.ops[t]
            k = op[0]
            skip = None
            if k in ROT:
                if k == "CCZ":
                    skip = (lost & s.opmask[t]) != 0
                    if not skip.any():
                        skip = None
                if skip is None:
                    node = s._map(node * 8 + s._signs(t, fx, fz), t, s._rot)
                else:
                    sel = ~skip
                    node[sel] = s._map(node[sel] * 8 + s._signs(t, fx[sel], fz[sel]), t, s._rot)
            elif k in ("CX", "CZ"):
                skip = (lost & s.opmask[t]) != 0
                if skip.any():
                    node[skip] = s._map(node[skip] * 8 + s._signs(t, fx[skip], fz[skip]), t, s._skip)
                else:
                    skip = None
            elif k == "M":
                un, inv = np.unique(node, return_inverse=True)
                tab = [s._meas(int(u), t) for u in un]
                p0 = np.array([r[0] for r in tab])[inv]
                c0 = np.array([r[1] for r in tab], np.int64)[inv]
                c1 = np.array([r[2] for r in tab], np.int64)[inv]
                mi = rng.random(Nf) >= p0
                node = np.where(mi, c1, c0)
                mx, mz = s.meas_xz[t]
                m = (mi ^ (np.bitwise_count((fx & mz) ^ (fz & mx)) & 1).astype(bool)).astype(np.uint8)
                j = s.midx[t]
                q = U64(op[1])
                rec[:, j] = m
                herald[:, j] = ((lost >> q) & ONE).astype(np.uint8)
                last = (last & ~(ONE << q)) | (m.astype(U64) << q)
                if probs:
                    ptrue[:, j] = np.where(mi, 1 - p0, p0)
            elif k == "CORR":
                q = U64(op[1])
                sel = ((last >> q) & ONE).astype(bool)
                if sel.any():
                    cx, cz = s.corr_xz[t]
                    fx[sel] ^= cx
                    fz[sel] ^= cz
                lost &= ~(ONE << q)
            lo, hi = bnd[t], bnd[t + 1]
            if hi > lo:                                         # faults that follow op t (not if op t was skipped)
                ix = order[lo:hi]
                if skip is not None:
                    ix = ix[~skip[loc[ix]]]
                kk = kind[ix]
                P = ix[kk == KIND_P]
                if len(P):
                    np.bitwise_xor.at(fx, loc[P], lxs[P])
                    np.bitwise_xor.at(fz, loc[P], lzs[P])
                L = ix[kk == KIND_L]
                if len(L):
                    np.bitwise_or.at(lost, loc[L], ONE << aux[L].astype(U64))
                F = ix[kk == KIND_F]
                if len(F):
                    flip[loc[F], aux[F]] ^= 1
        t2 = time.perf_counter()
        det = (rec ^ flip) | herald
        anyd = det.any(axis=1)
        first = np.where(anyd, det.argmax(axis=1), s.nM)
        hist = np.bincount(first, minlength=s.nM + 1)
        hist[s.nM] += N - Nf                                    # fault-free shots are accepted
        s.cnt["shots"] += N
        s.cnt["faulty"] += Nf
        s.cnt["hard"] += int((node != s.ref_end).sum())        # left the reference path at some op
        if times is not None:
            times["sample"] += t1 - t0
            times["machine"] += t2 - t1
            times["tally"] += time.perf_counter() - t2
        if probs:
            return hist, dict(faulty=faulty, rec=rec, flip=flip, herald=herald, ptrue=ptrue, shot=shot, site=site, opt=opt)
        return hist
