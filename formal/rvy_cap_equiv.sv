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

// riscv_pkg's capability-manipulation helpers against rvy_cap_reference, for
// every input. One module for each group of helpers; rvy_cap_equiv.sby proves
// each as its own task.

// Representable Range check for an address increment (yrep_inc, yrep_sum, its
// form for AUIPC's precomputed sum, and yrep_add, its form without the sum
// that the integer ALU's address arithmetic uses).
// The proof is split by exponent so
// that the shifts become wiring: each class from EK_LO to EK_HI assumes a
// capability passing integrity with that exponent. Class 53 covers every
// capability failing integrity and checks that the exponent of a capability
// passing integrity is at most 52, so classes 0 to 53 cover every input.
module rvy_rep_inc_equiv #(
    parameter int EK_LO = 0,
    parameter int EK_HI = 0
) (
    input logic [63:0] a,
    input logic [63:0] inc,
    input logic [63:0] meta
);
  riscv_pkg::ydrv_t d;
  logic [63:0] sum;
  logic impl, impl_sum, impl_add, ref_r;
  assign d = riscv_pkg::yderive(meta);
  assign sum = a + inc;
  assign impl = riscv_pkg::yrep_inc(a, inc, sum, d);
  assign impl_sum = riscv_pkg::yrep_sum(a, inc, sum, d);
  assign impl_add = riscv_pkg::yrep_add(a, inc, d);
  assign ref_r = rvy_cap_reference::ref_rep(a, sum, meta);
  for (genvar ek = EK_LO; ek <= EK_HI; ek++) begin : gen_class
    if (ek > 52) begin : gen_malformed
      always_comb begin
        p_exponent_range : assert (d.malformed || d.e <= 6'd52);
        if (d.malformed) begin
          p_malformed_not_representable : assert (!impl && !ref_r);
          p_sum_malformed_not_representable : assert (!impl_sum);
          p_add_malformed_not_representable : assert (!impl_add);
        end
      end
    end else begin : gen_exponent
      always_comb begin
        if (!d.malformed && d.e == 6'(ek)) begin
          p_representable : assert (impl == ref_r);
          p_sum_representable : assert (impl_sum == ref_r);
          p_add_representable : assert (impl_add == ref_r);
        end
      end
    end
  end
endmodule : rvy_rep_inc_equiv

// Representable Range check for a replaced address (yrep_set, used by YADDRW),
// split by exponent as above.
module rvy_rep_set_equiv #(
    parameter int EK_LO = 0,
    parameter int EK_HI = 0
) (
    input logic [63:0] a,
    input logic [63:0] b,
    input logic [63:0] meta
);
  riscv_pkg::ydrv_t d;
  logic impl, ref_r;
  assign d = riscv_pkg::yderive(meta);
  assign impl = riscv_pkg::yrep_set(a, b, d);
  assign ref_r = rvy_cap_reference::ref_rep(a, b, meta);
  for (genvar ek = EK_LO; ek <= EK_HI; ek++) begin : gen_class
    if (ek > 52) begin : gen_malformed
      always_comb begin
        if (d.malformed) begin
          p_malformed_not_representable : assert (!impl && !ref_r);
        end
      end
    end else begin : gen_exponent
      always_comb begin
        if (!d.malformed && d.e == 6'(ek)) begin
          p_representable : assert (impl == ref_r);
        end
      end

      // A vectored trap CSR stores the aligned base plus one. Check
      // the mode bit for every old address, base and threshold, even
      // if the last vector wraps. Exponents >= 50 cover all addresses.
      if (ek < 50) begin : gen_vector
        logic [63:0] vector_base, vector_last;
        riscv_pkg::ydrv_t fields;
        always_comb begin
          vector_base = {b[63:2], 2'b00};
          vector_last = vector_base + 64'(4 * riscv_pkg::MieLcofBit);
          fields = '0;
          fields.e = 6'(ek);
          fields.r = meta[riscv_pkg::YMW-1:0];
          if (riscv_pkg::yrep_set(
                  a, vector_base, fields
              ) && riscv_pkg::yrep_set(
                  a, vector_last, fields
              )) begin
            p_vector_mode_representable :
            assert (riscv_pkg::yrep_set(a, vector_base + 64'd1, fields));
          end
        end
      end
    end
  end
endmodule : rvy_rep_set_equiv

// The bounds encode (ysb_e, ysetbounds), its exactness, YAMASK and YBNDSWI's
// length, for every base, length and immediate.
module rvy_setb_equiv (
    input logic [63:0] base,
    input logic [63:0] len,
    input logic [ 8:0] imm
);
  logic [64:0] top;
  riscv_pkg::ysetb_t sb, sb0;
  rvy_cap_reference::ref_setb_t rb;
  assign top = {1'b0, base} + {1'b0, len};
  assign sb  = riscv_pkg::ysetbounds(base, len, top, riscv_pkg::ysb_e(len));
  assign rb  = rvy_cap_reference::ref_setbounds(base, top);
  assign sb0 = riscv_pkg::ysetbounds(64'd0, len, {1'b0, len}, riscv_pkg::ysb_e(len));
  always_comb begin
    p_bounds_field : assert (sb.bnd == rb.bnd);
    p_exact : assert (sb.exact == rb.exact);
    p_internal_exponent : assert (sb.ie == rb.ie);
    p_yamask : assert (riscv_pkg::yamask(sb0) == rvy_cap_reference::ref_yamask(len));
    p_ybndswi_len : assert (riscv_pkg::ybndswi_len(imm) == rvy_cap_reference::ref_ybndswi_len(imm));
  end
endmodule : rvy_setb_equiv

// YPERMR's bit field and permission reduction, as the YPERMC instruction
// (ypermc_insn) and as the form a capability load applies (ypermc), for every
// metadata word and mask. In the hybrid build also YMODER and YMODEW, with
// rs2[0] as the mode and rs2[1] as the capability tag.
module rvy_perm_equiv (
    input logic [63:0] meta,
    input logic [63:0] rs2
);
  riscv_pkg::ydrv_t d;
  riscv_pkg::ypermc_t impl_insn, impl_load;
  rvy_cap_reference::ref_permc_t ref_insn, ref_load;
  assign d = riscv_pkg::yderive(meta);
  assign impl_insn = riscv_pkg::ypermc_insn(meta, d.malformed, rs2);
  assign ref_insn = rvy_cap_reference::ref_ypermc(meta, rs2, 1'b1);
  assign impl_load = riscv_pkg::ypermc(meta, d.malformed, rs2);
  assign ref_load = rvy_cap_reference::ref_ypermc(meta, rs2, 1'b0);
`ifdef FROST_RVY_HYBRID
  riscv_pkg::ymt_t impl_mw;
  assign impl_mw = riscv_pkg::ymodew(meta, rs2[1], d.malformed, rs2[0]);
  always_comb begin
    p_ymoder : assert (riscv_pkg::ymoder(meta, d.malformed) == rvy_cap_reference::ref_ymoder(meta));
    p_ymodew :
    assert ({impl_mw.meta, impl_mw.ctag} == rvy_cap_reference::ref_ymodew(meta, rs2[1], rs2[0]));
  end
`endif
  always_comb begin
    p_perms_word :
    assert (riscv_pkg::yperms_word(
        meta, d.malformed
    ) == rvy_cap_reference::ref_pack(
        meta, rvy_cap_reference::ref_mal(meta)
    ));
    p_ypermc_meta : assert (impl_insn.meta == ref_insn.meta);
    p_ypermc_changed : assert (impl_insn.changed == ref_insn.changed);
    p_load_form_meta : assert (impl_load.meta == ref_load.meta);
    p_load_form_changed : assert (impl_load.changed == ref_load.changed);
    // A capability failing integrity loses G through the instruction.
    if (d.malformed) begin
      p_ypermc_malformed_clears_g : assert (!impl_insn.meta[riscv_pkg::YMetaG]);
    end
    // The result has P set only with Zyhybrid, and then only with X.
    p_ypermc_p_clear :
    assert (!impl_insn.meta[riscv_pkg::YMetaP] ||
            (rvy_cap_reference::RefZyhybrid && impl_insn.meta[riscv_pkg::YMetaX]));
  end
endmodule : rvy_perm_equiv

// The subset test of YSS, YBLD and YUNSEALS (ysubset_dec) from decoded
// bounds. ysubset is ysubset_dec over ybounds of each operand, and
// rvy_bounds_equiv proves ybounds equal to the reference decode for every
// capability, so here the decoded bounds are free inputs: any base and any
// 65-bit top for a capability passing integrity, and base 0, top 0 and
// invalid for one failing it, which is what the decode returns.
module rvy_subset_equiv (
    input logic [63:0] m1,
    input logic [63:0] base1,
    input logic [64:0] top1,
    input logic [63:0] m2,
    input logic [63:0] base2,
    input logic [64:0] top2
);
  riscv_pkg::ybounds_t b1, b2;
  logic mal1, mal2;
  assign mal1 = rvy_cap_reference::ref_mal(m1);
  assign mal2 = rvy_cap_reference::ref_mal(m2);
  assign b1   = {mal1 ? 65'd0 : top1, mal1 ? 64'd0 : base1, !mal1};
  assign b2   = {mal2 ? 65'd0 : top2, mal2 ? 64'd0 : base2, !mal2};
  always_comb begin
    p_subset :
    assert (riscv_pkg::ysubset_dec(
        b2, m2, b1, m1
    ) == rvy_cap_reference::ref_subset_dec(
        m2, b2.base, b2.top, m1, b1.base, b1.top
    ));
  end
endmodule : rvy_subset_equiv

// The capability memory helpers: the authority's permissions (yauth_of), the
// load filter (yload_filter) and the stored tag (ystore_tag). The filter is
// proved equal to the reference for every loaded value that does not have its
// tag set while failing integrity. No operation grants a tag to such a value,
// so memory cannot hold one; for it the filter applies YPERMC's reduction
// (no permissions, no SDP), where the reference model keeps more, and the
// proof shows the filter's result never has more than the reference's.
module rvy_ldst_equiv (
    input logic [63:0] meta,
    input logic        tag,
    input logic [63:0] ameta,
    input logic [ 3:0] perms
);
  riscv_pkg::yauth_t a, fa;
  riscv_pkg::ydrv_t        ad;
  riscv_pkg::ymt_t         f;
  logic             [63:0] ref_meta;
  logic                    ref_tag;
  assign ad = riscv_pkg::yderive(ameta);
  assign a = riscv_pkg::yauth_of(ameta, ad.malformed);
  assign fa = perms;
  assign f = riscv_pkg::yload_filter(meta, tag, fa);
  assign {ref_meta, ref_tag} = rvy_cap_reference::ref_load_filter(
      meta, tag, perms[3], perms[2], perms[1]
  );
  always_comb begin
    p_authority : assert (a == rvy_cap_reference::ref_auth(ameta));
    p_load_tag : assert (f.ctag == ref_tag);
    if (!(tag && rvy_cap_reference::ref_mal(meta))) begin
      p_load_meta : assert (f.meta == ref_meta);
    end else begin
      // Bounds, type and reserved bits are untouched; nothing is gained,
      // P included.
      p_load_malformed_rest :
      assert ((f.meta[59:53] == meta[59:53]) && (f.meta[42:0] == meta[42:0]) &&
              !(f.meta[44] && !meta[44]));
      p_load_malformed_perms :
      assert ((f.meta[52:45] & ~ref_meta[52:45]) == '0 && (f.meta[63:60] & ~meta[63:60]) == '0);
      p_load_malformed_g : assert (f.meta[43] == ref_meta[43]);
    end
    p_store_tag :
    assert (riscv_pkg::ystore_tag(
        meta, tag, fa
    ) == rvy_cap_reference::ref_store_tag(
        meta, tag, perms[3], perms[0]
    ));
  end
endmodule : rvy_ldst_equiv

// Top of every rvy_cap_equiv.sby task: GROUP selects the group proved, and the
// free inputs are shared between the groups.
module rvy_cap_equiv #(
    parameter int GROUP = 0,  // 0 perm, 1 setb, 2 subset, 3 rep_inc, 4 rep_set, 5 ldst
    parameter int EK_LO = 0,
    parameter int EK_HI = 0
) (
    input logic [64:0] in0,
    input logic [64:0] in1,
    input logic [64:0] in2,
    input logic [64:0] in3,
    input logic [64:0] in4,
    input logic [64:0] in5
);
  if (GROUP == 0) begin : gen_perm
    rvy_perm_equiv u_equiv (
        .meta(in0[63:0]),
        .rs2 (in1[63:0])
    );
  end else if (GROUP == 1) begin : gen_setb
    rvy_setb_equiv u_equiv (
        .base(in0[63:0]),
        .len (in1[63:0]),
        .imm (in2[8:0])
    );
  end else if (GROUP == 2) begin : gen_subset
    rvy_subset_equiv u_equiv (
        .m1   (in0[63:0]),
        .base1(in1[63:0]),
        .top1 (in2),
        .m2   (in3[63:0]),
        .base2(in4[63:0]),
        .top2 (in5)
    );
  end else if (GROUP == 3) begin : gen_rep_inc
    rvy_rep_inc_equiv #(
        .EK_LO(EK_LO),
        .EK_HI(EK_HI)
    ) u_equiv (
        .a   (in0[63:0]),
        .inc (in1[63:0]),
        .meta(in2[63:0])
    );
  end else if (GROUP == 5) begin : gen_ldst
    rvy_ldst_equiv u_equiv (
        .meta (in0[63:0]),
        .tag  (in1[0]),
        .ameta(in2[63:0]),
        .perms(in3[3:0])
    );
  end else begin : gen_rep_set
    rvy_rep_set_equiv #(
        .EK_LO(EK_LO),
        .EK_HI(EK_HI)
    ) u_equiv (
        .a   (in0[63:0]),
        .b   (in1[63:0]),
        .meta(in2[63:0])
    );
  end
endmodule : rvy_cap_equiv
