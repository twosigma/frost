/*
 *    Copyright (c) 2026 John Goodacre.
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

// Reference for the rvy_bounds_equiv and rvy_cap_equiv targets: the RV64Y
// capability format and the capability-manipulation operations, written from
// the riscv-cheri specification (v0.9.10.1, src/cheri) and, where the
// specification leaves the arithmetic to its model, from the Sail model
// (sail-riscv model/cheri/cheri_cap_common.sail). It is written independently
// of riscv_pkg: a signed exponent, one wide sum for each bound, the operations
// in the order the sources give them, and no precomputed terms. The
// configuration is Zylg, purecap unless FROST_RVY_HYBRID is defined, which
// adds Zyhybrid (riscv-hybrid-integration.adoc): without it the P bit is
// reserved, with it P is the pointer mode. The reference reads the define
// itself, not riscv_pkg.
package rvy_cap_reference;

`ifdef FROST_RVY_HYBRID
  localparam bit RefZyhybrid = 1'b1;
`else
  localparam bit RefZyhybrid = 1'b0;
`endif

  // The Infinite capability ("Infinite Capability Encoding"): SDP and AP all
  // set, global, unsealed, E = CAP_MAX_E, T = B = 0. With Zyhybrid a root
  // granting X resets in Integer Pointer Mode, P = 1.
  localparam logic [63:0] RefRootMeta = {4'hF, 7'd0, 8'hFF, RefZyhybrid, 1'b1, 43'd0};

  // ---------------------------------------------------------------------------
  // Integrity
  // ---------------------------------------------------------------------------
  // A capability fails integrity if its bounds are malformed
  // (rvy64-encoding.adoc, "Malformed Capability Bounds"), a reserved bit is
  // set ("Capability-Encoding Format": bits 59:53 and 42:28, and P, bit 44,
  // which is reserved zero without Zyhybrid), or its permissions are a
  // combination the permission rules exclude (riscv-cheri.adoc, permission
  // rules base-1 to base-3; zylevels1.adoc, rules 1 and 2; with Zyhybrid,
  // rule Zyhybrid-1). Sail: capIsMalformed.
  function automatic logic ref_mal(input logic [63:0] meta);
    logic ef;
    logic signed [7:0] e;
    logic [13:0] b;
    logic mal_bounds, mal_reserved, mal_perms;
    logic pc, pw, pr, px, pasr, plm, plg, psl;
    ef = meta[26];
    e = ef ? 8'sd0 : 8'sd52 - $signed({2'b00, meta[16:14], meta[2:0]});
    b = {meta[13:3], ef ? meta[2:0] : 3'b000};
    // malformedMSB = (E == CAP_MAX_E && B != 0) || (E == CAP_MAX_E - 1 && B[MW - 1] != 0)
    // malformedLSB = (E < 0)
    // malformed    = !EF && (malformedMSB || malformedLSB)
    mal_bounds = !ef && (((e == 8'sd52) && (b != 14'd0)) || ((e == 8'sd51) && b[13]) ||
                         (e < 8'sd0));
    mal_reserved = (meta[59:53] != 7'd0) || (meta[42:28] != 15'd0) || (meta[44] && !RefZyhybrid);
    // AP bit i is metadata bit 45 + i: C, W, R, X, ASR, LM, LG, SL.
    {psl, plg, plm, pasr, px, pr, pw, pc} = meta[52:45];
    mal_perms = (pc && !pr && !pw)  // base-1: C needs R or W
    || (plm && !(pc && pr))  // base-2: LM needs C and R
    || (pasr && !px)  // base-3: ASR needs X
    || (plg && !(pc && pr))  // Zylg-1: LG needs C and R
    || (psl && !(pc && pw))  // Zylg-2: SL needs C and W
    || (RefZyhybrid && meta[44] && !px);  // Zyhybrid-1: Integer Pointer Mode needs X
    ref_mal = mal_bounds || mal_reserved || mal_perms;
  endfunction

  // ---------------------------------------------------------------------------
  // Bounds decode
  // ---------------------------------------------------------------------------
  // rvy64-encoding.adoc "Calculation of Variables", "Format of the Bounds",
  // "Correction Factors" and "Top Bound Address MSB Correction"; Sail:
  // getCapBoundsBits. A malformed capability decodes to base 0 and top 0.
  typedef struct packed {
    logic        mal;
    logic [63:0] base;
    logic [64:0] top;
    // The intermediate values, for the derived-field checks.
    logic [5:0]  e;
    logic [13:0] t;
    logic [13:0] r;
    logic        t_hi;
    logic        b_hi;
  } ref_bounds_t;

  function automatic ref_bounds_t ref_decode(input logic [63:0] addr, input logic [63:0] meta);
    logic ef;
    logic signed [7:0] e;
    logic [2:0] t_lo3, b_lo3;
    logic [ 1:0] lmsb;
    logic [11:0] t12;
    logic [13:0] b, t, r, a_mid;
    logic lcout, a_hi, b_hi, t_hi;
    logic signed [2:0] cb, ct;
    logic [5:0] eu;
    logic [191:0] a_top, base_w, top_w;
    logic [64:0] base65, top65;
    ref_bounds_t o;
    ef = meta[26];
    if (ef) begin
      e = 8'sd0;
      t_lo3 = meta[16:14];
      b_lo3 = meta[2:0];
      lmsb = 2'd0;
    end else begin
      e = 8'sd52 - $signed({2'b00, meta[16:14], meta[2:0]});
      t_lo3 = 3'b000;
      b_lo3 = 3'b000;
      lmsb = 2'd1;
    end
    t12 = {meta[25:17], t_lo3};
    b = {meta[13:3], b_lo3};
    lcout = (t12 < b[11:0]);
    // T[MW - 1:MW - 2] = B[MW - 1:MW - 2] + LCout + LMSB
    t = {b[13:12] + {1'b0, lcout} + lmsb, t12};
    // The exponent of a well-formed capability is 0 to 52.
    eu = e[5:0];
    a_mid = 14'(addr >> eu);  // A = a[E + MW - 1:E]
    r = b - 14'h1000;  // R = B - 2^(MW - 2)
    a_hi = (a_mid < r);
    b_hi = (b < r);
    t_hi = (t < r);
    cb = $signed({2'b00, b_hi}) - $signed({2'b00, a_hi});
    ct = $signed({2'b00, t_hi}) - $signed({2'b00, a_hi});
    a_top = 192'(addr) >> (eu + 7'd14);
    base_w = ((a_top + 192'($signed(cb))) << (eu + 7'd14)) | (192'(b) << eu);
    top_w = ((a_top + 192'($signed(ct))) << (eu + 7'd14)) | (192'(t) << eu);
    base65 = base_w[64:0];
    top65 = top_w[64:0];
    // if ((E < (CAP_MAX_E - 1)) && (top[XLEN:XLEN - 1] - {0b0, base[XLEN - 1]}) >= 0b10)
    //     top[XLEN] = !top[XLEN]
    if ((e < 8'sd51) && ((top65[64:63] - {1'b0, base65[63]}) > 2'b01)) top65[64] = !top65[64];
    o.mal = ref_mal(meta);
    o.base = o.mal ? 64'd0 : base65[63:0];
    o.top = o.mal ? 65'd0 : top65;
    o.e = eu;
    o.t = t;
    o.r = r;
    o.t_hi = t_hi;
    o.b_hi = b_hi;
    return o;
  endfunction

  // ---------------------------------------------------------------------------
  // Representable Range check
  // ---------------------------------------------------------------------------
  // rvy64-encoding.adoc "Representable Range Check": address a2 is in the
  // representable range of (a, meta) if the same metadata decodes to the same
  // bounds at both addresses. Sail: setCapAddr (capBoundsEqual, false when
  // either decode is malformed).
  function automatic logic ref_rep(input logic [63:0] a, input logic [63:0] a2,
                                   input logic [63:0] meta);
    ref_bounds_t d1, d2;
    d1 = ref_decode(a, meta);
    d2 = ref_decode(a2, meta);
    return !d1.mal && !d2.mal && (d1.base == d2.base) && (d1.top == d2.top);
  endfunction

  // ---------------------------------------------------------------------------
  // Bounds encode
  // ---------------------------------------------------------------------------
  // The specification defers the encode to its model. Sail: setCapBounds, line
  // by line, including the wrap of E + 1 > CAP_MAX_E to the minimum exponent;
  // capToMetadataBits for the exponent field. Returns metadata bits 26:0.
  typedef struct packed {
    logic [26:0]       bnd;
    logic              exact;
    logic              ie;
    logic signed [7:0] e;
  } ref_setb_t;

  function automatic ref_setb_t ref_setbounds(input logic [63:0] base, input logic [64:0] top);
    logic [64:0] ext_base, length, mask_lo;
    int   clz;
    logic found;
    int   e;
    logic ie;
    logic [13:0] bbits, tbits;
    logic lost_t, lost_b, inc_e;
    logic [10:0] b_ie, t_ie, len_ie;
    logic signed [7:0] e_out;
    logic [5:0] efield;
    ref_setb_t o;
    ext_base = {1'b0, base};
    length = top - ext_base;
    // e = cap_max_E - count_leading_zeros(length[64 .. 13])
    clz = 0;
    found = 1'b0;
    for (int i = 64; i >= 13; i--) begin
      if (length[i]) found = 1'b1;
      else if (!found) clz = clz + 1;
    end
    e = 52 - clz;
    ie = (e != 0) || (length[12] == 1'b1);
    bbits = base[13:0];
    tbits = top[13:0];
    lost_t = 1'b0;
    lost_b = 1'b0;
    inc_e = 1'b0;
    b_ie = 11'd0;
    t_ie = 11'd0;
    len_ie = 11'd0;
    mask_lo = 65'd0;
    if (ie) begin
      b_ie = 11'(base >> (e + 3));
      t_ie = 11'(top >> (e + 3));
      mask_lo = (65'd1 << (e + 3)) - 65'd1;
      lost_b = (ext_base & mask_lo) != 65'd0;
      lost_t = (top & mask_lo) != 65'd0;
      if (lost_t) t_ie = t_ie + 11'd1;
      len_ie = t_ie - b_ie;
      if (len_ie[10]) begin
        inc_e  = 1'b1;
        lost_b = lost_b | b_ie[0];
        lost_t = lost_t | t_ie[0];
        b_ie   = 11'(base >> (e + 4));
        t_ie   = 11'(top >> (e + 4)) + (lost_t ? 11'd1 : 11'd0);
      end
      bbits = {b_ie, 3'b000};
      tbits = {t_ie, 3'b000};
    end
    // E = incE ? (e + 1 <= cap_max_E ? e + 1 : cap_min_E) : e, cap_min_E = 52 - 63
    if (inc_e) e_out = (e + 1 <= 52) ? 8'(e + 1) : -8'sd11;
    else e_out = 8'(e);
    efield = 6'(8'sd52 - e_out);  // to_bits(6, cap_max_E - E)
    if (ie) o.bnd = {1'b0, tbits[11:3], efield[5:3], bbits[13:3], efield[2:0]};
    else o.bnd = {1'b1, tbits[11:3], tbits[2:0], bbits[13:3], bbits[2:0]};
    o.exact = !(lost_b || lost_t);
    o.ie = ie;
    o.e = e_out;
    return o;
  endfunction

  // YAMASK (insns/cram_32bit.adoc). Sail: getRepresentableAlignmentMask, the
  // encode of [0, len) on the Infinite capability.
  function automatic logic [63:0] ref_yamask(input logic [63:0] len);
    ref_setb_t c;
    c = ref_setbounds(64'd0, {1'b0, len});
    if (c.ie) return ~((64'd1 << (c.e + 3)) - 64'd1);
    return ~64'd0;
  endfunction

  // YBNDSWI's length (insns/scbnds_32bit.adoc). Sail: encdec_ybndsw_imm.
  function automatic logic [63:0] ref_ybndswi_len(input logic [8:0] u);
    logic [12:0] l;
    if (u == 9'b0_0000_0000) l = 13'b1_0000_0000_0000;
    else if (u[8] == 1'b0) l = {5'b0_0000, u[7:0]};
    else if (u[7:5] == 3'b000) l = {5'b0_0001, u[3:0], u[4], 3'b000};
    else l = {1'b0, u[7:5], u[4:0], 4'b0000};
    return 64'(l);
  endfunction

  // ---------------------------------------------------------------------------
  // Permissions
  // ---------------------------------------------------------------------------
  // The bit field of YPERMR and YPERMC (insns/gcperm_32bit.adoc and
  // acperm_bit_field, extended by zylevels1.adoc, zylevels1_acperm_bit_field).
  // Unallocated bits of 23:0 read one; a capability failing integrity reports
  // zero in every allocated bit. Sail: packPerms, getCapPermsLegalized.
  function automatic logic [63:0] ref_pack(input logic [63:0] meta, input logic mal);
    logic [63:0] w;
    w = 64'd0;
    w[23:19] = 5'b11111;
    w[15:10] = 6'b111111;
    if (!mal) begin
      w[9:6] = meta[63:60];  // SDP
      w[16]  = meta[49];  // ASR
      w[17]  = meta[48];  // X
      w[18]  = meta[47];  // R
      w[0]   = meta[46];  // W
      w[5]   = meta[45];  // C
      w[1]   = meta[50];  // LM
      w[3]   = meta[52];  // SL
      w[2]   = meta[51];  // LG
      w[4]   = meta[43];  // G
    end
    return w;
  endfunction

  typedef struct packed {
    logic [63:0] meta;
    logic        changed;
  } ref_permc_t;

  // YPERMC (insns/acperm_32bit.adoc): pack, clear the bits rs2 selects, apply
  // the permission rules (Sail: legalizePermsAndMode, in its order), unpack.
  // A cs1 failing integrity gives AP = 0, SDP = 0 and P = 0 (acperm_32bit.adoc
  // list item 6). G is treated as a permission by YPERMC and YPERMR
  // (zylevels1.adoc, "Interaction with YPERMC and YPERMR"), and YPERMR reports
  // it 0 for such a capability, so with insn = 1, the instruction, G is 0 too
  // (Sail: YPERMC unpacks G from the legalized field). insn = 0 is the form a
  // capability load applies to the loaded value, where G follows the mask
  // alone (Sail: restrictLoadedG).
  function automatic ref_permc_t ref_ypermc(input logic [63:0] meta, input logic [63:0] rs2,
                                            input logic insn);
    logic [63:0] oldp, newp, n;
    logic r, w, c, x, lm, sl, lg, asr, g;
    logic [3:0] sdp;
    ref_permc_t o;
    n = meta;
    if (ref_mal(meta)) begin
      n[52:45] = 8'd0;
      n[63:60] = 4'd0;
      n[44] = 1'b0;
      n[43] = insn ? 1'b0 : (meta[43] & ~rs2[4]);
    end else begin
      oldp = ref_pack(meta, 1'b0);
      newp = oldp & ~rs2;
      w = newp[0];
      lm = newp[1];
      lg = newp[2];
      sl = newp[3];
      g = newp[4];
      c = newp[5];
      sdp = newp[9:6];
      asr = newp[16];
      x = newp[17];
      r = newp[18];
      if (!(r || w)) c = 1'b0;  // base-1
      if (!(c && r)) lg = 1'b0;  // Zylg-1
      if (!(c && r)) lm = 1'b0;  // base-2
      if (!(c && w)) sl = 1'b0;  // Zylg-2
      if (!x) asr = 1'b0;  // base-3
      n[52:45] = {sl, lg, lm, asr, x, r, w, c};
      // Zyhybrid-1: the mode is kept only with X; without Zyhybrid it is
      // Capability Pointer Mode.
      n[44] = RefZyhybrid && meta[44] && x;
      n[43] = g;
      n[63:60] = sdp;
    end
    o.meta = n;
    // "any bits in the AP field or SDP field were affected"
    o.changed = (n[52:45] != meta[52:45]) || (n[63:60] != meta[63:60]);
    return o;
  endfunction

  // ---------------------------------------------------------------------------
  // Zyhybrid pointer mode
  // ---------------------------------------------------------------------------
  // YMODER (insns/gcmode_32bit.adoc): 1 for Integer Pointer Mode, 0 without X
  // or for a capability failing integrity. Sail: getCapMode, which gives
  // Capability Pointer Mode for a capability failing integrity.
  function automatic logic ref_ymoder(input logic [63:0] meta);
    ref_ymoder = !ref_mal(meta) && meta[44];
  endfunction

  // YMODEW (insns/scmode_32bit.adoc): the tag cleared if the capability is
  // sealed or fails integrity; otherwise, if it grants X (AP bit 3, metadata
  // bit 48), P set to the mode. Sail: clearTagIf, then setCapMode if canX.
  // Returns {metadata, tag}.
  function automatic logic [64:0] ref_ymodew(input logic [63:0] meta, input logic tag,
                                             input logic mode);
    logic cond;
    logic [63:0] n;
    cond = meta[27] || ref_mal(meta);
    n = meta;
    if (!cond && meta[48]) n[44] = mode;
    ref_ymodew = {n, tag && !cond};
  endfunction

  // ---------------------------------------------------------------------------
  // Subset
  // ---------------------------------------------------------------------------
  // The capability subset test of YSS, YBLD and YUNSEALS (insns/scss_32bit.adoc,
  // cbld_32bit.adoc), from decoded bounds. Sail: capIsSubset(c2, c1): bounds,
  // permissions, level and reserved bits, each false when either capability
  // fails integrity.
  function automatic logic ref_subset_dec(input logic [63:0] m2, input logic [63:0] base2,
                                          input logic [64:0] top2, input logic [63:0] m1,
                                          input logic [63:0] base1, input logic [64:0] top1);
    logic mal1, mal2;
    logic bounds_subset, perms_subset, level_subset, reserved_valid;
    logic [63:0] p1, p2;
    mal1 = ref_mal(m1);
    mal2 = ref_mal(m2);
    bounds_subset = !mal1 && !mal2 && (base2 >= base1) && (top2 <= top1);
    p1 = ref_pack(m1, 1'b0);
    p2 = ref_pack(m2, 1'b0);
    perms_subset = !mal1 && !mal2 && ((p2 & p1) == p2);
    level_subset = (m2[43] <= m1[43]);
    reserved_valid = (m1[59:53] == 7'd0) && (m1[42:28] == 15'd0) && (RefZyhybrid || !m1[44]) &&
        (m2[59:53] == 7'd0) && (m2[42:28] == 15'd0) && (RefZyhybrid || !m2[44]);
    return bounds_subset && perms_subset && level_subset && reserved_valid;
  endfunction

  function automatic logic ref_subset(input logic [63:0] a2, input logic [63:0] m2,
                                      input logic [63:0] a1, input logic [63:0] m1);
    ref_bounds_t d1, d2;
    d1 = ref_decode(a1, m1);
    d2 = ref_decode(a2, m2);
    return ref_subset_dec(m2, d2.base, d2.top, m1, d1.base, d1.top);
  endfunction

  // ---------------------------------------------------------------------------
  // Capability loads and stores
  // ---------------------------------------------------------------------------
  // The authority's permissions as a load or store uses them: none when the
  // authority fails integrity. Sail: canC, canLM, canLG, canSL.
  function automatic logic [3:0] ref_auth(input logic [63:0] ameta);
    ref_auth = ref_mal(ameta) ? 4'b0000 : {ameta[45], ameta[50], ameta[51], ameta[52]};
  endfunction

  // What a load does to the capability read from memory (riscv-cheri.adoc, C
  // and LM permissions; zylevels1.adoc, LG permission). Sail: LoadCapImm, the
  // tag cleared without C, then legalizeLoadedPermissions: restrictLoadedG,
  // and legalizeLoadedArchPerms unless the loaded permissions are a reserved
  // combination, which the model leaves as they are. Returns {metadata, tag}.
  function automatic logic [64:0] ref_load_filter(input logic [63:0] meta, input logic tag,
                                                  input logic c, input logic lm, input logic lg);
    logic t, sealed, clear_wlm, clear_lg, perms_reserved;
    logic pc, pw, pr, px, pasr, plm, plg, psl;
    logic [63:0] n;
    t = tag && c;
    sealed = meta[27];
    n = meta;
    // restrictLoadedG: sealed or not.
    if (t && !lg) n[43] = 1'b0;
    {psl, plg, plm, pasr, px, pr, pw, pc} = meta[52:45];
    perms_reserved = (pc && !pr && !pw) || (plm && !(pc && pr)) || (pasr && !px) ||
        (plg && !(pc && pr)) || (psl && !(pc && pw)) || (meta[44] && !px);
    clear_wlm = t && !sealed && !lm;
    clear_lg = t && !sealed && !lg;
    if (!perms_reserved && (clear_wlm || clear_lg)) begin
      // getArchPermsLegalized: no permissions when the capability fails
      // integrity for any reason.
      if (ref_mal(meta)) {psl, plg, plm, pasr, px, pr, pw, pc} = 8'd0;
      if (clear_wlm) begin
        pw  = 1'b0;
        plm = 1'b0;
      end
      if (clear_lg) plg = 1'b0;
      if (!(pr || pw)) pc = 1'b0;
      if (!(pc && pr)) plg = 1'b0;
      if (!(pc && pr)) plm = 1'b0;
      if (!(pc && pw)) psl = 1'b0;
      if (!px) pasr = 1'b0;
      n[52:45] = {psl, plg, plm, pasr, px, pr, pw, pc};
      // setArchPerms keeps the mode (getCapMode: Capability Pointer Mode for
      // a capability failing integrity), and Zyhybrid-1 keeps it only with X.
      n[44] = RefZyhybrid && meta[44] && px;
    end
    ref_load_filter = {n, t};
  endfunction

  // The tag a store writes (zylevels1.adoc, SL permission). Sail:
  // StoreCapImm, the tag cleared without C, then legalizeSL.
  function automatic logic ref_store_tag(input logic [63:0] meta, input logic tag, input logic c,
                                         input logic sl);
    ref_store_tag = tag && c && !(!sl && !meta[43]);
  endfunction

endpackage : rvy_cap_reference
