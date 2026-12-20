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
// Evaluate the architectural group on the read edge, three clocks before
// the physical core launch. This shadow is current by the next legal read.
module vec_crypto_bypass_formal #(
    parameter int VLEN = 128,
    parameter bit COVER_MODE = 0
) (
    input logic clk,
    input logic [1:0] raw_lmul,
    input logic [2:0] raw_kind,
    input logic [4:0] raw_gap,
    input logic [15:0] raw_vl,
    input logic [63:0] raw_key,
    input logic [31:0][VLEN-1:0] raw_seed,
    input logic raw_reverse,
    raw_masked,
    raw_high,
    input logic [1:0] raw_dependency
);
  localparam int Bytes = VLEN / 8;
  // The cover goals concern issue, bypass selection and retirement.
  // Keep the full seed and scalar input symbolic for the data checks.
  wire [63:0] key = COVER_MODE ? '0 : raw_key;
  wire [31:0][VLEN-1:0] seed = COVER_MODE ? '0 : raw_seed;
  logic [7:0] cycle = 0;

  // Choose one pair of transactions on the reset edge. The GHASH pairs
  // read all three producer ports at issue spacings of seven, eight and
  // nine cycles. AES exercises a late read and a dependent broadcast key.
  logic [3:0] saved;
  if (COVER_MODE) always @(posedge clk) if (cycle == 0) saved <= raw_gap[3:0];
  wire [3:0] example = cycle == 0 ? raw_gap[3:0] : saved;
  wire [2:0] kind = !COVER_MODE ? raw_kind :
      example <= 2 ? 1 : example <= 4 ? 0 : example == 5 ? 4 : example == 6 ? 3 : 2;
  wire [1:0] lmul = !COVER_MODE ? raw_lmul :
      example <= 2 ? 2 : example == 4 ? 0 : example <= 6 ? 1 : 3;
  wire [15:0] vl = !COVER_MODE ? raw_vl :
      example <= 2 ? 16 : example == 3 ? 8 : example <= 6 ? 4 : 2;
  wire [4:0] gap = !COVER_MODE ? raw_gap :
      example == 1 ? 6 : example == 2 ? 7 : example == 3 ? 8 : 0;
  wire [1:0] dependency = COVER_MODE ? 2'd3 : raw_dependency;
  wire reverse = COVER_MODE ? example == 8 : raw_reverse;
  wire masked = COVER_MODE ? example == 7 : raw_masked;
  wire high = COVER_MODE ? example == 9 : raw_high;
  // Hold the symbolic transaction across all phases, including retirement.
  // read_slang leaves undriven anyconst wires free to change each cycle.
  always @(posedge clk)
    if (cycle != 0)
      assume ($stable({lmul, kind, gap, vl, key, reverse, masked, high, dependency}));

  wire rst = cycle == 0;
  wire carry = kind == 2;
  wire sha = kind == 3;
  wire broadcast = kind == 4;
  wire wide = sha || carry;
  wire split = sha && VLEN == 128;
  wire [8:0] vt = {4'b0, wide ? 2'd3 : 2'd2, 1'b0, lmul};
  logic [1:0] issued;
  wire [31:0] word = carry ? {5'b00110,high,!masked,5'd8,5'd24,reverse ? 3'd6 : 3'd2,5'd16,7'h57} :
                     sha ? 32'hb68c2877 : kind==1 ? 32'hb28c2877 :
                     broadcast ? 32'ha6812877 : 32'ha2812877;
  // With equal LMUL, v8, v16 and v24 are aligned even for m8. A
  // broadcast key must be disjoint from the consumer's own destination.
  wire raw_a = !wide && dependency[0];
  wire raw_b = kind == 1 && dependency[1];
  wire key_hazard = broadcast && raw_a;
  wire [31:0] consumer = {
    word[31:25],
    raw_a ? 5'd16 : word[24:20],
    raw_b ? 5'd16 : word[19:15],
    word[14:12],
    key_hazard ? 5'd24 : word[11:7],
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
  logic [31:0][VLEN-1:0] physical, arch;
  logic [3:0][4:0] addr;
  logic [3:0][VLEN-1:0] pipe, rd;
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
  wire [4:0] dest = (issued == 2 && key_hazard ? 5'd24 : 5'd16) + offset;
  wire [8:0] bitpos = 9'((base << (wide ? 6 : 5)) % VLEN);
  wire act = !carry || !masked || arch[0][int'(base)];
  logic [255:0] a, b, d;
  always_comb begin
    a = 256'({arch[src_a+1'b1], arch[src_a]} >> bitpos);
    b = 256'({arch[src_b+1'b1], arch[src_b]} >> bitpos);
    d = 256'({arch[dest+1'b1], arch[dest]} >> bitpos);
    if (broadcast) a = 256'(arch[issued == 2 && raw_a ? 16 : 8][127:0]);
    if (carry && reverse) b = 256'(key);
  end
  logic [127:0] aes, gh, aq;
  logic [255:0] digest;
  logic [63:0] cl, cl1, cl2;
  gold_vec_aes_group aes_ref (
      .i_clk(clk),
      .i_rst(rst),
      .i_valid(read),
      .i_op(vec_pkg::VA_EM),
      .i_rnd(4'd2),
      .i_state(d[127:0]),
      .i_key(a[127:0]),
      .o_valid(),
      .o_result(aes)
  );
  gold_vec_ghash_group gh_ref (
      .i_clk(clk),
      .i_rst(rst),
      .i_valid(read),
      .i_gmul(1'b0),
      .i_vd(d[127:0]),
      .i_vs2(a[127:0]),
      .i_vs1(b[127:0]),
      .o_valid(),
      .o_result(gh)
  );
  vec_sha2_group sha_ref (
      .i_clk(clk),
      .i_rst(rst),
      .i_valid(read),
      .i_op(vec_pkg::VS_MS),
      .i_sew64(1'b1),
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
      .o_result(cl),
      .o_product()
  );
  wire [255:0] value = carry ? 256'(cl2) : sha ? digest : kind == 1 ? 256'(gh) : 256'(aq);
  logic [10:0] token, active;
  logic [4:0] tag[11];
  logic [8:0] pos[11];
  logic [255:0] result[6], sa[3], sb[3], sd[3];
  logic [7:0] first_cycle, separation;
  // Merge one register at a time. An indexed assignment for each byte
  // builds a separate variable shift across the entire packed VRF.
  function automatic logic [VLEN-1:0] write_bytes(input logic [VLEN-1:0] old_data,
                                                  input logic [VLEN-1:0] new_data,
                                                  input logic [Bytes-1:0] strobes);
    for (int j = 0; j < Bytes; j++)
    write_bytes[8*j+:8] = strobes[j] ? new_data[8*j+:8] : old_data[8*j+:8];
  endfunction
  // Compute the shadow write directly from the reference group width.
  // The upper half of a split SHA group occupies the next register.
  wire [255:0] group_mask = carry ? 256'({64{1'b1}}) : sha ? '1 : 256'({128{1'b1}});
  wire [VLEN-1:0] shadow_mask = VLEN'(group_mask) << pos[4];
  wire [VLEN-1:0] shadow_data = VLEN'(value) << pos[4];
  wire upper = split && token[10];
  wire [4:0] expected_addr = upper ? tag[10] + 1 : tag[8];
  wire [Bytes-1:0] enable = split ? '1 :
      (carry ? Bytes'(8'hff) : sha ? Bytes'(32'hffffffff) : Bytes'(16'hffff)) << (pos[8]/8);
  wire [VLEN-1:0] expected = upper ? VLEN'(result[5] >> 128) : VLEN'(result[3]) << pos[8];
  always @(posedge clk) begin
    assume (kind <= 4 && gap <= 14);
    assume (vl > 0 && vl <= (VLEN << lmul) / (wide ? 64 : 32));
    assume (carry || vl[1:0] == 0);
    if (cycle < 200) cycle <= cycle + 1;
    for (int p = 0; p < 4; p++) begin
      pipe[p] <= physical[addr[p]];
      rd[p]   <= pipe[p];
    end
    aq <= aes;
    cl1 <= cl;
    cl2 <= cl1;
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
    for (int i = 1; i < 11; i++) begin
      tag[i] <= tag[i-1];
      pos[i] <= pos[i-1];
    end
    if (rst) begin
      physical <= seed;
      arch <= seed;
      token <= 0;
      active <= 0;
      issued <= 0;
    end else begin
      token  <= {token[9:0], read};
      active <= {active[9:0], read && act};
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
          assert (cycle - first_cycle >= (wide || key_hazard ? 10 : 7));
        end
      end
      assert (dut.valid_q[0] == token[2]);
      if (token[2]) begin
        assert (dut.active_q[0] == active[2]);
        if (carry)
          assert (dut.a_q[63:0] == sa[2][63:0] && dut.b_q[63:0] == sb[2][63:0]);
          else if (sha)
            assert (dut.a_q == sa[2] && dut.b_q == sb[2] && dut.d_q == sd[2]);
            else begin
              assert (dut.a_q[127:0] == sa[2][127:0] && dut.d_q[127:0] == sd[2][127:0]);
              if (kind == 1) assert (dut.b_q[127:0] == sb[2][127:0]);
            end
      end
      if (dut.launch && !wide) for (int p = 0; p < 3; p++) assert ($onehot0(dut.bypass_q[1][p]));
      if (active[4]) begin
        arch[tag[4]] <= (arch[tag[4]] & ~shadow_mask) | (shadow_data & shadow_mask);
        if (split) begin
          assert (pos[4] == 0 && tag[4] < 31);
          arch[tag[4]+1'b1] <= VLEN'(value >> 128);
        end
      end
      assert (we == (active[8] || upper));
      if (we) begin
        assert (wa == expected_addr && be == enable);
        for (int j = 0; j < Bytes; j++)
        if (be[j]) begin
          assert (data[8*j+:8] == expected[8*j+:8]);
        end
        physical[wa] <= write_bytes(physical[wa], data, be);
      end
      if (cycle == 196) assert (issued == 2 && idle && physical == arch);
      cover (carry && !act && read);
      cover (carry && high && !reverse && we);
      cover (carry && !high && reverse && we);
      for (int ml = 0; ml < 4; ml++) cover (issued == 2 && we && lmul == ml);
      cover (kind == 0 && issued == 2 && we && separation >= 10);
      if (VLEN > 128) cover (kind == 0 && read && bitpos != 0 && dest == 16);
      if (VLEN == 128) cover (upper && sha && we && wa[0]);
      cover (broadcast && issued == 2 && we);
      cover (key_hazard && issued == 2 && we && wa == 24);
      if (VLEN > 128 && read && !wide && we && wa == dest && dut.write_q.lane != dut.lane) begin
        assert (!dut.bypass[2][0]);
        cover (issued == 2);
      end
      cover (sha && issued == 2 && we);
      cover (kind == 1 && issued == 2 && we);
      cover (kind == 0 && viq.crypto_left_q[0] == 4 && viq.crypto_conflict[0]);
    end
  end
  for (genvar j = 0; j < 3; j++) begin : g_age
    for (genvar p = 0; p < 3; p++) begin : g_port
      always @(posedge clk)
        cover (!rst && kind == 1 && issued == 2 && dut.launch &&
               dut.bypass_q[1][p][j] && separation == 9-j &&
               (p == 2 || (p == 0 && raw_a) || (p == 1 && raw_b)));
    end
  end
endmodule
