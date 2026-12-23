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

// Frozen comparison source from cfd615e66d16564be211f963f2ba7e5afd9bed5c.
package baseline_rules;
  import riscv_pkg::*;
  function automatic logic vector_fp_ok(input logic [31:0] insn);
    localparam logic [63:0] CommonOps = 64'hf155ff111b000755;
    localparam logic [63:0] ReductionOps = 64'h000a0000000000aa;
    localparam logic [63:0] ScalarOps = 64'h00000082a000c000;
    localparam logic [31:0] ConversionOps = 32'h00ffdfcf;
    logic [5:0] f6;
    logic vf, vv, vm;
    logic [4:0] sub;
    f6 = insn[31:26];
    vf = insn[14:12] == 5;
    vv = insn[14:12] == 1;
    vm = insn[25];
    sub = insn[19:15];
    vector_fp_ok = ((vf || vv) && CommonOps[f6]) || (vv && ReductionOps[f6]) ||
        (vf && ScalarOps[f6]) ||
        ((vf || vv) && f6 == 6'h10 && vm && (vf ? insn[24:20] == 0 : sub == 0)) ||
        (vf && f6 == 6'h17 && (!vm || insn[24:20] == 0)) ||
        (vv && f6 == 6'h12 && ConversionOps[sub]) ||
        (vv && f6 == 6'h13 && (sub == 0 || sub == 4 || sub == 5 || sub == 16));
  endfunction

  function automatic logic vector_fp_illegal(input logic [8:0] vt, input logic [31:0] insn);
    int ml, sew, de, ae, be, dm, am, bm, nd, na, nb, da, sa, sb;
    logic [5:0] f6;
    logic vf, cvt, red, wide, narrow, mask_dest, scalar_move, scalar_read, uses_a, uses_b, bad;
    logic int_src, fp_dst, fp16;
    f6 = insn[31:26];
    vf = insn[14:12] == 5;
    da = int'(insn[11:7]);
    sa = int'(insn[24:20]);
    sb = int'(insn[19:15]);
    ml = int'($signed(vt[2:0]));
    sew = int'(vt[5:3]);
    cvt = f6 == 6'h12;
    red = !vf && (f6 == 1 || f6 == 3 || f6 == 5 || f6 == 7 || f6 == 6'h31 || f6 == 6'h33);
    wide = f6 >= 6'h30 || (cvt && sb >= 8 && sb < 16);
    narrow = cvt && sb >= 16;
    mask_dest = f6 >= 6'h18 && f6 <= 6'h1f;
    scalar_move = f6 == 6'h10 && vf;
    scalar_read = f6 == 6'h10 && !vf;
    uses_a = !scalar_move && !(f6 == 6'h17 && insn[25]);
    uses_b = !vf && !cvt && f6 != 6'h13 && !scalar_read;
    de = sew + int'(wide);
    ae = sew + int'(narrow || f6 == 6'h34 || f6 == 6'h36);
    be = red ? de : sew;
    dm = ml + de - sew;
    am = ml + ae - sew;
    bm = red ? 0 : ml;
    // Conversion subopcodes with sb[2:1] = 1 read an integer; with
    // sb[2:1] = 1 or 2 they write FP
    int_src = cvt && ((sb & 7) == 2 || (sb & 7) == 3);
    fp_dst = cvt && ((sb & 7) == 2 || (sb & 7) == 3 || (sb & 7) == 4 || (sb & 7) == 5);
    bad = vt[8] || sew > 3 || ml == -4 || ml < sew - 3 || ae > 3 || de > 3;
    if (cvt) begin
      if (!int_src) bad |= ae < 1;
      if (fp_dst) bad |= de < 1;
    end else bad |= sew < 1;
    // A 16-bit FP operand outside vfwcvt.f.f.v and vfncvt.f.f.w
    fp16 = cvt ? ((!int_src && ae == 1) || (fp_dst && de == 1)) && sb != 12 && sb != 20 : sew == 1;
    bad |= !VectorZvfh && fp16;
    if (red || scalar_move) dm = 0;
    if (scalar_read) am = 0;
    if (mask_dest) begin
      dm = 0;
      de = -3;
    end
    nd = vector_group_regs(dm);
    na = vector_group_regs(am);
    nb = vector_group_regs(bm);
    bad |= dm > 3 || dm < -3 || (uses_a && (am > 3 || am < -3));
    bad |= !scalar_read && (da & (nd - 1)) != 0;
    bad |= uses_a && (sa & (na - 1)) != 0;
    bad |= uses_b && (sb & (nb - 1)) != 0;
    bad |= !insn[25] && da == 0 && !mask_dest && !red;
    // The mask has EEW=1 and cannot also be a data source at another EEW.
    bad |= !insn[25] && ((uses_a && sa == 0) || (uses_b && sb == 0));
    if (uses_a && uses_b && ae != be && vector_groups_overlap(sa, na, sb, nb)) bad = 1'b1;
    // A widening fused operation reads old vd at the destination EEW.
    if (f6 >= 6'h3c && (vector_groups_overlap(
            da, nd, sa, na
        ) || (uses_b && vector_groups_overlap(
            da, nd, sb, nb
        ))))
      bad = 1'b1;
    if (!red && !scalar_read && !scalar_move) begin
      if (uses_a) bad |= vector_overlap_illegal(da, nd, de, sa, na, ae, am);
      if (uses_b) bad |= vector_overlap_illegal(da, nd, de, sb, nb, be, bm);
    end
    if (f6 == 6'h0e && vector_groups_overlap(da, nd, sa, na)) bad = 1'b1;
    vector_fp_illegal = bad;
  endfunction

  function automatic logic vector_arith_illegal(input logic [8:0] vt, input logic [31:0] insn,
                                                input int unsigned vlen, input logic [15:0] vl,
                                                input logic [15:0] vstart);
    int ml, sew, da, sa, sb, nd, na, nb, de, ae, be, dm, am, bm;
    logic [5:0] f6;
    logic [2:0] f3;
    logic vm, vv, mv, whole, red, wred, masks, scan, iota, id_op, ext;
    logic uses_a, uses_b, mask_dest, scalar_move, widen, narrow, gather, slideup, compress;
    logic illegal;
    f6 = insn[31:26];
    f3 = insn[14:12];
    vm = insn[25];
    da = int'(insn[11:7]);
    sa = int'(insn[24:20]);
    sb = int'(insn[19:15]);
    ml = int'($signed(vt[2:0]));
    sew = int'(vt[5:3]);
    vv = (f3 == 0) || (f3 == 2);
    mv = (f3 == 2) || (f3 == 6);
    whole = (f3 == 3) && (f6 == 6'h27);
    wred = (f3 == 0) && (f6 == 6'h30 || f6 == 6'h31);
    red = wred || (f3 == 2 && f6 < 8);
    masks = (f3 == 2) && (f6[5:3] == 3'b011);
    scan = (f3 == 2) && (f6 == 6'h14) && sb < 16;
    iota = (f3 == 2) && (f6 == 6'h14) && sb == 16;
    id_op = (f3 == 2) && (f6 == 6'h14) && sb == 17;
    ext = (f3 == 2) && (f6 == 6'h12) && sb < 8;
    scalar_move = (f3 == 6) && (f6 == 6'h10);
    widen = (mv && f6 >= 6'h30) || (!mv && f6 == 6'h35);
    narrow = !mv && (f6 >= 6'h2c) && (f6 <= 6'h2f);
    gather = !mv && (f6 == 6'h0c || (f3 == 0 && f6 == 6'h0e));
    slideup = f6 == 6'h0e && !gather;
    compress = (f3 == 2) && (f6 == 6'h17);
    mask_dest = masks || scan || (!mv && ((f6[5:3] == 3'b011) || f6 == 6'h11 || f6 == 6'h13));
    uses_a = !id_op && !scalar_move && !(f6 == 6'h17 && !mv && vm);
    uses_b = vv && !ext && !(f3 == 2 && (f6 == 6'h12 || f6 == 6'h14));
    de = sew + int'(widen || wred);
    ae = sew + int'(narrow || (mv && f6 >= 6'h34 && f6 <= 6'h37));
    be = red ? de : (gather && f6 == 6'h0e) ? 1 : sew;
    if (ext) ae = sew - (4 - (sb >> 1));
    dm = ml + de - sew;
    am = ml + ae - sew;
    bm = red ? 0 : ml + be - sew;
    if (red || scalar_move) dm = 0;
    if (mask_dest) begin
      de = -3;
      dm = 0;
    end
    if (masks || scan || iota) begin
      ae = -3;
      am = 0;
    end
    if (masks || compress) begin
      be = -3;
      bm = 0;
    end
    nd = vector_group_regs(dm);
    na = vector_group_regs(am);
    nb = vector_group_regs(bm);
    illegal = vt[8] || sew > 3 || ml == -4 || (ml < sew - 3) ||
        dm > 3 || dm < -3 ||
        (uses_a && (am > 3 || am < -3 || (ae < 0 && !(masks || scan || iota)) || ae > 3)) ||
        (uses_b && (bm > 3 || bm < -3 || be > 3)) || de > 3 ||
        ((da & (nd - 1)) != 0) ||
        (uses_a && (sa & (na - 1)) != 0) || (uses_b && (sb & (nb - 1)) != 0) ||
        (!vm && da == 0 && !mask_dest && !red);
    if (vector_dot4(insn))
      illegal |= !VectorDot4 || sew != 2 || vector_dot4_bounds(vt[2:0], vlen, vl, vstart);
    // Explicit sources and the implicit EEW=1 mask must agree on EEW
    // wherever their register groups overlap, including reduction seeds.
    illegal |= !vm && ((uses_a && sa == 0 && ae != -3) || (uses_b && sb == 0 && be != -3));
    if (uses_a && uses_b && ae != be && vector_groups_overlap(sa, na, sb, nb)) illegal = 1'b1;
    // Widening multiply-accumulate also reads its double-width destination.
    // A narrow input overlapping it would read one register at two EEWs.
    if (mv && f6 >= 6'h3c && (vector_groups_overlap(
            da, nd, sa, na
        ) || (uses_b && vector_groups_overlap(
            da, nd, sb, nb
        ))))
      illegal = 1'b1;
    if (!red && !scalar_move) begin
      if (uses_a) illegal |= vector_overlap_illegal(da, nd, de, sa, na, ae, am);
      if (uses_b) illegal |= vector_overlap_illegal(da, nd, de, sb, nb, be, bm);
    end
    if ((gather || slideup || compress || scan || iota) && vector_groups_overlap(da, nd, sa, na))
      illegal = 1'b1;
    if ((gather || compress) && uses_b && vector_groups_overlap(da, nd, sb, nb)) illegal = 1'b1;
    if (scan && !vm && da == 0) illegal = 1'b1;
    if (whole) begin
      nd = sb + 1;
      illegal = vt[8] || sew > 3 || ml == -4 || (ml < sew - 3) ||
          !(sb == 0 || sb == 1 || sb == 3 || sb == 7) ||
          ((da & (nd - 1)) != 0) || ((sa & (nd - 1)) != 0);
    end
    if (insn[6:0] == 7'h77 || vector_crypto_ok(insn))
      vector_arith_illegal = vector_crypto_illegal(vt, insn, vlen, vl, vstart);
    else vector_arith_illegal = vector_fp_ok(insn) ? vector_fp_illegal(vt, insn) : illegal;
  endfunction

  function automatic logic [1:0] vector_restart_ok(input logic [31:0] insn);
    logic [5:0] f;
    logic [2:0] form_code;
    f = insn[31:26];
    form_code = insn[14:12];
    vector_restart_ok[0] = vector_dot4(insn) || ((f[5:1] == 5'b00110) && (form_code[1:0] == 2)) ||
        ((f == 6'h27) && (form_code == 3));
    vector_restart_ok[1] = insn[19:15] == 0;
  endfunction

  function automatic logic [2:0] vector_exception_checks(input from_id_to_ex_t d,
                                                         input logic vector_enabled);
    logic arithmetic, extract_int, extract_fp, restart_forbidden;
    arithmetic = (d.instruction_operation == riscv_pkg::VARITH) ||
        (d.instruction_operation == riscv_pkg::VARITH_X) ||
        (vector_enabled && ((d.instruction_operation == riscv_pkg::VARITH_F) ||
                            (d.instruction_operation == riscv_pkg::VARITH_C)));
    extract_int = d.instruction_operation == riscv_pkg::VTOX;
    extract_fp = vector_enabled && (d.instruction_operation == riscv_pkg::VTOF);
    restart_forbidden =
        (arithmetic && !(vector_enabled && ((d.instruction_operation == riscv_pkg::VARITH_C) ||
          vector_dot4(d.insn_bits) ||
        ((d.insn_bits[31:27] == 5'b00110) && (d.insn_bits[13:12] == 2'b10)))) &&
        !(d.insn_bits[14:12] == 3'b011 && d.insn_bits[31:26] == 6'h27)) ||
        (extract_int && d.insn_bits[19:15] != 0);
    vector_exception_checks = {
      restart_forbidden, arithmetic || extract_fp, arithmetic || extract_int || extract_fp
    } & {3{!d.is_fetch_fault && !d.is_illegal_instruction}};
  endfunction
endpackage
