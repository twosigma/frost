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

// Two dependent retirements through the production VIQ. Repeat its issue
// pins on a crypto executor with an explicit registered pre-write VRF.
// Evaluate the architectural group on the read edge, two clocks before
// the physical core launch. This shadow is current by the next legal read.
module vec_crypto_bypass_formal #(
    parameter int VLEN = 128,
    parameter bit COVER_MODE = 0,
    // Split the example searches while keeping one concrete datapath.
    parameter int COVER_FAMILY = 0,
    localparam bit ShortPairs = COVER_MODE && COVER_FAMILY == 3,
    localparam bit FirstKey = COVER_MODE && COVER_FAMILY == 4,
    localparam bit InteriorKey = COVER_MODE && COVER_FAMILY == 5,
    localparam bit LongPair = COVER_MODE && COVER_FAMILY == 6,
    localparam bit NoDest = COVER_MODE && COVER_FAMILY == 7,
    localparam bit AllAes = !COVER_MODE || COVER_FAMILY == 0 || COVER_FAMILY == 1,
    // Family 2 keeps the full selector for shared goals.
    localparam bit AesOnly = (COVER_MODE && COVER_FAMILY == 1) ||
        ShortPairs || FirstKey || InteriorKey || LongPair || NoDest,
    localparam int BypW = (VLEN == 128) ? 128 : 256
) (
    input logic clk,
    input logic [BypW-1:0] raw_aes,
    other_aes,
    raw_gh,
    other_gh,
    input logic [255:0] raw_sha,
    other_sha,
    input logic [BypW-1:0] raw_cl,
    other_cl,
    input logic [1:0] raw_lmul,
    input logic [2:0] raw_kind,
    input logic [4:0] raw_gap,
    input logic [15:0] raw_vl,
    input logic [63:0] raw_key,
    input logic [31:0][VLEN-1:0] raw_seed,
    input logic [4:0] raw_watch_r,
    input logic [2:0] raw_key_off,
    input logic [VLEN-1:0] raw_watch_seed,
    input logic [VLEN/8-1:0] raw_v0_mask,
    input logic [2:0][VLEN-1:0] raw_free_rd,
    input logic raw_reverse,
    raw_masked,
    raw_high,
    input logic [1:0] raw_dependency
);
  localparam int Bytes = VLEN / 8;
  logic [7:0] cycle = 0;
  // The instruction pair is a single symbolic transaction sampled on
  // reset. Keep every choice, including the actual scalar key, live.
  logic [1:0] saved_lmul;
  wire  [1:0] held_lmul = cycle == 0 ? raw_lmul : saved_lmul;
  always @(posedge clk) if (cycle == 0) saved_lmul <= raw_lmul;
  logic [2:0] saved_kind;
  wire  [2:0] held_kind = cycle == 0 ? raw_kind : saved_kind;
  always @(posedge clk) if (cycle == 0) saved_kind <= raw_kind;
  logic [4:0] saved_gap;
  wire  [4:0] held_gap = cycle == 0 ? raw_gap : saved_gap;
  always @(posedge clk) if (cycle == 0) saved_gap <= raw_gap;
  logic [15:0] saved_vl;
  wire  [15:0] held_vl = cycle == 0 ? raw_vl : saved_vl;
  always @(posedge clk) if (cycle == 0) saved_vl <= raw_vl;
  logic [63:0] saved_key;
  wire  [63:0] held_key = cycle == 0 ? raw_key : saved_key;
  always @(posedge clk) if (cycle == 0) saved_key <= raw_key;
  logic saved_reverse;
  wire  held_reverse = cycle == 0 ? raw_reverse : saved_reverse;
  always @(posedge clk) if (cycle == 0) saved_reverse <= raw_reverse;
  logic saved_masked;
  wire  held_masked = cycle == 0 ? raw_masked : saved_masked;
  always @(posedge clk) if (cycle == 0) saved_masked <= raw_masked;
  logic saved_high;
  wire  held_high = cycle == 0 ? raw_high : saved_high;
  always @(posedge clk) if (cycle == 0) saved_high <= raw_high;
  logic [1:0] saved_dependency;
  wire  [1:0] held_dependency = cycle == 0 ? raw_dependency : saved_dependency;
  always @(posedge clk) if (cycle == 0) saved_dependency <= raw_dependency;
  logic [4:0] saved_watch_r;
  wire  [4:0] watch_r = cycle == 0 ? raw_watch_r : saved_watch_r;
  always @(posedge clk) if (cycle == 0) saved_watch_r <= raw_watch_r;
  // The cover goals concern issue, bypass selection and retirement.
  // Keep the full seed and scalar input symbolic for the data checks.
  wire [63:0] key = COVER_MODE ? '0 : held_key;
  wire [31:0][VLEN-1:0] seed = COVER_MODE ? '0 : raw_seed;

  // Choose one pair of transactions on the reset edge. The GHASH pairs
  // read all three producer ports at issue spacings of four through nine
  // cycles. AES pairs cover two through five and ten. SHA-256 pairs cover four
  // and five. SHA-512 pairs cover four through eight at VLEN >= 256 and
  // eight through ten at VLEN=128. Carry-less, broadcast-key and
  // non-destructive WAW pairs cover the remaining streaming and bypass paths.
  logic [4:0] saved;
  if (COVER_MODE) always @(posedge clk) if (cycle == 0) saved <= held_gap;
  wire [4:0] choice = cycle == 0 ? held_gap : saved;
  // VLEN 256 checks four short pairs together. The long pair, each
  // broadcast key and the non-destructive write use one example each.
  // Keep the full selector for the shared LMUL and lane checks.
  localparam logic [3:0][4:0] ShortExamples = {5'd26, 5'd25, 5'd16, 5'd5};
  localparam logic [4:0] LongExample = 5'd4;
  localparam logic [4:0] FirstExample = 5'd6;
  localparam logic [4:0] NoDestExample = 5'd14;
  localparam logic [4:0] InteriorExample = 5'd27;
  localparam logic [7:0][4:0] AesExamples = {5'd27, 5'd26, 5'd25, 5'd16, 5'd14, 5'd6, 5'd5, 5'd4};
  wire [4:0] example = ShortPairs ? ShortExamples[choice[1:0]] :
      LongPair ? LongExample : FirstKey ? FirstExample :
      NoDest ? NoDestExample : InteriorKey ? InteriorExample :
      AesOnly ? AesExamples[choice[2:0]] : choice;
  wire [2:0] kind = !COVER_MODE ? held_kind :
      (example <= 3 || example == 17 || example == 18) ? 3'd1 :
      (example <= 5 || example == 16 || example == 25 || example == 26) ? 3'd0 :
      (example == 6 || example == 27) ? 3'd4 :
      (example <= 9 || example == 19 || example == 23) ? 3'd3 :
      (example == 20 || example == 24) ? 3'd6 :
      example == 14 ? 3'd5 : 3'd2;
  wire [1:0] lmul = !COVER_MODE ? held_lmul :
      (example == 2 || example == 3 || example == 17 || example == 18) ? 2'd2 :
      (example == 27 || example == 4 || example == 7 || example == 8 || example == 9 ||
       example == 19 || example == 20 || example == 23 || example == 24) ? 2'd1 :
      (example == 12 || example == 13) ? 2'd3 : 2'd0;
  wire [15:0] vl = !COVER_MODE ? held_vl :
      (example == 2 || example == 3 || example == 17 || example == 18) ?
          ((VLEN == 512) ? 16'd32 : 16'd16) :
      example == 27 ? 16'(VLEN / 16) :
      example == 4 ? 16'd8 :
      (example == 20 || example == 24) ? ((VLEN >= 256) ? 16'd12 : 16'd4) :
      (example <= 6 || example == 14 || example == 16 || example == 25 || example == 26) ? 16'd4 :
      (example == 7 || example == 23) ? ((VLEN == 512) ? 16'd8 : 16'd4) :
      (example <= 9 || example == 19) ? 16'd4 :
      example == 12 ? ((VLEN == 512) ? 16'd8 : 16'd2) : 16'd2;
  wire [4:0] gap = !COVER_MODE ? held_gap :
      example == 25 ? 5'd1 : example == 26 ? 5'd2 :
      (example == 1 || example == 11 || example == 16 || example == 23 || example == 24) ? 5'd3 :
      (example == 2 || (example == 8 && VLEN != 128) || example == 21) ? 5'd4 :
      (example == 3 || (example == 9 && VLEN != 128) || example == 22) ? 5'd5 :
      (example == 12 || example == 17 || example == 19) ? 5'd6 :
      (example == 18 || (example == 8 && VLEN == 128)) ? 5'd7 :
      (example == 4 || (example == 9 && VLEN == 128)) ? 5'd8 : 5'd0;
  wire [1:0] dependency = COVER_MODE ?
      ((example >= 13 && example <= 15) ? 2'd0 : 2'd3) : held_dependency;
  wire reverse = COVER_MODE ? (example == 11 || example == 22) : held_reverse;
  wire masked = COVER_MODE ? example == 13 : held_masked;
  wire high = COVER_MODE ? (example == 10 || example == 12) : held_high;
  // A broadcast can select any single register in the producer group.
  // Example 27 writes both m2 registers and reads the key from v17.
  logic [2:0] saved_key_off;
  always @(posedge clk) if (cycle == 0) saved_key_off <= raw_key_off;
  wire [2:0] key_off = COVER_MODE ? 3'(example == 27) :
      ((cycle == 0 ? raw_key_off : saved_key_off) & ((3'd1 << lmul) - 3'd1));
  wire [4:0] key_reg = 5'd16 + 5'(key_off);
  // Hold the symbolic transaction across all phases, including retirement.
  // read_slang leaves undriven anyconst wires free to change each cycle.
  always @(posedge clk)
    if (cycle != 0)
      assume ($stable(
          {lmul, kind, gap, vl, key, reverse, masked, high, dependency, watch_r, key_off}
      ));

  wire rst = cycle == 0;
  wire carry = kind == 2;
  wire sha512 = kind == 3;
  wire sha256 = kind == 6;
  wire sha = sha512 || sha256;
  wire broadcast = kind == 4;
  wire aes_op = kind == 0 || broadcast || kind == 5;
  wire dual = (sha256 || aes_op || kind == 1) && (VLEN >= 256);
  wire wide_256 = (VLEN >= 256);
  wire nodest = carry || (kind == 5);
  wire wide = sha512 || carry;
  wire split = sha512 && VLEN == 128;
  wire [8:0] vt = {4'b0, wide ? 2'd3 : 2'd2, 1'b0, lmul};
  logic [1:0] issued;
  wire [31:0] word = carry ? {5'b00110,high,!masked,5'd8,5'd24,reverse ? 3'd6 : 3'd2,5'd16,7'h57} :
                     sha ? 32'hb68c2877 : kind==1 ? 32'hb28c2877 :
                     broadcast ? 32'ha6812877 : kind==5 ? 32'h8a80a877 : 32'ha2812877;
  // With equal LMUL, v0, v8, v16 and v24 are aligned even for m8. A
  // broadcast key must be disjoint from the consumer's own destination,
  // and SHA-2 destinations must not overlap either source group.
  wire raw_a = dependency[0];
  wire raw_b = (kind == 1 || sha || (carry && !reverse)) && dependency[1];
  wire key_hazard = broadcast && raw_a;
  wire waw_only = nodest && !raw_a && !raw_b && !(carry && masked);
  wire [4:0] c_vd = key_hazard ? 5'd24 : (sha && (raw_a || raw_b)) ? 5'd0 : 5'd16;
  wire [31:0] consumer = {
    word[31:25],
    key_hazard ? key_reg : raw_a ? 5'd16 : word[24:20],
    raw_b ? 5'd16 : word[19:15],
    word[14:12],
    c_vd,
    word[6:0]
  };
  wire retire = cycle == 5 || cycle == 6 + gap;
  vec_unit #(
      .VLEN(VLEN)
  ) viq (
      .i_clk(clk),
      .i_rst(rst),
      .i_fatal_stop('0),
      .i_alloc(cycle == 1 || cycle == 2),
      .i_alloc_tag(cycle[4:0]),
      .i_alloc_is_varith(1'b1),
      .i_alloc_fault('0),
      .i_alloc_is_vtox('0),
      .i_alloc_is_vmem('0),
      .i_alloc_is_vload('0),
      .i_alloc_is_vcfg('0),
      .i_alloc_vtype(vt),
      .i_alloc_vmt_idx('0),
      .i_alloc_insn(cycle == 2 ? consumer : word),
      .i_alloc_2('0),
      .i_alloc_tag_2('0),
      .i_commit_valid(retire),
      .i_commit_tag(cycle == 5 ? 1 : 2),
      .i_commit_exception('0),
      .i_commit_value(key),
      .i_vcfg_commit_valid('0),
      .i_vl(vl),
      .i_vtype(vt),
      .i_vstart('0),
      .i_vxrm('0),
      .i_frm('0),
      .i_alloc_is_vfscalar('0),
      .i_fp_read_data('0),
      .i_head_tag(cycle < 5 ? 1 : 2),
      .i_rob_empty(1'b1),
      .i_head_safe('0),
      .i_flush_all('0),
      .i_flush_spec('0),
      .i_flush_en('0),
      .i_flush_tag('0),
      .i_csr_wb_pending('0),
      .i_sq_committed_empty('0),
      .i_int_take_armed('0),
      .i_rf_read_data('0),
      .i_translate('0),
      .i_eff_priv_u('0),
      .i_sum('0),
      .i_mxr('0),
      .i_pm_mode(riscv_pkg::pm_mode_t'(0)),
      .i_tlb_invalidate('0),
      .i_walk_req_ready('0),
      .i_walk_resp_valid('0),
      .i_walk_resp('0),
      .i_lc_req_ready('0),
      .i_lc_resp_valid('0),
      .i_lc_resp_id('0),
      .i_lc_resp_data('0),
      .i_lc_resp_error('0),
      .i_unc_port_ready('0),
      .i_unc_resp_valid('0),
      .i_unc_resp_data('0),
      .i_unc_resp_error('0),
      .i_grant(1'b1)
  );
  logic [3:0][4:0] addr;
  logic [3:0][VLEN-1:0] pipe, rd;
  logic [VLEN-1:0] watch_phys, watch_arch;
  logic [VLEN/8-1:0] v0_mask;
  logic we, idle;
  logic [VLEN-1:0] data;
  logic [Bytes-1:0] be;
  logic [4:0] wa;
  vec_crypto_exec #(
      .VLEN(VLEN),
      .VRF_REG_DATA(1)
  ) dut (
      .i_clk(clk),
      .i_rst(rst),
      .i_valid(viq.pop_crypto_exec),
      .i_insn(viq.e_insn),
      .i_sew(viq.e_vtype[4:3]),
      .i_vstart(viq.e_vstart),
      .i_vl(viq.e_vl),
      .i_scalar(viq.e_scalar),
      .o_idle(idle),
      .o_raddr(addr),
      .i_rdata(rd),
      .o_we(we),
      .o_waddr(wa),
      .o_wbe(be),
      .o_wdata(data)
  );
  wire read = dut.read_fire && (!split || dut.idx_q[1]);
  wire [15:0] base = split ? dut.idx_q - 2 : dut.idx_q;
  wire [4:0] offset = 5'((base << vt[4:3]) / Bytes);
  wire [4:0] src_a = (issued == 2 && raw_a ? 5'd16 : 5'd8) + offset;
  wire [4:0] src_b = (issued == 2 && raw_b ? 5'd16 : 5'd24) + offset;
  wire [4:0] dest = (issued == 2 ? c_vd : 5'd16) + offset;
  wire [8:0] bitpos = 9'((base << (wide ? 6 : 5)) % VLEN);
  wire [4:0] bcast_r = issued == 2 && raw_a ? key_reg : 5'd8;
  logic [3:0] act, ir_d;
  always_comb begin
    if (carry) begin
      for (int k = 0; k < 4; k++) ir_d[k] = (VLEN >= 256 || k < 2) && ((base + 16'(k)) < vl);
    end else if (dual) begin
      ir_d = {{2{(base + 16'd4) < vl}}, 2'b11};
    end else begin
      ir_d = (VLEN >= 256) ? 4'b1111 : 4'b0011;
    end
  end
  function automatic logic [255:0] extract_group(input logic [VLEN-1:0] lo_reg,
                                                 input logic [VLEN-1:0] hi_reg,
                                                 input logic [8:0] bp, input logic c_split);
    if (VLEN == 128) begin
      if (c_split) extract_group = {hi_reg, lo_reg};
      else extract_group = 256'(lo_reg);
    end else if (VLEN == 256) begin
      extract_group = 256'(lo_reg);
    end else begin
      extract_group = 256'(bp[8] ? lo_reg[511:256] : lo_reg[255:0]);
    end
  endfunction
  logic [255:0] a, b, d;
  wire w_a_lo_d = COVER_MODE ? 1'b1 : (watch_r == (broadcast ? bcast_r : src_a));
  wire w_a_hi_d = COVER_MODE ? 1'b1 : (split && (watch_r == (src_a + 5'd1)));
  wire w_b_lo_d = COVER_MODE ? 1'b1 : ((carry && reverse) || (watch_r == src_b));
  wire w_b_hi_d = COVER_MODE ? 1'b1 : (split && (watch_r == (src_b + 5'd1)));
  wire w_d_lo_d = COVER_MODE ? 1'b1 : (watch_r == dest);
  wire w_d_hi_d = COVER_MODE ? 1'b1 : (split && (watch_r == (dest + 5'd1)));
  logic [2:0] w_a_lo, w_a_hi, w_b_lo, w_b_hi, w_d_lo, w_d_hi;
  logic [BypW-1:0] aes, gh, cl_vec, cl1;
  logic [255:0] digest;
  // The symbolic AES product is available to a dependent read at age two.
  // Advance a separate copy to age four for the ordered shadow update.
  logic [255:0] aes_at3, aes_at4;
  always @(posedge clk) begin
    aes_at3 <= 256'(aes);
    aes_at4 <= aes_at3;
  end
  wire  [255:0] value = carry ? 256'(cl1) : sha ? digest : kind == 1 ? 256'(gh) :
      COVER_MODE ? 256'(aes) : aes_at4;
  logic [9:0] token;
  logic [9:0][3:0] token_ir, active;
  logic [4:0] tag[10];
  logic [8:0] pos[10];
  logic [255:0] result[6], sa[3], sb[3], sd[3];
  // Compute the shadow write directly from the reference group width.
  // The upper half of a split SHA group occupies the next register.
  wire [255:0] group_mask = {
    {64{active[3][3]}}, {64{active[3][2]}}, {64{active[3][1]}}, {64{active[3][0]}}
  };
  wire [VLEN-1:0] shadow_mask = VLEN'(group_mask) << {pos[3][8:6], 6'd0};
  wire [VLEN-1:0] shadow_data = VLEN'(value) << {pos[3][8:6], 6'd0};
  // In safety mode (!COVER_MODE), track one universally quantified register
  // watch_r in 0..31 plus the full v0 mask register. Unwatched reads receive
  // unconstrained free values; any mismatch on any register r* in the full
  // 32-register VRF yields a counterexample when watch_r == r*. Forward any
  // same-cycle active[3] architectural update so S=4 reads see the new value.
  if (COVER_MODE) begin : g_vrf_full
    logic [VLEN-1:0] physical[32], arch[32], arch_cur[32];
    // Cover runs keep concrete AES arithmetic. Compute the early value
    // from the shadow operands and keep the independent four-stage gold
    // result for the final architectural update.
    logic [BypW-1:0] early, early_q;
    for (genvar h = 0; h < BypW / 128; h++) begin : g_early
      vec_aes_group shadow (
          .i_clk(clk),
          .i_rst(rst),
          .i_valid(read),
          .i_op(kind == 5 ? vec_pkg::VA_KF1 : vec_pkg::VA_EM),
          .i_rnd(kind == 5 ? 4'd1 : 4'd2),
          .i_state(d[128*h+:128]),
          .i_key(broadcast ? a[127:0] : a[128*h+:128]),
          .o_valid(),
          .o_result(early[128*h+:128])
      );
    end
    always @(posedge clk) early_q <= early;
    always_comb begin
      for (int r = 0; r < 32; r++) begin
        arch_cur[r] = arch[r];
        if ((|active[3]) && tag[3] == 5'(r))
          arch_cur[r] = (arch[r] & ~shadow_mask) | (shadow_data & shadow_mask);
        else if ((|active[3]) && split && (tag[3] + 5'd1) == 5'(r))
          arch_cur[r] = VLEN'(value >> 128);
        for (int h = 0; h < VLEN / 128; h++) begin
          if (aes_op && tag[2] == 5'(r) && (pos[2] >> 8) == h / 2 && active[2][2*(h%2)])
            arch_cur[r][128*h+:128] = early_q[128*(h%2)+:128];
          if (aes_op && tag[1] == 5'(r) && (pos[1] >> 8) == h / 2 && active[1][2*(h%2)])
            arch_cur[r][128*h+:128] = early[128*(h%2)+:128];
        end
      end
      act = 4'b0000;
      for (int k = 0; k < (VLEN >= 256 ? 4 : 2); k++)
      act[k] = ir_d[k] && (!carry || !masked || arch_cur[0][int'(base)+k]);
      a = extract_group(arch_cur[src_a], arch_cur[src_a+5'd1], bitpos, split);
      b = extract_group(arch_cur[src_b], arch_cur[src_b+5'd1], bitpos, split);
      d = extract_group(arch_cur[dest], arch_cur[dest+5'd1], bitpos, split);
      if (broadcast) a = 256'(arch_cur[bcast_r][127:0]);
      if (carry && reverse) b = {key, key, key, key};
    end
  end else begin : g_vrf_watch
    wire [VLEN-1:0] committed = ((|active[3]) && tag[3] == watch_r) ?
        ((watch_arch & ~shadow_mask) | (shadow_data & shadow_mask)) :
        ((|active[3]) && split && (tag[3] + 5'd1) == watch_r) ? VLEN'(value >> 128) :
        watch_arch;
    // Compute the pending slices from the shadow address history alone.
    logic [VLEN-1:0] watch_arch_cur;
    always_comb begin
      watch_arch_cur = committed;
      for (int h = 0; h < VLEN / 128; h++) begin
        if (aes_op && tag[2] == watch_r && (pos[2] >> 8) == h / 2 && active[2][2*(h%2)])
          watch_arch_cur[128*h+:128] = aes_at3[128*(h%2)+:128];
        if (aes_op && tag[1] == watch_r && (pos[1] >> 8) == h / 2 && active[1][2*(h%2)])
          watch_arch_cur[128*h+:128] = aes[128*(h%2)+:128];
      end
    end
    always_comb begin
      act = 4'b0000;
      for (int k = 0; k < (VLEN >= 256 ? 4 : 2); k++)
      act[k] = ir_d[k] && (!carry || !masked || v0_mask[int'(base)+k]);
      a = extract_group(watch_arch_cur, watch_arch_cur, bitpos, split);
      b = extract_group(watch_arch_cur, watch_arch_cur, bitpos, split);
      d = extract_group(watch_arch_cur, watch_arch_cur, bitpos, split);
      if (broadcast) a = 256'(watch_arch_cur[127:0]);
      if (carry && reverse) b = {key, key, key, key};
    end
  end
  gold_vec_aes_group aes_ref (
      .i_clk(clk),
      .i_rst(rst),
      .i_valid(read),
      .i_op(kind == 5 ? vec_pkg::VA_KF1 : vec_pkg::VA_EM),
      .i_rnd(kind == 5 ? 4'd1 : 4'd2),
      .i_state(d[127:0]),
      .i_key(a[127:0]),
      .o_valid(),
      .o_result(aes[127:0])
  );
  if (VLEN >= 256) begin : g_aes_ref_hi
    gold_vec_aes_group aes_ref_hi (
        .i_clk(clk),
        .i_rst(rst),
        .i_valid(read),
        .i_op(kind == 5 ? vec_pkg::VA_KF1 : vec_pkg::VA_EM),
        .i_rnd(kind == 5 ? 4'd1 : 4'd2),
        .i_state(d[255:128]),
        .i_key(broadcast ? a[127:0] : a[255:128]),
        .o_valid(),
        .o_result(aes[255:128])
    );
  end
  gold_vec_ghash_group #(
      .REG_INPUT(1'b0)
  ) gh_ref (
      .i_clk(clk),
      .i_rst(rst),
      .i_valid(read),
      .i_gmul(1'b0),
      .i_vd(d[127:0]),
      .i_vs2(a[127:0]),
      .i_vs1(b[127:0]),
      .o_valid(),
      .o_result(gh[127:0])
  );
  if (VLEN >= 256) begin : g_gh_ref_hi
    gold_vec_ghash_group #(
        .REG_INPUT(1'b0)
    ) gh_ref_hi (
        .i_clk(clk),
        .i_rst(rst),
        .i_valid(read),
        .i_gmul(1'b0),
        .i_vd(d[255:128]),
        .i_vs2(a[255:128]),
        .i_vs1(b[255:128]),
        .o_valid(),
        .o_result(gh[255:128])
    );
  end
  vec_sha2_group #(
      .REG_INPUT(1'b0)
  ) sha_ref (
      .i_clk(clk),
      .i_rst(rst),
      .i_valid(read),
      .i_op(vec_pkg::VS_MS),
      .i_sew64(sha512),
      .i_vd(d),
      .i_vs2(a),
      .i_vs1(b),
      .o_valid(),
      .o_result(digest)
  );
  gold_vec_clmul_lane cl_ref (
      .i_clk(clk),
      .i_rst(rst),
      .i_valid(read),
      .i_high(high),
      .i_a(a[63:0]),
      .i_b(b[63:0]),
      .o_valid(),
      .o_result(cl_vec[63:0]),
      .o_product()
  );
  gold_vec_clmul_lane cl_ref1 (
      .i_clk(clk),
      .i_rst(rst),
      .i_valid(read && ir_d[1]),
      .i_high(high),
      .i_a(a[127:64]),
      .i_b(b[127:64]),
      .o_valid(),
      .o_result(cl_vec[127:64]),
      .o_product()
  );
  if (VLEN >= 256) begin : g_cl_ref_hi
    gold_vec_clmul_lane cl_ref2 (
        .i_clk(clk),
        .i_rst(rst),
        .i_valid(read),
        .i_high(high),
        .i_a(a[191:128]),
        .i_b(b[191:128]),
        .o_valid(),
        .o_result(cl_vec[191:128]),
        .o_product()
    );
    gold_vec_clmul_lane cl_ref3 (
        .i_clk(clk),
        .i_rst(rst),
        .i_valid(read && ir_d[3]),
        .i_high(high),
        .i_a(a[255:192]),
        .i_b(b[255:192]),
        .o_valid(),
        .o_result(cl_vec[255:192]),
        .o_product()
    );
  end
  // vec_aes_group_equiv and vec_ghash_karatsuba_equiv prove
  // unconstrained group/lane results and latency. SHA uses the same
  // feed-forward four-stage function on each side. Check the physical
  // pins, including the operation, on the actual launch, two edges
  // after the architectural read. Only a matched launch can consume
  // the same arbitrary result. Every other output remains independent.
  // Also prove the VIQ never issues to the non-crypto executors, VMU
  // or head MMU, so viq's internal crypto status tracks dut directly.
  if (!COVER_MODE) begin : g_products
    logic match_aes, match_gh, match_cl;
    if (VLEN == 128) begin : g_match_128
      assign match_aes = dut.u_aes.i_valid &&
          dut.u_aes.i_op == (kind == 5 ? vec_pkg::VA_KF1 : vec_pkg::VA_EM) &&
          dut.u_aes.i_rnd == (kind == 5 ? 4'd1 : 4'd2) &&
          (!w_a_lo[1] || dut.u_aes.i_key == sa[1][127:0]) &&
          (kind == 5 || !w_d_lo[1] || dut.u_aes.i_state == sd[1][127:0]);
      assign match_gh = dut.u_ghash.i_valid && !dut.u_ghash.i_gmul && !dut.u_ghash.i_carry &&
          (!w_d_lo[1] || dut.u_ghash.i_vd == sd[1][127:0]) &&
          (!w_a_lo[1] || dut.u_ghash.i_vs2 == sa[1][127:0]) &&
          (!w_b_lo[1] || dut.u_ghash.i_vs1 == sb[1][127:0]);
      assign match_cl = dut.u_ghash.i_carry && !dut.u_ghash.i_valid &&
          dut.u_ghash.i_high == high && dut.u_ghash.i_c1_en == token_ir[1][1] &&
          (!w_a_lo[1] || dut.u_ghash.i_a == sa[1][63:0]) &&
          (!w_b_lo[1] || dut.u_ghash.i_b == sb[1][63:0]) &&
          (!token_ir[1][1] ||
           ((!w_a_lo[1] || dut.u_ghash.i_a1 == sa[1][127:64]) &&
            (!w_b_lo[1] || dut.u_ghash.i_b1 == sb[1][127:64])));
    end else begin : g_match_wide
      assign match_aes = dut.u_aes.i_valid && dut.g_aes_hi.u_aes_hi.i_valid &&
          dut.u_aes.i_op == (kind == 5 ? vec_pkg::VA_KF1 : vec_pkg::VA_EM) &&
          dut.u_aes.i_rnd == (kind == 5 ? 4'd1 : 4'd2) &&
          dut.g_aes_hi.u_aes_hi.i_op == dut.u_aes.i_op &&
          dut.g_aes_hi.u_aes_hi.i_rnd == dut.u_aes.i_rnd &&
          (!w_a_lo[1] || dut.u_aes.i_key == sa[1][127:0]) &&
          (kind == 5 || !w_d_lo[1] || dut.u_aes.i_state == sd[1][127:0]) &&
          (!token_ir[1][2] ||
           ((!w_a_lo[1] || dut.g_aes_hi.u_aes_hi.i_key ==
             (broadcast ? sa[1][127:0] : sa[1][255:128])) &&
            (kind == 5 || !w_d_lo[1] || dut.g_aes_hi.u_aes_hi.i_state == sd[1][255:128])));
      assign match_gh = dut.u_ghash.i_valid && dut.g_ghash_hi.u_ghash_hi.i_valid &&
          !dut.u_ghash.i_gmul && !dut.u_ghash.i_carry &&
          !dut.g_ghash_hi.u_ghash_hi.i_gmul && !dut.g_ghash_hi.u_ghash_hi.i_carry &&
          (!w_d_lo[1] || dut.u_ghash.i_vd == sd[1][127:0]) &&
          (!w_a_lo[1] || dut.u_ghash.i_vs2 == sa[1][127:0]) &&
          (!w_b_lo[1] || dut.u_ghash.i_vs1 == sb[1][127:0]) &&
          (!token_ir[1][2] ||
           ((!w_d_lo[1] || dut.g_ghash_hi.u_ghash_hi.i_vd == sd[1][255:128]) &&
            (!w_a_lo[1] || dut.g_ghash_hi.u_ghash_hi.i_vs2 == sa[1][255:128]) &&
            (!w_b_lo[1] || dut.g_ghash_hi.u_ghash_hi.i_vs1 == sb[1][255:128])));
      assign match_cl = dut.u_ghash.i_carry && dut.g_ghash_hi.u_ghash_hi.i_carry &&
          !dut.u_ghash.i_valid && !dut.g_ghash_hi.u_ghash_hi.i_valid &&
          dut.u_ghash.i_high == high && dut.g_ghash_hi.u_ghash_hi.i_high == high &&
          dut.u_ghash.i_c1_en == token_ir[1][1] &&
          dut.g_ghash_hi.u_ghash_hi.i_c1_en == token_ir[1][3] &&
          (!w_a_lo[1] || dut.u_ghash.i_a == sa[1][63:0]) &&
          (!w_b_lo[1] || dut.u_ghash.i_b == sb[1][63:0]) &&
          (!token_ir[1][1] ||
           ((!w_a_lo[1] || dut.u_ghash.i_a1 == sa[1][127:64]) &&
            (!w_b_lo[1] || dut.u_ghash.i_b1 == sb[1][127:64]))) &&
          (!token_ir[1][2] ||
           ((!w_a_lo[1] || dut.g_ghash_hi.u_ghash_hi.i_a == sa[1][191:128]) &&
            (!w_b_lo[1] || dut.g_ghash_hi.u_ghash_hi.i_b == sb[1][191:128]))) &&
          (!token_ir[1][3] ||
           ((!w_a_lo[1] || dut.g_ghash_hi.u_ghash_hi.i_a1 == sa[1][255:192]) &&
            (!w_b_lo[1] || dut.g_ghash_hi.u_ghash_hi.i_b1 == sb[1][255:192])));
    end
    wire sha_vd_lo = (split || !wide_256 || !token_ir[1][2]) ?
        dut.u_sha.i_vd[127:0] == sd[1][127:0] : dut.u_sha.i_vd == sd[1];
    wire sha_va_lo = (split || !wide_256 || !token_ir[1][2]) ?
        dut.u_sha.i_vs2[127:0] == sa[1][127:0] : dut.u_sha.i_vs2 == sa[1];
    wire sha_vb_lo = (split || !wide_256 || !token_ir[1][2]) ?
        dut.u_sha.i_vs1[127:0] == sb[1][127:0] : dut.u_sha.i_vs1 == sb[1];
    wire match_sha = dut.u_sha.i_valid && dut.u_sha.i_op == vec_pkg::VS_MS &&
        dut.u_sha.i_sew64 == sha512 &&
        (!w_d_lo[1] || sha_vd_lo) && (!w_d_hi[1] || dut.u_sha.i_vd[255:128] == sd[1][255:128]) &&
        (!w_a_lo[1] || sha_va_lo) && (!w_a_hi[1] || dut.u_sha.i_vs2[255:128] == sa[1][255:128]) &&
        (!w_b_lo[1] || sha_vb_lo) && (!w_b_hi[1] || dut.u_sha.i_vs1[255:128] == sb[1][255:128]);
    logic [3:0] aligned;
    logic [BypW-1:0] ar_delay[3];
    logic [BypW-1:0] gr_delay[3];
    logic [255:0] sr_delay[3];
    logic [BypW-1:0] cr_delay[4];
    always @(posedge clk) begin
      aligned <= rst ? 0 : {aligned[2:0], token[2]};
      if (!rst) begin
        assert (!viq.pop_grp && !viq.pop_int_exec && !viq.pop_fp_exec && !viq.pop_mx_exec &&
            !viq.fp_candidate);
        assert (!viq.vmu_cmd_valid && !viq.vmem_desc_valid_q && !viq.xw_en);
        assert (viq.is_vmem_q == '0);
      end
      if (!rst && token[1]) begin
        if (aes_op)
          assert (match_aes);
          else assert (!dut.u_aes.i_valid);
        if (kind == 1)
          assert (match_gh);
          else assert (!dut.u_ghash.i_valid);
        if (carry)
          assert (match_cl);
          else assert (!dut.u_ghash.i_carry);
        if (sha)
          assert (match_sha);
          else assert (!dut.u_sha.i_valid);
      end
      if (!rst && token[2]) begin
        assert (carry ? dut.u_ghash.c_valid_q[0] : sha ? dut.u_sha.s1_valid :
                kind == 1 ? dut.u_ghash.g_valid_q[0] : dut.u_aes.s1_valid);
        assert ($onehot(
            {
              dut.u_aes.s1_valid,
              dut.u_ghash.g_valid_q[0],
              dut.u_ghash.c_valid_q[0],
              dut.u_sha.s1_valid
            }
        ));
      end
      ar_delay[0] <= raw_aes;
      gr_delay[0] <= raw_gh;
      sr_delay[0] <= raw_sha;
      cr_delay[0] <= raw_cl;
      for (int i = 1; i < 3; i++) begin
        ar_delay[i] <= ar_delay[i-1];
        gr_delay[i] <= gr_delay[i-1];
        sr_delay[i] <= sr_delay[i-1];
      end
      for (int i = 1; i < 4; i++) cr_delay[i] <= cr_delay[i-1];
    end
    (* keep *) wire [63:0] zero64 = 64'd0;
    (* keep *) wire [BypW-1:0] ar = aligned[0] && aes_op ? ar_delay[1] : other_aes;
    (* keep *) wire [BypW-1:0] gr = aligned[2] && kind == 1 ? gr_delay[1] : other_gh;
    (* keep *) wire [255:0] sr = aligned[2] && sha ? sr_delay[1] : other_sha;
    (* keep *) wire [BypW-1:0] cr = aligned[2] && carry ? cr_delay[2] : other_cl;
  end
  logic [7:0] first_cycle, separation;
  // Merge one register at a time. An indexed assignment for each byte
  // builds a separate variable shift across the entire packed VRF.
  function automatic logic [VLEN-1:0] write_bytes(input logic [VLEN-1:0] old_data,
                                                  input logic [VLEN-1:0] new_data,
                                                  input logic [Bytes-1:0] strobes);
    for (int j = 0; j < Bytes; j++)
    write_bytes[8*j+:8] = strobes[j] ? new_data[8*j+:8] : old_data[8*j+:8];
  endfunction
  wire upper = split && token[9];
  wire [4:0] expected_addr = upper ? tag[9] + 1 : tag[7];
  wire [Bytes-1:0] enable = split ? '1 :
      Bytes'({{8{active[7][3]}}, {8{active[7][2]}}, {8{active[7][1]}}, {8{active[7][0]}}})
          << {pos[7][8:6], 3'd0};
  wire [VLEN-1:0] expected = upper ? VLEN'(result[5] >> 128) :
      VLEN'(result[3]) << {pos[7][8:6], 6'd0};
  if (COVER_MODE) begin : g_vrf_full_seq
    always @(posedge clk) begin
      for (int p = 0; p < 4; p++) pipe[p] <= g_vrf_full.physical[addr[p]];
      if (rst) begin
        for (int r = 0; r < 32; r++) begin
          g_vrf_full.physical[r] <= seed[r];
          g_vrf_full.arch[r] <= seed[r];
        end
      end else begin
        if (|active[3]) begin
          for (int r = 0; r < 32; r++) begin
            if (tag[3] == 5'(r))
              g_vrf_full.arch[r] <= (g_vrf_full.arch[r] & ~shadow_mask) |
                  (shadow_data & shadow_mask);
            else if (split && (tag[3] + 5'd1) == 5'(r)) g_vrf_full.arch[r] <= VLEN'(value >> 128);
          end
        end
        if (we) begin
          for (int r = 0; r < 32; r++)
          if (wa == 5'(r)) g_vrf_full.physical[r] <= write_bytes(g_vrf_full.physical[r], data, be);
        end
        if (cycle == 196) begin
          for (int r = 0; r < 32; r++) assert (g_vrf_full.physical[r] == g_vrf_full.arch[r]);
        end
      end
    end
  end else begin : g_vrf_watch_seq
    always @(posedge clk) begin
      for (int p = 0; p < 3; p++) pipe[p] <= (addr[p] == watch_r) ? watch_phys : raw_free_rd[p];
      pipe[3] <= (addr[3] == 5'd0) ? ((watch_r == 5'd0) ? watch_phys :
                 {{(VLEN - VLEN / 8) {1'b0}}, v0_mask}) : raw_free_rd[0];
      if (rst) begin
        watch_phys <= raw_watch_seed;
        watch_arch <= raw_watch_seed;
        v0_mask <= (watch_r == 5'd0) ? raw_watch_seed[VLEN/8-1:0] : raw_v0_mask;
      end else begin
        if (|active[3]) begin
          if (tag[3] == watch_r) begin
            for (int l = 0; l < VLEN / 64; l++)
            if (shadow_mask[64*l]) watch_arch[64*l+:64] <= shadow_data[64*l+:64];
          end else if (split && (tag[3] + 5'd1) == watch_r) begin
            watch_arch <= VLEN'(value >> 128);
          end
        end
        if (we && wa == watch_r) watch_phys <= write_bytes(watch_phys, data, be);
        if (cycle == 196) assert (watch_phys == watch_arch);
      end
    end
  end
  always @(posedge clk) begin
    assume (kind <= 6 && gap <= 14);
    assume (vl > 0 && vl <= ((VLEN << lmul) >> (wide ? 6 : 5)));
    assume (carry || vl[1:0] == 0);
    if (!rst && read) assert (bitpos[5:0] == 6'd0);
    if (cycle < 200) cycle <= cycle + 1;
    for (int p = 0; p < 4; p++) begin
      rd[p] <= pipe[p];
    end
    cl1   <= cl_vec;
    sa[0] <= a;
    sb[0] <= b;
    sd[0] <= d;
    for (int i = 1; i < 3; i++) begin
      sa[i] <= sa[i-1];
      sb[i] <= sb[i-1];
      sd[i] <= sd[i-1];
    end
    result[0] <= value;
    for (int i = 1; i < 6; i++) result[i] <= result[i-1];
    tag[0] <= dest;
    pos[0] <= bitpos;
    for (int i = 1; i < 10; i++) begin
      tag[i] <= tag[i-1];
      pos[i] <= pos[i-1];
    end
    if (rst) begin
      w_a_lo <= 0;
      w_a_hi <= 0;
      w_b_lo <= 0;
      w_b_hi <= 0;
      w_d_lo <= 0;
      w_d_hi <= 0;
      token <= 0;
      token_ir <= '0;
      active <= '0;
      issued <= 0;
    end else begin
      w_a_lo <= {w_a_lo[1:0], w_a_lo_d};
      w_a_hi <= {w_a_hi[1:0], w_a_hi_d};
      w_b_lo <= {w_b_lo[1:0], w_b_lo_d};
      w_b_hi <= {w_b_hi[1:0], w_b_hi_d};
      w_d_lo <= {w_d_lo[1:0], w_d_lo_d};
      w_d_hi <= {w_d_hi[1:0], w_d_hi_d};
      token <= {token[8:0], read};
      token_ir <= {token_ir[8:0], {4{read}} & ir_d};
      active <= {active[8:0], {4{read}} & act};
      if (viq.pop_crypto_exec) begin
        assert (dut.accept && issued < 2);
        assert (viq.e_insn == (issued == 0 ? word : consumer));
        assert (viq.e_vl == vl && viq.e_vtype == vt);
        if (!viq.eng_idle) begin
          assert (viq.crypto_next.valid && viq.crypto_owner_q.valid);
          assert (viq.crypto_owner_q.lmul == viq.crypto_next.lmul);
          assert (viq.crypto_owner_q.wide == viq.crypto_next.wide);
          assert (viq.crypto_owner_q.carry == viq.crypto_next.carry);
        end
        issued <= issued + 1;
        if (issued == 0) first_cycle <= cycle;
        else begin
          separation <= cycle - first_cycle;
          assert (cycle - first_cycle >= (key_hazard ? 8'd10 :
              (carry && masked) ? 8'd10 : split ? 8'd8 : (waw_only || aes_op) ? 8'd2 :
              8'd4));
        end
      end
      if (issued == 1 && aes_op) assert (viq.crypto_left_q[0] < 6);
      assert (dut.valid_q[0] == token[2]);
      if (token[2]) assert (dut.active_q[0] == active[2]);
      if (token[1]) begin
        if (carry) begin
          for (int k = 0; k < (VLEN >= 256 ? 4 : 2); k++) begin
            if (token_ir[1][k]) begin
              if (w_a_lo[1]) assert (dut.sha_input[0][64*k+:64] == sa[1][64*k+:64]);
              if (!reverse && w_b_lo[1]) assert (dut.sha_input[1][64*k+:64] == sb[1][64*k+:64]);
            end
          end
        end else if (sha) begin
          if (split) begin
            if (w_a_lo[1]) assert (dut.sha_input[0][127:0] == sa[1][127:0]);
            if (w_a_hi[1]) assert (dut.sha_input[0][255:128] == sa[1][255:128]);
            if (w_b_lo[1]) assert (dut.sha_input[1][127:0] == sb[1][127:0]);
            if (w_b_hi[1]) assert (dut.sha_input[1][255:128] == sb[1][255:128]);
            if (w_d_lo[1]) assert (dut.sha_input[2][127:0] == sd[1][127:0]);
            if (w_d_hi[1]) assert (dut.sha_input[2][255:128] == sd[1][255:128]);
          end else if (wide_256) begin
            if (w_a_lo[1]) assert (dut.sha_input[0][127:0] == sa[1][127:0]);
            if (w_b_lo[1]) assert (dut.sha_input[1][127:0] == sb[1][127:0]);
            if (w_d_lo[1]) assert (dut.sha_input[2][127:0] == sd[1][127:0]);
            if (token_ir[1][2]) begin
              if (w_a_lo[1]) assert (dut.sha_input[0][255:128] == sa[1][255:128]);
              if (w_b_lo[1]) assert (dut.sha_input[1][255:128] == sb[1][255:128]);
              if (w_d_lo[1]) assert (dut.sha_input[2][255:128] == sd[1][255:128]);
            end
          end else begin
            if (w_a_lo[1]) assert (dut.sha_input[0][127:0] == sa[1][127:0]);
            if (w_b_lo[1]) assert (dut.sha_input[1][127:0] == sb[1][127:0]);
            if (w_d_lo[1]) assert (dut.sha_input[2][127:0] == sd[1][127:0]);
          end
        end else begin
          if (!broadcast && w_a_lo[1]) assert (dut.sha_input[0][127:0] == sa[1][127:0]);
          if (!broadcast && w_a_lo[1] && dual && token_ir[1][2])
            assert (dut.sha_input[0][255:128] == sa[1][255:128]);
          if (kind != 5 && w_d_lo[1]) assert (dut.sha_input[2][127:0] == sd[1][127:0]);
          if (kind != 5 && w_d_lo[1] && dual && token_ir[1][2])
            assert (dut.sha_input[2][255:128] == sd[1][255:128]);
          if (kind == 1 && w_b_lo[1]) assert (dut.sha_input[1][127:0] == sb[1][127:0]);
          if (kind == 1 && w_b_lo[1] && dual && token_ir[1][2])
            assert (dut.sha_input[1][255:128] == sb[1][255:128]);
        end
      end
      if (dut.launch)
        for (int p = 0; p < 3; p++) begin
          for (int w = 0; w < BypW / 64; w++) assert ($onehot(dut.select_q[p][w]));
          assert ($onehot0(
              {dut.aes_now_q[1][p][0], dut.aes_hit_q[1][p][0], dut.bypass_q[1][p]}
          ) && $onehot0(
              dut.bypass_l1_q[1][p]
          ) && $onehot0(
              {dut.aes_now_q[1][p][1], dut.aes_hit_q[1][p][1], dut.bypass_hi_q[1][p]}
          ) && $onehot0(
              dut.bypass_l3_q[1][p]
          ));
        end
      if ((|active[3]) && split) assert (pos[3] == 0 && tag[3] < 31);
      assert (we == ((|active[7]) || upper));
      if (we) begin
        assert (wa == expected_addr && be == enable);
        for (int j = 0; j < Bytes; j++)
        if (be[j]) begin
          assert (data[8*j+:8] == expected[8*j+:8]);
        end
      end
      if (cycle == 196) begin
        assert (issued == 2 && idle);
      end
      if (!AesOnly) begin
        cover (carry && !(|act) && read);
        cover (carry && high && !reverse && we);
        cover (carry && !high && reverse && we);
        for (int ml = 0; ml < 4; ml++) cover (issued == 2 && we && lmul == ml);
      end
      if (AllAes || LongPair) begin
        cover (kind == 0 && issued == 2 && we && separation >= 10);
      end
      if (!AesOnly) begin
        if (VLEN > 256) cover (kind == 1 && read && bitpos != 0 && dest == 16);
        if (VLEN == 128) cover (upper && sha && we && wa[0]);
      end
      if (AllAes || FirstKey) begin
        cover (broadcast && issued == 2 && we);
        cover (key_hazard && issued == 2 && we && wa == 24);
      end
      if (AllAes || InteriorKey) begin
        c_interior : cover (key_hazard && key_off != 0 && issued == 2 && we && wa == 24);
      end
      if (VLEN > 256 && read && !wide && we && wa == dest && dut.write_q.lane != dut.lane) begin
        assert (!dut.bypass[2][0]);
        if (!AesOnly) cover (issued == 2);
      end
      if (!AesOnly) begin
        cover (sha512 && issued == 2 && we);
        cover (sha256 && issued == 2 && we);
        cover (kind == 1 && issued == 2 && we);
      end
      if (AllAes || ShortPairs) begin
        cover (kind == 0 && viq.crypto_left_q[0] == 5 && !viq.crypto_conflict[0]);
        cover (kind == 0 && issued == 2 && dut.launch && separation == 2 &&
               dut.aes_now_q[1][0][0] && dut.aes_now_q[1][2][0] && dut.select_q[2][0][7]);
        cover (kind == 0 && issued == 2 && dut.launch && separation == 3 &&
               dut.aes_hit_q[1][0][0] && dut.aes_hit_q[1][2][0] && dut.select_q[2][0][6]);
      end
      if (!AesOnly) begin
        cover (kind == 1 && viq.crypto_left_q[0] == 6 && viq.crypto_conflict[0]);
        cover (sha256 && viq.crypto_left_q[0] == 6 && viq.crypto_conflict[0]);
      end
      if (AllAes || ShortPairs) begin
        cover (kind == 0 && issued == 2 && dut.launch && dut.bypass_q[1][0][4] && separation == 4);
        cover (kind == 0 && issued == 2 && dut.launch && dut.bypass_q[1][2][4] && separation == 4);
        cover (kind == 0 && issued == 2 && dut.launch && dut.bypass_q[1][0][3] && separation == 5);
      end
      if (!AesOnly) begin
        cover (sha256 && issued == 2 && dut.launch && dut.bypass_q[1][0][4] && separation == 4);
        cover (sha256 && issued == 2 && dut.launch && dut.bypass_q[1][0][3] && separation == 5);
        if (VLEN == 128) begin
          cover (split && issued == 2 && dut.launch && dut.bypass_q[1][0][2] && separation == 8);
          cover (split && issued == 2 && dut.launch && dut.bypass_q[1][0][1] && separation == 9);
          cover (split && issued == 2 && dut.launch && dut.bypass_q[1][0][0] && separation == 10);
        end
      end
      if (AllAes || NoDest) begin
        cover (kind == 5 && issued == 2 && we && separation == 2);
      end
      if (!AesOnly) begin
        cover (carry && issued == 2 && we && separation == 2);
        if (VLEN == 512) begin
          cover (sha512 && issued == 2 && dut.launch && dut.extract.dest.lane == 3'd4 &&
                 dut.bypass_q[1][0][3] && separation == 5);
          cover (carry && issued == 2 && dut.launch && dut.extract.dest.lane == 3'd4 &&
                 dut.bypass_q[1][0][0] && separation == 8);
        end
      end
    end
  end
  for (genvar j = 0; j < (AesOnly ? 0 : 5); j++) begin : g_age
    for (genvar p = 0; p < 3; p++) begin : g_port
      always @(posedge clk)
        cover (!rst && kind == 1 && issued == 2 && dut.launch &&
               dut.bypass_q[1][p][j] && separation == 8-j &&
               (p == 2 || (p == 0 && raw_a) || (p == 1 && raw_b)));
    end
    if (VLEN > 128) begin : g_sha_age
      for (genvar p = 0; p < 2; p++) begin : g_sha_port
        always @(posedge clk)
          cover (!rst && sha512 && issued == 2 && dut.launch &&
                 dut.bypass_q[1][p][j] && separation == 8-j &&
                 ((p == 0 && raw_a) || (p == 1 && raw_b)));
      end
    end
    always @(posedge clk)
      cover (!rst && carry && issued == 2 && dut.launch &&
             dut.bypass_q[1][0][j] && separation == 8-j && raw_a &&
             ((j == 1 || j == 3) ? reverse : !reverse));
  end
  for (genvar p = 0; p < (AesOnly ? 0 : 3); p++) begin : g_vrf_current
    always @(posedge clk)
      cover (!rst && kind == 1 && issued == 2 && dut.launch &&
             dut.bypass_q[1][p] == 5'b00000 && separation == 9 &&
             (p == 2 || (p == 0 && raw_a) || (p == 1 && raw_b)));
  end
  if (!COVER_MODE) begin : g_induct
    `include "vec_crypto_bypass_induct.svh"
  end
endmodule
