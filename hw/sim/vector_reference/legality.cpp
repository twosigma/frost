/*
 *    Copyright 2026 Two Sigma Open Source, LLC
 *
 *    Licensed under the Apache License, Version 2.0 (the "License");
 *    you may not use this file except in compliance with the License.
 *    You may obtain a copy of the License at
 *
 *        http://www.apache.org/licenses/LICENSE-2.0
 *
 *    Unless required by applicable law or agreed to in writing, software
 *    distributed under the License is distributed on an "AS IS" BASIS,
 *    WITHOUT WARRANTIES OR CONDITIONS OF ANY KIND, either express or implied.
 *    See the License for the specific language governing permissions and
 *    limitations under the License.
 */

// Compare the decoded RTL legality with the installed reference implementation.
// Reference instruction entry points exercise Spike's own checks. The
// additional register checks below use the vector specification directly.
#include <riscv/processor.h>
#include <riscv/simif.h>
#include <riscv/trap.h>

#include <algorithm>
#include <array>
#include <cmath>
#include <cstdint>
#include <cstdlib>
#include <cstring>
#include <iostream>
#include <iterator>
#include <map>
#include <set>
#include <string>
#include <vector>

#include "Vvec_legality_reference.h"
#include "forms.h"

class ReferenceHost : public simif_t
{
  public:
    cfg_t cfg;
    std::map<size_t, processor_t *> harts;
    char *addr_to_mem(reg_t) override { return nullptr; }
    bool mmio_load(reg_t, size_t, uint8_t *) override { return false; }
    bool mmio_store(reg_t, size_t, const uint8_t *) override { return false; }
    void proc_reset(unsigned) override {}
    const cfg_t &get_cfg() const override { return cfg; }
    const std::map<size_t, processor_t *> &get_harts() const override { return harts; }
    const char *get_symbol(uint64_t) override { return nullptr; }
};


// Spike's instruction checks omit the general source/source EEW reservation.
// Apply only that rule separately, using instruction operand names and the
// reference's configured SEW/LMUL, not the RTL opcode/geometry formulas.
// See the vector specification, "Vector Operands": a physical register may
// not be read at two different element widths by the same instruction.
bool source_width_reserved(const char *label, uint32_t bits, unsigned sew, float lmul)
{
    struct Source {
        unsigned first, count, width;
    };
    std::vector<Source> sources;
    unsigned rs2 = (bits >> 20) & 31, rs1 = (bits >> 15) & 31, rd = (bits >> 7) & 31;
    std::string name(label), suffix = name.substr(name.find_last_of('.') + 1);
    auto starts = [&](const char *prefix) { return name.rfind(prefix, 0) == 0; };
    auto add = [&](unsigned reg, unsigned width, bool single = false) {
        unsigned count = single ? 1 : std::max(1U, unsigned(std::ceil(lmul * width / sew)));
        sources.push_back({reg, count, width});
    };
    if (starts("vmv")) {
        if (name == "vmv.v.v")
            add(rs1, sew);
        else if (name == "vmv.x.s")
            add(rs2, sew, true);
    } else if (name == "vid.v") {
        // No data source.
    } else if (suffix == "mm") {
        add(rs2, 1, true);
        add(rs1, 1, true);
    } else if (suffix == "m" || name == "vcompress.vm") {
        add(rs2, name == "vcompress.vm" ? sew : 1, name != "vcompress.vm");
        if (name == "vcompress.vm")
            add(rs1, 1, true);
    } else {
        unsigned width = sew * (suffix.front() == 'w' ? 2 : 1);
        if (starts("vzext") || starts("vsext"))
            width = sew / unsigned(name.back() - '0');
        add(rs2, width);
        if (suffix == "vv" || suffix == "wv" || suffix == "vvm" || suffix == "vs")
            add(rs1,
                starts("vrgatherei16") ? 16 : sew * (starts("vwred") || starts("vfwred") ? 2 : 1),
                suffix == "vs");
        // Widening multiply-accumulate also reads its double-width destination.
        if (starts("vwmacc") || starts("vfwmacc") || starts("vfwnmacc") || starts("vfwmsac") ||
            starts("vfwnmsac"))
            add(rd, 2 * sew);
    }
    if (!(bits & (1U << 25)))
        add(0, 1, true);
    for (const auto &a : sources)
        for (const auto &b : sources)
            if (a.width != b.width &&
                std::max(a.first, b.first) < std::min(a.first + a.count, b.first + b.count))
                return true;
    return false;
}

// V, Vector Operands and Vector Register Gather. Even with no body, the
// instruction must pass FROST's register checks. Use physical intervals
// and EMUL in eighths of a register, independent of Spike's execution.
static bool check_empty_groups(Vvec_legality_reference &rtl)
{
    constexpr unsigned eighths[] = {8, 16, 32, 64, 0, 1, 2, 4};
    constexpr uint32_t operations[] = {
        MATCH_VRGATHEREI16_VV, MATCH_VWADDU_VV, MATCH_VWMACCU_VV, MATCH_VNSRL_WV, MATCH_VMSEQ_VV};
    rtl.i_vl = 0;
    rtl.i_vstart = 0;
    for (auto op : operations) {
        unsigned checked = 0, accepted = 0;
        for (unsigned type = 0; type < 32; ++type) {
            unsigned sew = 8U << (type >> 3), lm = eighths[type & 7];
            if (sew > 8 * lm)
                continue;
            rtl.i_vtype = type;
            const bool gather = op == MATCH_VRGATHEREI16_VV;
            const bool narrow = op == MATCH_VNSRL_WV;
            const bool mask = op == MATCH_VMSEQ_VV;
            const bool widen = op == MATCH_VWADDU_VV || op == MATCH_VWMACCU_VV;
            unsigned index = gather ? lm * 16 / sew : lm;
            unsigned data_regs = std::max(1U, lm / 8);
            unsigned wide_regs = std::max(1U, lm * 2 / 8);
            unsigned dn = mask ? 1 : widen ? wide_regs : data_regs;
            unsigned an = narrow ? wide_regs : data_regs;
            unsigned bn = std::max(1U, index / 8);
            for (unsigned fields = 0; fields < (1U << 16); ++fields) {
                unsigned d = fields & 31, a = (fields >> 5) & 31, b = (fields >> 10) & 31;
                bool vm = fields >> 15;
                bool bad = index > 64 || ((widen || narrow) && (sew == 64 || lm > 32));
                bad |= d % dn || a % an || b % bn;
                bad |= !vm && ((!mask && d == 0) || a == 0 || b == 0);
                // The two sources can share a register only at equal EEW.
                if (narrow || (gather && sew != 16))
                    bad |= a < b + bn && b < a + an;
                auto conflicts = [&](unsigned src, unsigned count) {
                    if (d >= src + count || src >= d + dn)
                        return false;
                    if (gather || op == MATCH_VWMACCU_VV)
                        return true; // The wide accumulator is also a source.
                    if (widen)
                        return lm < 8 || d + dn != src + count;
                    return d != src; // Narrowing or mask result at the low end.
                };
                bad |= conflicts(a, an) || conflicts(b, bn);
                rtl.i_insn = op | (vm << 25) | (a << 20) | (b << 15) | (d << 7);
                rtl.eval();
                if (rtl.o_illegal != bad) {
                    std::cerr << "MISMATCH vl=0 type=" << type << " insn=" << std::hex << rtl.i_insn
                              << std::dec << " expected illegal=" << bad << '\n';
                    return false;
                }
                ++checked;
                accepted += !bad;
            }
        }
        std::cout << "EMPTY op=" << std::hex << op << std::dec << " checked=" << checked
                  << " accepted=" << accepted << '\n';
        if (checked != 22 * 65536 || !accepted || accepted == checked)
            return false;
    }
    return true;
}

// OP-V bits 31:12 select the operation. vd affects operand legality,
// not decode. The executed form sets omit configuration, draft dots
// and BF16. Check those encodings from their instruction tables.
static bool check_op_v(Vvec_legality_reference &rtl)
{
    unsigned accepted = 0, errors = 0;
    rtl.i_vl = rtl.i_vstart = rtl.i_vtype = 0;
    for (uint32_t code = 0; code < (1U << 20); ++code) {
        uint32_t bits = (code << 12) | 0x57;
        unsigned f3 = code & 7, f6 = code >> 14, sub = (code >> 3) & 31;
        bool config = f3 == 7 && (f6 < 32 || f6 >= 48 || (code >> 13) == 64);
        bool dot = (f3 == 2 || f3 == 6) && (f6 == 0x28 || f6 == 0x2a || f6 == 0x2c);
        dot |= f3 == 6 && f6 == 0x2e;
        bool bf16 = (f3 == 1 && f6 == 0x12 && (sub == 13 || sub == 29)) ||
                    ((f3 == 1 || f3 == 5) && f6 == 0x3b);
        bool known = config || dot || bf16 ||
                     std::any_of(std::begin(op_v), std::end(op_v), [bits](const auto &f) {
                         return (bits & f.mask) == f.match;
                     });
        accepted += known;
        rtl.i_insn = bits;
        rtl.eval();
        if (rtl.o_decode_illegal != !known && ++errors <= 12)
            std::cerr << "MISMATCH OP-V insn=" << std::hex << bits << std::dec << " known=" << known
                      << '\n';
    }
    std::cout << "OP-V accepted=" << accepted << " checked=1048576 errors=" << errors << '\n';
    return !errors;
}

// V 7.2-7.9, VECTOR enabled without the optional matrix extension.
// For non-unit modes bits 24:20 name an integer or vector register,
// even for values that are reserved subopcodes in unit-stride mode.
// Check decode before operand geometry, translation or memory issue.
static bool check_memory_decode(Vvec_legality_reference &rtl)
{
    unsigned checked = 0, accepted = 0;
    for (unsigned store : {0U, 1U})
        for (unsigned width : {0U, 5U, 6U, 7U})
            for (unsigned control = 0; control < 4096; ++control) {
                uint32_t bits =
                    (control << 20) | (10U << 15) | (width << 12) | (8U << 7) | (store << 5) | 7;
                unsigned count = (control >> 9) + 1, mop = (control >> 6) & 3;
                unsigned sub = control & 31;
                bool mew = control & 256, vm = control & 32;
                bool mask = sub == 11 && vm && width == 0 && count == 1;
                bool whole = sub == 8 && vm && !(count & (count - 1)) && (!store || width == 0);
                bool ff = sub == 16 && !store;
                bool known = !mew && (mop != 0 || sub == 0 || mask || whole || ff);
                rtl.i_insn = bits;
                rtl.eval();
                if (rtl.o_decode_illegal != !known ||
                    (known && (store ? !rtl.o_store : !rtl.o_load))) {
                    std::cerr << "MISMATCH VMEM insn=" << std::hex << bits << std::dec
                              << " known=" << known << " store=" << store << '\n';
                    return false;
                }
                ++checked;
                accepted += known;
            }
    std::cout << "VMEM accepted=" << accepted << " checked=" << checked << '\n';
    // 214 unit-stride controls, plus 3 unextended modes with free register fields.
    return accepted == 214 + 3 * 4096;
}

// OP-VE uses funct6, vm, funct3 and vs1 (including subopcodes and
// immediates). Select disjoint registers for SHA and scalar AES so
// e32,m1 can run every implemented encoding, even at VLEN=128.
static bool check_op_ve(Vvec_legality_reference &rtl)
{
    unsigned accepted = 0, checked = 0;
    rtl.i_vtype = 0x10;
    for (uint32_t code = 0; code < 32768; ++code) {
        uint32_t sub = code & 31, vd = sub == 16 ? 17 : 16;
        uint32_t bits = ((code >> 8) << 25) | (8U << 20) | (sub << 15) | (((code >> 5) & 7) << 12) |
                        (vd << 7) | 0x77;
        bool known = std::any_of(std::begin(forms), std::end(forms), [bits](const Form &f) {
            return (bits & f.mask) == f.match;
        });
        accepted += known;
        rtl.i_insn = bits;
        // Check holes once. For supported forms include an empty body,
        // every partial length, a full group and all four start residues.
        for (unsigned v = 0; v <= (known ? 4U : 0U); ++v) {
            for (unsigned s = 0; s < (known ? 4U : 1U); ++s) {
                rtl.i_vl = v;
                rtl.i_vstart = s;
                rtl.eval();
                bool illegal = !known || v % 4 || s % 4;
                if (rtl.o_decode_illegal != !known || rtl.o_illegal != illegal) {
                    std::cerr << "MISMATCH OP-VE insn=" << std::hex << bits << std::dec
                              << " vl=" << v << " vstart=" << s << " known=" << known
                              << " decode_illegal=" << unsigned(rtl.o_decode_illegal)
                              << " illegal=" << unsigned(rtl.o_illegal) << '\n';
                    return false;
                }
                ++checked;
            }
        }
    }
    std::cout << "OP-VE accepted=" << accepted << " checked=" << checked << '\n';
    // Six complete vs1 spaces and five subopcodes each for 0x28 and 0x29.
    return accepted == 6 * 32 + 2 * 5;
}

int main(int argc, char **argv)
{
    if (argc < 2)
        return 2;
    unsigned vlen = std::stoul(argv[1]);
    Vvec_legality_reference rtl;
    rtl.eval();
    if (rtl.o_vlen != vlen) {
        std::cerr << "VLEN mismatch: elaborated=" << rtl.o_vlen << " requested=" << vlen << '\n';
        return 2;
    }
    for (const Form &form : forms)
        if (form.match == MATCH_VRGATHEREI16_VV && !check_empty_groups(rtl))
            return 1;
    bool negative = argc > 2;
    std::string isa = std::string("rv64gcv") + isa_extensions + "_zvl" + std::to_string(vlen) + "b";
    ReferenceHost host;
    host.cfg.isa = isa.c_str();
    host.cfg.hartids = {0};
    processor_t reference(isa.c_str(), "MSU", &host.cfg, &host, 0, false, nullptr, std::cerr);
    host.harts[0] = &reference;
    reference.put_csr(CSR_MSTATUS, MSTATUS_VS | MSTATUS_FS);
    for (unsigned reg = 1; reg < 32; ++reg)
        reference.get_state()->XPR.write(reg, 1);
    // The crypto forms are also judged at several vl and vstart values: the
    // element-group bounds trap at the ROB head, and FROST executes OP-VE and
    // carry-less multiply from a nonzero vstart.
    const bool bounds_sweep = std::strstr(isa_extensions, "zvk") != nullptr;
    if (bounds_sweep && (!check_op_v(rtl) || !check_memory_decode(rtl) || !check_op_ve(rtl)))
        return 1;
    reference.VU.vstart_alu = bounds_sweep;
    uint64_t compared = 0, mismatches = 0, accepted = 0, rejected = 0, reserved = 0;
    for (const Form &form : forms) {
        uint64_t form_cases = 0, form_mismatches = 0, form_reserved = 0;
        // Sweep each register field, all pairwise aliases, and adjacent groups.
        // The reference decoder mask keeps fixed unary selectors and vm bits.
        std::set<uint32_t> encodings;
        for (unsigned reg = 0; reg < 32; ++reg) {
            for (auto fields : std::array<std::array<unsigned, 3>, 9>{{{reg, 8, 24},
                                                                       {16, reg, 24},
                                                                       {16, 8, reg},
                                                                       {reg, reg, 24},
                                                                       {reg, 8, reg},
                                                                       {16, reg, reg},
                                                                       {reg, reg, reg},
                                                                       {reg, (reg + 1) % 32, 24},
                                                                       {reg, 8, (reg + 1) % 32}}}) {
                for (unsigned vm = 0; vm < 2; ++vm) {
                    uint32_t bits =
                        (fields[0] << 7) | (fields[1] << 20) | (fields[2] << 15) | (vm << 25);
                    // VROR.VI carries uimm[5] above vm. Fixed opcode bits on
                    // all other forms are protected by the instruction mask.
                    for (unsigned hi = 0; hi < 2; ++hi)
                        encodings.insert(form.match | ((bits | (hi << 26)) & ~form.mask));
                }
            }
        }
        uint32_t varied = 0;
        for (auto bits : encodings)
            varied |= bits ^ *encodings.begin();
        if (varied != ~form.mask) {
            std::cerr << "Missing variable bits for " << form.name << std::hex << " "
                      << (~form.mask ^ varied) << '\n';
            return 2;
        }
        const bool rotate = std::strcmp(form.name, "vror.vi") == 0;
        uint64_t legal_e64_immediates = 0;
        // Requested vl and vstart. OP-VE operates on four elements, including
        // at the smallest legal capacity; the other pairs give vl and vstart
        // off and on a four-element boundary, vl = 0 and vstart >= vl.
        std::vector<std::array<reg_t, 2>> bounds = {{(form.match & 0x7f) == 0x77 ? 4U : 1U, 0}};
        if (bounds_sweep)
            bounds.insert(
                bounds.end(),
                {{0, 0}, {6, 0}, {8, 0}, {32, 0}, {8, 2}, {8, 4}, {32, 12}, {6, 1}, {4, 8}});
        for (unsigned type = 0; type < 512; ++type) {
            for (const auto &bound : bounds) {
                // Include every policy, SEW, LMUL and vill encoding. Invalid vtypes
                // are normalized by the reference configuration unit, as hardware
                // vsetvl does before dispatch uses the architectural vtype.
                reg_t requested = (type & 255) | (reg_t(type >> 8) << 63);
                reference.VU.set_vl(1, 1, bound[0], requested);
                reg_t actual = reference.VU.vtype->read();
                rtl.i_vtype = (actual & 255) | ((actual >> 63) << 8);
                rtl.i_vl = reference.VU.vl->read();
                rtl.i_vstart = bound[1];
                for (uint32_t bits : encodings) {
                    reference.VU.vstart->write(bound[1]);
                    std::memset(reference.VU.reg_file, 0, 32 * vlen / 8);
                    bool illegal = false;
                    try {
                        form.execute(&reference, insn_t(bits), 0x80000000);
                    } catch (trap_t &trap) {
                        if (trap.cause() != CAUSE_ILLEGAL_INSTRUCTION) {
                            std::cerr << "Unexpected reference trap " << trap.cause() << '\n';
                            return 2;
                        }
                        illegal = true;
                    }
                    bool reserved_width =
                        !illegal && source_width_reserved(
                                        form.name, bits, reference.VU.vsew, reference.VU.vflmul);
                    reserved += reserved_width;
                    form_reserved += reserved_width;
                    bool expected = illegal || reserved_width;
                    rtl.i_insn = bits;
                    rtl.eval();
                    bool got = rtl.o_illegal;
                    if (negative && compared == 0)
                        got = !got;
                    ++compared;
                    ++form_cases;
                    expected ? ++rejected : ++accepted;
                    if (rotate && !expected && reference.VU.vsew == 64)
                        legal_e64_immediates |= uint64_t{1}
                                                << (((bits >> 15) & 31) | ((bits >> 21) & 32));
                    if (got != expected) {
                        ++mismatches;
                        ++form_mismatches;
                        if (mismatches <= 100)
                            std::cout << "MISMATCH " << form.name << " type=" << std::hex << type
                                      << " actual=" << actual << " insn=" << bits << std::dec
                                      << " vl=" << rtl.i_vl << " vstart=" << rtl.i_vstart
                                      << " rtl=" << got << " reference=" << illegal
                                      << " reserved_width=" << reserved_width << '\n';
                        if (negative)
                            return 1;
                    }
                }
            }
        }
        if (rotate && legal_e64_immediates != UINT64_MAX) {
            std::cerr << "Incomplete e64 vror.vi coverage " << std::hex << legal_e64_immediates
                      << '\n';
            return 2;
        }
        std::cout << "FORM " << form.name << " compared=" << form_cases
                  << " reserved_width=" << form_reserved << " mismatches=" << form_mismatches
                  << std::endl;
    }
    std::cout << "TOTAL vlen=" << vlen << " forms=" << std::size(forms) << " compared=" << compared
              << " spike_accepted=" << accepted + reserved
              << " spike_rejected=" << rejected - reserved << " accepted=" << accepted
              << " rejected=" << rejected << " reserved_width=" << reserved
              << " mismatches=" << mismatches << std::endl;
    return mismatches ? 1 : 0;
}
