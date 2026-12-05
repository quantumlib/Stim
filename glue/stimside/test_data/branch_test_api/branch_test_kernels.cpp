// Copyright 2026 Google LLC
//
// Test-only translation unit exporting the 24 differential/oracle C ABI entry
// points for the stabilizer-branch engine (`mbr_state_*` manipulation,
// `mbr_is_clifford`, `mbr_choose_split`, `mbr_store_node_from_branches`,
// `mbr_store_resolve_node`, `mbr_store_step_*`). Kept out of the production
// `libmagic_kernels.so` binary and wheel (IP9 / D7).

#if defined(__GNUC__) || defined(__clang__)
#pragma GCC diagnostic push
#pragma GCC diagnostic ignored "-Wunused-function"
#endif
#include "qfe_core.hpp"
#if defined(__GNUC__) || defined(__clang__)
#pragma GCC diagnostic pop
#endif

#include <climits>
#include <cstddef>

namespace {
constexpr size_t kMaxElems = static_cast<size_t>(PTRDIFF_MAX) / 8;

inline bool mul_within(size_t a, size_t b, size_t limit, size_t& out) noexcept {
    if (a != 0 && b > limit / a) return false;
    out = a * b;
    return true;
}
}  // namespace

#include "branch_kernels.hpp"

namespace {
namespace mbr {

inline uint32_t read_u32_le(const uint8_t* src) noexcept {
    return static_cast<uint32_t>(src[0])
        | (static_cast<uint32_t>(src[1]) << 8U)
        | (static_cast<uint32_t>(src[2]) << 16U)
        | (static_cast<uint32_t>(src[3]) << 24U);
}

inline uint64_t read_u64_le(const uint8_t* src) noexcept {
    uint64_t v = 0ULL;
    for (size_t i = 0; i < 8U; ++i) {
        v |= static_cast<uint64_t>(src[i]) << (i * 8U);
    }
    return v;
}

inline bool validate_state(const MbrState& s) noexcept {
    if (s.n_qubits == 0U || s.n_qubits > kMaxQubits) return false;
    if (s.nw != n_words_for_qubits(s.n_qubits)) return false;
    if (s.d > s.n_qubits) return false;
    size_t a_elems = 0U, g_elems = 0U;
    if (!mul_within(s.d, s.nw, kMaxElems, a_elems)) return false;
    if (!mul_within(s.d, s.d, kMaxElems, g_elems)) return false;
    if (s.h.size() != s.nw || s.A.size() != a_elems || s.ell.size() != s.d
        || s.Gamma.size() != g_elems || s.piv.size() != s.d) {
        return false;
    }
    if (!tail_clear(s.h.data(), s.n_qubits, s.nw)) return false;
    const size_t d = s.d, nw = s.nw;
    for (size_t j = 0; j < d; ++j) {
        if (!tail_clear(&s.A[j * nw], s.n_qubits, nw)) return false;
        if (s.ell[j] >= 4U) return false;
        if (s.piv[j] < 0 || static_cast<size_t>(s.piv[j]) >= s.n_qubits) return false;
        if (s.Gamma[j * d + j] != 0U) return false;
        for (size_t k = j + 1U; k < d; ++k) {
            const uint8_t gjk = s.Gamma[j * d + k];
            if (gjk > 1U || gjk != s.Gamma[k * d + j]) return false;
        }
    }
    for (size_t j = 0; j < d; ++j) {
        const int32_t pj = s.piv[j];
        for (size_t k = 0; k < d; ++k) {
            const uint8_t expected = (j == k) ? 1U : 0U;
            if (get_bit(&s.A[k * nw], pj) != expected) return false;
        }
    }
    return true;
}

inline bool is_canonical(const MbrState& s) noexcept {
    if (!is_rcef(s)) return false;
    for (size_t j = 0; j < s.d; ++j) {
        if (get_bit(s.h.data(), s.piv[j]) != 0U) return false;
    }
    return true;
}

inline bool deserialize_canonical(const uint8_t* buf, size_t len, MbrState& out) {
    if (buf == nullptr || len < 8U) return false;
    const uint32_t n32 = read_u32_le(buf);
    const uint32_t d32 = read_u32_le(buf + 4U);
    if (n32 == 0U || static_cast<size_t>(n32) > kMaxQubits || d32 > n32) return false;
    const size_t n = static_cast<size_t>(n32);
    const size_t d = static_cast<size_t>(d32);
    const size_t nw = n_words_for_qubits(n);
    size_t a_elems = 0U, g_elems = 0U;
    if (!mul_within(d, nw, kMaxElems, a_elems)) return false;
    if (!mul_within(d, d, kMaxElems, g_elems)) return false;
    size_t expected = 0U;
    if (!checked_canonical_key_size(n, d, expected)) return false;
    if (len != expected) return false;

    MbrState st;
    st.n_qubits = n;
    st.nw = nw;
    st.d = d;
    st.h.resize(nw);
    st.A.resize(a_elems);
    st.ell.resize(d);
    st.Gamma.assign(g_elems, 0U);
    st.piv.resize(d);

    const uint8_t* p = buf + 8U;
    for (size_t w = 0; w < nw; ++w) {
        st.h[w] = read_u64_le(p);
        p += 8U;
    }
    if (!tail_clear(st.h.data(), n, nw)) return false;

    for (size_t i = 0; i < a_elems; ++i) {
        st.A[i] = read_u64_le(p);
        p += 8U;
    }
    for (size_t j = 0; j < d; ++j) {
        if (!tail_clear(&st.A[j * nw], n, nw)) return false;
        const int32_t piv_j = first_set_bit_in_words(&st.A[j * nw], nw);
        if (piv_j < 0) return false;
        if (j > 0U && st.piv[j - 1U] >= piv_j) return false;
        st.piv[j] = piv_j;
    }
    if (d > 0U) {
        std::memcpy(st.ell.data(), p, d);
        p += d;
        for (size_t j = 0; j < d; ++j) {
            if (st.ell[j] >= 4U) return false;
        }
    }
    const size_t n_tri = (d >= 2U) ? ((d * (d - 1U)) / 2U) : 0U;
    const size_t g_bytes = (n_tri + 7U) >> 3U;
    if (g_bytes > 0U) {
        const size_t rem_bits = n_tri & 7U;
        if (rem_bits != 0U && (p[g_bytes - 1U] >> rem_bits) != 0U) return false;
        size_t bit = 0U;
        for (size_t j = 0; j < d; ++j) {
            for (size_t k = j + 1U; k < d; ++k) {
                const uint8_t val = static_cast<uint8_t>((p[bit >> 3U] >> (bit & 7U)) & 1U);
                st.Gamma[j * d + k] = val;
                st.Gamma[k * d + j] = val;
                ++bit;
            }
        }
    }
    if (!is_canonical(st)) return false;
    out = std::move(st);
    return true;
}

inline bool same_phase(const MbrState& a, const MbrState& b, MbrComplex& out_ratio) {
    if (a.n_qubits != b.n_qubits || a.d != b.d) {
        out_ratio = {0.0, 0.0};
        return false;
    }
    MbrState ca_buf, cb_buf;
    const MbrState* ca = &a;
    const MbrState* cb = &b;
    uint8_t pa = 0U, pb = 0U;
    if (!is_canonical(a)) {
        ca_buf = a;
        pa = canon_phase4(ca_buf);
        ca = &ca_buf;
    }
    if (!is_canonical(b)) {
        cb_buf = b;
        pb = canon_phase4(cb_buf);
        cb = &cb_buf;
    }
    if (ca->h == cb->h && ca->A == cb->A && ca->ell == cb->ell && ca->Gamma == cb->Gamma) {
        out_ratio = i_pow(static_cast<uint8_t>((pb + 4U - pa) & 3U));
        return true;
    }
    out_ratio = {0.0, 0.0};
    return false;
}

inline MbrComplex overlap(const MbrState& a, const MbrState& b) {
    const size_t nw = a.nw;
    if (a.d == b.d && a.A == b.A && a.h != b.h) {
        uint64_t dlt_stack[8], av_stack[8];
        std::vector<uint64_t> dlt_heap, av_heap;
        uint64_t* dlt = dlt_stack;
        uint64_t* av = av_stack;
        if (nw > 8U) {
            dlt_heap.resize(nw);
            av_heap.assign(nw, 0ULL);
            dlt = dlt_heap.data();
            av = av_heap.data();
        } else {
            std::memset(av, 0, nw * sizeof(uint64_t));
        }
        for (size_t w = 0; w < nw; ++w) dlt[w] = a.h[w] ^ b.h[w];
        for (size_t j = 0; j < a.d; ++j) {
            if (get_bit(dlt, a.piv[j]) != 0U) {
                xor_words_inplace(av, &a.A[j * nw], nw);
            }
        }
        if (std::memcmp(av, dlt, nw * sizeof(uint64_t)) != 0) return {0.0, 0.0};
    }
    std::vector<uint64_t> gx, gz;
    std::vector<uint8_t> gk;
    generators(a, gx, gz, gk);
    return overlap_with_gens(a, gx.data(), gz.data(), gk.data(), b);
}

inline ParityVec parity_from_words(const uint64_t* words, size_t nw) {
    ParityVec p;
    if (nw == 0U) return p;
    p.w0 = words[0];
    if (nw > 1U) {
        size_t last = nw;
        while (last > 1U && words[last - 1U] == 0ULL) --last;
        if (last > 1U) {
            p.extra.assign(words + 1U, words + last);
        }
    }
    return p;
}

}  // namespace mbr
}  // namespace

extern "C" {

int32_t mbr_state_create_zero(size_t n_qubits, void** out_handle) {
    return mbr::mbr_catch_rc([&]() -> int32_t {
        if (out_handle == nullptr || n_qubits == 0U || n_qubits > mbr::kMaxQubits) {
            return mbr::kErrInvalidArg;
        }
        const size_t nw = mbr::n_words_for_qubits(n_qubits);
        if (nw > kMaxElems) return mbr::kErrInvalidArg;
        mbr::MbrState* st = new mbr::MbrState(mbr::make_zero(n_qubits));
        mbr::g_live_states.fetch_add(1U, std::memory_order_relaxed);
        *out_handle = st;
        return mbr::kOk;
    });
}

int32_t mbr_state_from_arrays(
    size_t n_qubits, size_t d,
    const uint64_t* h, const uint64_t* A, const uint8_t* ell,
    const uint8_t* Gamma, const int32_t* piv, void** out_handle
) {
    return mbr::mbr_catch_rc([&]() -> int32_t {
        if (out_handle == nullptr || n_qubits == 0U || n_qubits > mbr::kMaxQubits
            || d > n_qubits || h == nullptr) {
            return mbr::kErrInvalidArg;
        }
        const size_t nw = mbr::n_words_for_qubits(n_qubits);
        size_t a_elems = 0U, g_elems = 0U;
        if (nw > kMaxElems || !mul_within(d, nw, kMaxElems, a_elems)
            || !mul_within(d, d, kMaxElems, g_elems)) {
            return mbr::kErrInvalidArg;
        }
        if (d > 0U && (A == nullptr || ell == nullptr || Gamma == nullptr || piv == nullptr)) {
            return mbr::kErrInvalidArg;
        }
        mbr::MbrState st;
        st.n_qubits = n_qubits;
        st.nw = nw;
        st.d = d;
        st.h.assign(h, h + nw);
        if (d > 0U) {
            st.A.assign(A, A + a_elems);
            st.ell.assign(ell, ell + d);
            st.Gamma.assign(Gamma, Gamma + g_elems);
            st.piv.assign(piv, piv + d);
        }
        if (!mbr::validate_state(st)) return mbr::kErrInvalidArg;
        mbr::MbrState* heap = new mbr::MbrState(std::move(st));
        mbr::g_live_states.fetch_add(1U, std::memory_order_relaxed);
        *out_handle = heap;
        return mbr::kOk;
    });
}

int32_t mbr_state_copy(const void* handle, void** out_handle) {
    return mbr::mbr_catch_rc([&]() -> int32_t {
        if (handle == nullptr || out_handle == nullptr) return mbr::kErrInvalidArg;
        mbr::MbrState* copy = new mbr::MbrState(*mbr::state_of(handle));
        mbr::g_live_states.fetch_add(1U, std::memory_order_relaxed);
        *out_handle = copy;
        return mbr::kOk;
    });
}

int32_t mbr_state_pauli(
    void* handle, const uint64_t* x, const uint64_t* z, uint8_t kappa, double* out_scalar_ri
) {
    return mbr::mbr_catch_rc([&]() -> int32_t {
        if (handle == nullptr || x == nullptr || z == nullptr || out_scalar_ri == nullptr) {
            return mbr::kErrInvalidArg;
        }
        mbr::MbrState* st = mbr::state_of(handle);
        if (!mbr::tail_clear(x, st->n_qubits, st->nw) || !mbr::tail_clear(z, st->n_qubits, st->nw)) {
            return mbr::kErrInvalidArg;
        }
        const mbr::MbrComplex f = mbr::apply_pauli(*st, x, z, kappa);
        out_scalar_ri[0] = f.re;
        out_scalar_ri[1] = f.im;
        return mbr::kOk;
    });
}

int32_t mbr_state_qturn(
    void* handle, const uint64_t* x, const uint64_t* z, uint8_t kappa, double* out_scalar_ri
) {
    return mbr::mbr_catch_rc([&]() -> int32_t {
        if (handle == nullptr || x == nullptr || z == nullptr || out_scalar_ri == nullptr) {
            return mbr::kErrInvalidArg;
        }
        mbr::MbrState* st = mbr::state_of(handle);
        if (!mbr::tail_clear(x, st->n_qubits, st->nw) || !mbr::tail_clear(z, st->n_qubits, st->nw)) {
            return mbr::kErrInvalidArg;
        }
        if (!mbr::is_hermitian(x, z, kappa, st->nw)) return mbr::kErrInvalidArg;
        mbr::MbrState tmp = *st;
        const mbr::MbrComplex f = mbr::apply_qturn(tmp, x, z, kappa);
        *st = std::move(tmp);
        out_scalar_ri[0] = f.re;
        out_scalar_ri[1] = f.im;
        return mbr::kOk;
    });
}

int32_t mbr_state_zproject(
    void* handle, const uint64_t* z, uint8_t sigma, uint8_t m, double* out_scalar_ri
) {
    return mbr::mbr_catch_rc([&]() -> int32_t {
        if (handle == nullptr || z == nullptr || out_scalar_ri == nullptr
            || sigma > 1U || m > 1U) {
            return mbr::kErrInvalidArg;
        }
        mbr::MbrState* st = mbr::state_of(handle);
        if (!mbr::tail_clear(z, st->n_qubits, st->nw)) return mbr::kErrInvalidArg;
        mbr::MbrState tmp = *st;
        const mbr::MbrComplex f = mbr::apply_zproject(tmp, z, sigma, m);
        if (f.re != 0.0 || f.im != 0.0) {
            *st = std::move(tmp);
        }
        out_scalar_ri[0] = f.re;
        out_scalar_ri[1] = f.im;
        return mbr::kOk;
    });
}

int32_t mbr_state_project(
    void* handle, const uint64_t* x, const uint64_t* z, uint8_t kappa, uint8_t m,
    double* out_scalar_ri
) {
    return mbr::mbr_catch_rc([&]() -> int32_t {
        if (handle == nullptr || x == nullptr || z == nullptr || out_scalar_ri == nullptr
            || m > 1U) {
            return mbr::kErrInvalidArg;
        }
        mbr::MbrState* st = mbr::state_of(handle);
        if (!mbr::tail_clear(x, st->n_qubits, st->nw) || !mbr::tail_clear(z, st->n_qubits, st->nw)) {
            return mbr::kErrInvalidArg;
        }
        if (!mbr::is_hermitian(x, z, kappa, st->nw)) return mbr::kErrInvalidArg;
        mbr::MbrState tmp = *st;
        const mbr::MbrComplex f = mbr::apply_project(tmp, x, z, kappa, m);
        if (f.re != 0.0 || f.im != 0.0) {
            *st = std::move(tmp);
        }
        out_scalar_ri[0] = f.re;
        out_scalar_ri[1] = f.im;
        return mbr::kOk;
    });
}

int32_t mbr_state_definite(
    const void* handle, const uint64_t* x, const uint64_t* z, uint8_t kappa, int32_t* out_ev
) {
    return mbr::mbr_catch_rc([&]() -> int32_t {
        if (handle == nullptr || x == nullptr || z == nullptr || out_ev == nullptr) {
            return mbr::kErrInvalidArg;
        }
        const mbr::MbrState* st = mbr::state_of(handle);
        if (!mbr::tail_clear(x, st->n_qubits, st->nw) || !mbr::tail_clear(z, st->n_qubits, st->nw)) {
            return mbr::kErrInvalidArg;
        }
        if (!mbr::is_hermitian(x, z, kappa, st->nw)) return mbr::kErrInvalidArg;
        *out_ev = static_cast<int32_t>(mbr::definite(*st, x, z, kappa));
        return mbr::kOk;
    });
}

int32_t mbr_state_generators(
    const void* handle, uint64_t* out_x, uint64_t* out_z, uint8_t* out_kappa
) {
    return mbr::mbr_catch_rc([&]() -> int32_t {
        if (handle == nullptr || out_x == nullptr || out_z == nullptr || out_kappa == nullptr) {
            return mbr::kErrInvalidArg;
        }
        const mbr::MbrState* st = mbr::state_of(handle);
        size_t total_words = 0U;
        if (!mul_within(st->n_qubits, st->nw, kMaxElems, total_words)) {
            return mbr::kErrInvalidArg;
        }
        std::vector<uint64_t> gx, gz;
        std::vector<uint8_t> gk;
        mbr::generators(*st, gx, gz, gk);
        std::memcpy(out_x, gx.data(), total_words * sizeof(uint64_t));
        std::memcpy(out_z, gz.data(), total_words * sizeof(uint64_t));
        std::memcpy(out_kappa, gk.data(), st->n_qubits * sizeof(uint8_t));
        return mbr::kOk;
    });
}

int32_t mbr_state_canon(void* handle, double* out_scalar_ri) {
    return mbr::mbr_catch_rc([&]() -> int32_t {
        if (handle == nullptr || out_scalar_ri == nullptr) return mbr::kErrInvalidArg;
        mbr::MbrState* st = mbr::state_of(handle);
        mbr::MbrState tmp = *st;
        const mbr::MbrComplex f = mbr::canon(tmp);
        *st = std::move(tmp);
        out_scalar_ri[0] = f.re;
        out_scalar_ri[1] = f.im;
        return mbr::kOk;
    });
}

int32_t mbr_state_canonical_key_size(const void* handle, size_t* out_nbytes) {
    return mbr::mbr_catch_rc([&]() -> int32_t {
        if (handle == nullptr || out_nbytes == nullptr) return mbr::kErrInvalidArg;
        const mbr::MbrState* st = mbr::state_of(handle);
        *out_nbytes = mbr::canonical_key_size(st->n_qubits, st->d);
        return mbr::kOk;
    });
}

int32_t mbr_state_canonical_key(
    const void* handle, uint8_t* out_buf, size_t buf_len, size_t* out_nbytes
) {
    return mbr::mbr_catch_rc([&]() -> int32_t {
        if (handle == nullptr || out_nbytes == nullptr) return mbr::kErrInvalidArg;
        const mbr::MbrState* st = mbr::state_of(handle);
        const size_t needed = mbr::canonical_key_size(st->n_qubits, st->d);
        *out_nbytes = needed;
        if (out_buf == nullptr || buf_len < needed) return mbr::kErrInvalidArg;
        if (mbr::is_canonical(*st)) {
            mbr::serialize_canonical_unchecked(*st, out_buf);
        } else {
            mbr::MbrState tmp = *st;
            mbr::canon_phase4(tmp);
            mbr::serialize_canonical_unchecked(tmp, out_buf);
        }
        return mbr::kOk;
    });
}

int32_t mbr_state_from_canonical_key(
    const uint8_t* buf, size_t buf_len, void** out_handle
) {
    return mbr::mbr_catch_rc([&]() -> int32_t {
        if (buf == nullptr || out_handle == nullptr) return mbr::kErrInvalidArg;
        mbr::MbrState st;
        if (!mbr::deserialize_canonical(buf, buf_len, st)) return mbr::kErrInvalidArg;
        mbr::MbrState* heap = new mbr::MbrState(std::move(st));
        mbr::g_live_states.fetch_add(1U, std::memory_order_relaxed);
        *out_handle = heap;
        return mbr::kOk;
    });
}

int32_t mbr_state_overlap(const void* a, const void* b, double* out_overlap_ri) {
    return mbr::mbr_catch_rc([&]() -> int32_t {
        if (a == nullptr || b == nullptr || out_overlap_ri == nullptr) {
            return mbr::kErrInvalidArg;
        }
        const mbr::MbrState* sa = mbr::state_of(a);
        const mbr::MbrState* sb = mbr::state_of(b);
        if (sa->n_qubits != sb->n_qubits) return mbr::kErrInvalidArg;
        const mbr::MbrComplex ov = mbr::overlap(*sa, *sb);
        out_overlap_ri[0] = ov.re;
        out_overlap_ri[1] = ov.im;
        return mbr::kOk;
    });
}

int32_t mbr_state_same_phase(
    const void* a, const void* b, int32_t* out_equal, double* out_ratio_ri
) {
    return mbr::mbr_catch_rc([&]() -> int32_t {
        if (a == nullptr || b == nullptr || out_equal == nullptr || out_ratio_ri == nullptr) {
            return mbr::kErrInvalidArg;
        }
        const mbr::MbrState* sa = mbr::state_of(a);
        const mbr::MbrState* sb = mbr::state_of(b);
        if (sa->n_qubits != sb->n_qubits) return mbr::kErrInvalidArg;
        mbr::MbrComplex ratio{0.0, 0.0};
        const bool eq = mbr::same_phase(*sa, *sb, ratio);
        *out_equal = eq ? 1 : 0;
        out_ratio_ri[0] = ratio.re;
        out_ratio_ri[1] = ratio.im;
        return mbr::kOk;
    });
}

int32_t mbr_state_to_dense(
    const void* handle, int32_t big_endian, double* out_psi_ri, size_t out_complex_len
) {
    return mbr::mbr_catch_rc([&]() -> int32_t {
        if (handle == nullptr || out_psi_ri == nullptr
            || (big_endian != 0 && big_endian != 1)) {
            return mbr::kErrInvalidArg;
        }
        const mbr::MbrState* st = mbr::state_of(handle);
        if (st->n_qubits > mbr::kMaxDenseQubits) return mbr::kErrInvalidArg;
        const size_t expected = size_t(1) << st->n_qubits;
        if (out_complex_len != expected) return mbr::kErrInvalidArg;
        if (!mbr::to_dense(*st, big_endian != 0, out_psi_ri)) return mbr::kErrInvalidArg;
        return mbr::kOk;
    });
}

int32_t mbr_is_clifford(
    const uint64_t* parities, size_t n_parities, size_t n_words_per_parity,
    int32_t* out_is_clifford
) {
    return mbr::mbr_catch_rc([&]() -> int32_t {
        if (out_is_clifford == nullptr || n_words_per_parity == 0U
            || n_words_per_parity > kMaxElems) {
            return mbr::kErrInvalidArg;
        }
        if (n_parities == 0U) {
            *out_is_clifford = 1;
            return mbr::kOk;
        }
        if (parities == nullptr) return mbr::kErrInvalidArg;
        size_t total_words = 0U;
        if (!mul_within(n_parities, n_words_per_parity, kMaxElems, total_words)) {
            return mbr::kErrInvalidArg;
        }
        std::vector<mbr::ParityVec> O;
        O.reserve(n_parities);
        for (size_t i = 0; i < n_parities; ++i) {
            mbr::ParityVec p = mbr::parity_from_words(
                &parities[i * n_words_per_parity], n_words_per_parity
            );
            if (p.is_zero()) return mbr::kErrInvalidArg;
            O.push_back(std::move(p));
        }
        std::sort(O.begin(), O.end());
        O.erase(std::unique(O.begin(), O.end()), O.end());
        *out_is_clifford = mbr::is_clifford_sorted(O) ? 1 : 0;
        return mbr::kOk;
    });
}

int32_t mbr_choose_split(
    const uint64_t* parities, size_t n_parities, size_t n_words_per_parity,
    uint32_t max_depth, uint64_t* out_lam_words, int32_t* out_depth
) {
    return mbr::mbr_catch_rc([&]() -> int32_t {
        if (parities == nullptr || n_parities == 0U || n_words_per_parity == 0U
            || n_words_per_parity > kMaxElems || max_depth > mbr::kMaxChooseSplitDepth
            || out_lam_words == nullptr || out_depth == nullptr) {
            return mbr::kErrInvalidArg;
        }
        size_t total_words = 0U;
        if (!mul_within(n_parities, n_words_per_parity, kMaxElems, total_words)) {
            return mbr::kErrInvalidArg;
        }
        std::vector<mbr::ParityVec> O;
        O.reserve(n_parities);
        for (size_t i = 0; i < n_parities; ++i) {
            mbr::ParityVec p = mbr::parity_from_words(
                &parities[i * n_words_per_parity], n_words_per_parity
            );
            if (p.is_zero()) return mbr::kErrInvalidArg;
            O.push_back(std::move(p));
        }
        std::sort(O.begin(), O.end());
        O.erase(std::unique(O.begin(), O.end()), O.end());
        if (mbr::is_clifford_sorted(O)) {
            std::memset(out_lam_words, 0, n_words_per_parity * sizeof(uint64_t));
            *out_depth = 0;
            return mbr::kOk;
        }
        const mbr::SplitEntry sp = mbr::choose_split_sorted(
            O, max_depth, nullptr, nullptr, nullptr, nullptr
        );
        for (size_t w = 0; w < n_words_per_parity; ++w) {
            out_lam_words[w] = sp.lam.word(w);
        }
        *out_depth = sp.depth;
        return mbr::kOk;
    });
}

int32_t mbr_store_node_from_branches(
    void* store,
    size_t n_branches, const double* w_ri, const void* const* state_handles,
    size_t n_pend, const uint64_t* pend_x, const uint64_t* pend_z,
    const uint8_t* pend_kappa, const uint8_t* pend_e,
    int64_t* out_node_id
) {
    return mbr::mbr_catch_rc([&]() -> int32_t {
        if (store == nullptr || out_node_id == nullptr || n_branches == 0U
            || w_ri == nullptr || state_handles == nullptr) {
            return mbr::kErrInvalidArg;
        }
        mbr::MbrStore* st = mbr::store_of(store);
        const size_t n = st->n_qubits;
        const size_t nw = st->nw;
        size_t total_w = 0U;
        if (!mul_within(n_branches, size_t(2), kMaxElems, total_w)) {
            return mbr::kErrInvalidArg;
        }

        std::vector<mbr::MbrPending> norm_pend;
        uint8_t ph = 0U;
        const int32_t prc = mbr::normalize_commuting_turns(
            n, nw, n_pend, pend_x, pend_z, pend_kappa, pend_e, norm_pend, ph
        );
        if (prc != mbr::kOk) return prc;

        std::vector<mbr::MbrPending> pend;
        mbr::accumulate_pending_inplace(pend, norm_pend, nw);

        for (size_t i = 0; i < n_branches; ++i) {
            if (state_handles[i] == nullptr) return mbr::kErrInvalidArg;
            const mbr::MbrState* s = mbr::state_of(state_handles[i]);
            if (s->n_qubits != n) return mbr::kErrInvalidArg;
            if (!mbr::cfinite({w_ri[2U * i], w_ri[2U * i + 1U]})) return mbr::kErrInvalidArg;
        }

        const mbr::MbrComplex ph_c = mbr::omega_pow(ph);
        std::vector<mbr::MbrBranch> raw;
        raw.reserve(n_branches);
        for (size_t i = 0; i < n_branches; ++i) {
            mbr::MbrState sc = *mbr::state_of(state_handles[i]);
            const mbr::MbrComplex fc = mbr::canon(sc);
            const mbr::MbrComplex w = mbr::cmul(
                mbr::cmul({w_ri[2U * i], w_ri[2U * i + 1U]}, fc), ph_c
            );
            const uint32_t sid = st->intern_canonical(std::move(sc));
            raw.push_back({w, sid});
        }

        std::vector<mbr::MbrBranch> merged;
        const int32_t mrc = mbr::merge_and_sort_branches(*st, raw, merged);
        if (mrc != mbr::kOk) return mrc;
        if (merged.empty()) return mbr::kErrInvalidArg;
        if (st->max_components > 0U && merged.size() > st->max_components) {
            st->last_budget_branches = merged.size();
            return mbr::kErrBudget;
        }
        const uint32_t peak = static_cast<uint32_t>(merged.size());
        mbr::NodeRollbackGuard guard(*st);
        const int64_t nid = guard.push_node(merged, pend, peak, false);
        guard.commit();
        *out_node_id = nid;
        return mbr::kOk;
    });
}

int32_t mbr_store_resolve_node(void* store, int64_t node_id, int64_t* out_node_id) {
    return mbr::mbr_catch_rc([&]() -> int32_t {
        if (store == nullptr || out_node_id == nullptr) return mbr::kErrInvalidArg;
        mbr::MbrStore* st = mbr::store_of(store);
        if (node_id < 0 || static_cast<size_t>(node_id) >= st->nodes.size()) {
            return mbr::kErrInvalidArg;
        }
        const mbr::MbrNode& nd = st->nodes[static_cast<size_t>(node_id)];
        if (nd.pend_len == 0U) {
            *out_node_id = node_id;
            return mbr::kOk;
        }
        std::vector<mbr::MbrBranch> in_b = st->copy_node_branches(nd);
        std::vector<mbr::MbrPending> in_p = st->copy_node_pend(nd);
        std::vector<mbr::MbrBranch> resolved;
        uint32_t peak = 0U;
        const int32_t rc = mbr::resolve_branches(*st, in_b, in_p, resolved, peak);
        if (rc != mbr::kOk) return rc;
        mbr::NodeRollbackGuard guard(*st);
        const int64_t nid = guard.push_node(resolved, {}, peak, false);
        guard.commit();
        *out_node_id = nid;
        return mbr::kOk;
    });
}

int32_t mbr_store_step_rotations(
    void* store, int64_t node_id, uint64_t event_id, uint8_t kind, uint32_t sign_bits,
    size_t n_axes, const uint64_t* ax_x, const uint64_t* ax_z,
    const uint8_t* ax_kappa, const uint8_t* ax_e,
    int64_t* out_child
) {
    return mbr::mbr_catch_rc([&]() -> int32_t {
        if (store == nullptr || out_child == nullptr) return mbr::kErrInvalidArg;
        if (kind != mbr::kKindT && kind != mbr::kKindCcz) return mbr::kErrInvalidArg;
        mbr::MbrStore* st = mbr::store_of(store);
        if (node_id < 0 || static_cast<size_t>(node_id) >= st->nodes.size()) {
            return mbr::kErrInvalidArg;
        }
        const int32_t vrc = mbr::validate_commuting_turns(
            st->n_qubits, st->nw, n_axes, ax_x, ax_z, ax_kappa, ax_e
        );
        if (vrc != mbr::kOk) return vrc;
        int64_t cid = 0;
        uint32_t cpk = 1U;
        const int32_t rc = mbr::store_step_rotations_inner(
            *st, node_id, event_id, kind, sign_bits, n_axes, ax_x, ax_z, ax_kappa, ax_e, cid, cpk
        );
        if (rc == mbr::kOk) *out_child = cid;
        return rc;
    });
}

int32_t mbr_store_step_qturns(
    void* store, int64_t node_id, uint64_t event_id, uint8_t kind, uint32_t sign_bits,
    size_t n_qturns, const uint64_t* qt_x, const uint64_t* qt_z, const uint8_t* qt_kappa,
    int64_t* out_child
) {
    return mbr::mbr_catch_rc([&]() -> int32_t {
        if (store == nullptr || out_child == nullptr) return mbr::kErrInvalidArg;
        if (kind != mbr::kKindSkip && kind != mbr::kKindCfault) return mbr::kErrInvalidArg;
        mbr::MbrStore* st = mbr::store_of(store);
        if (node_id < 0 || static_cast<size_t>(node_id) >= st->nodes.size()) {
            return mbr::kErrInvalidArg;
        }
        const size_t n = st->n_qubits;
        const size_t nw = st->nw;
        if (n_qturns > 0U && (qt_x == nullptr || qt_z == nullptr || qt_kappa == nullptr)) {
            return mbr::kErrInvalidArg;
        }
        size_t total_qwords = 0U;
        if (!mul_within(n_qturns, nw, kMaxElems, total_qwords)) {
            return mbr::kErrInvalidArg;
        }
        for (size_t q = 0; q < n_qturns; ++q) {
            const uint64_t* qx = &qt_x[q * nw];
            const uint64_t* qz = &qt_z[q * nw];
            const uint8_t qk = static_cast<uint8_t>(qt_kappa[q] & 3U);
            if (!mbr::tail_clear(qx, n, nw) || !mbr::tail_clear(qz, n, nw)) {
                return mbr::kErrInvalidArg;
            }
            if (!mbr::is_hermitian(qx, qz, qk, nw)) return mbr::kErrInvalidArg;
        }
        int64_t cid = 0;
        uint32_t cpk = 1U;
        const int32_t rc = mbr::store_step_qturns_inner(
            *st, node_id, event_id, kind, sign_bits, n_qturns, qt_x, qt_z, qt_kappa, cid, cpk
        );
        if (rc == mbr::kOk) *out_child = cid;
        return rc;
    });
}

int32_t mbr_store_step_meas(
    void* store, int64_t node_id, uint64_t event_id, uint8_t kind,
    const uint64_t* mx, const uint64_t* mz, uint8_t mkappa,
    double* out_p0, int64_t* out_child0, int64_t* out_child1,
    uint8_t* out_meas_type, uint64_t* out_absorb_x, uint64_t* out_absorb_z
) {
    return mbr::mbr_catch_rc([&]() -> int32_t {
        if (store == nullptr || out_p0 == nullptr || out_child0 == nullptr
            || out_child1 == nullptr || out_meas_type == nullptr
            || out_absorb_x == nullptr || out_absorb_z == nullptr) {
            return mbr::kErrInvalidArg;
        }
        if (kind != mbr::kKindMeas && kind != mbr::kKindPost && kind != mbr::kKindUreset) {
            return mbr::kErrInvalidArg;
        }
        double p0 = 0.0;
        const int32_t rc = mbr::store_meas_or_peek(
            *mbr::store_of(store), node_id, event_id, kind, false,
            mx, mz, mkappa, p0, out_child0, out_child1, out_meas_type, out_absorb_x, out_absorb_z
        );
        if (rc == mbr::kOk) *out_p0 = p0;
        return rc;
    });
}

int32_t mbr_store_step_peek(
    void* store, int64_t node_id, uint64_t event_id,
    const uint64_t* mx, const uint64_t* mz, uint8_t mkappa,
    double* out_p0
) {
    return mbr::mbr_catch_rc([&]() -> int32_t {
        if (store == nullptr || out_p0 == nullptr) return mbr::kErrInvalidArg;
        double p0 = 0.0;
        const int32_t rc = mbr::store_meas_or_peek(
            *mbr::store_of(store), node_id, event_id, mbr::kKindPeek, true,
            mx, mz, mkappa, p0, nullptr, nullptr, nullptr, nullptr, nullptr
        );
        if (rc == mbr::kOk) *out_p0 = p0;
        return rc;
    });
}

}  // extern "C"
