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


// Compare every output on the same cycle, including invalid payloads.
module dmmu_ppn_equiv_harness (
    input wire [ 0:0] i_clk,
    input wire [ 0:0] i_rst_n,
    input wire [ 0:0] i_active,
    input wire [ 0:0] i_sum,
    input wire [ 0:0] i_mxr,
    input wire [ 0:0] i_eff_priv_u,
    input wire [ 0:0] i_trap_misaligned,
    input wire [ 0:0] i_tlb_invalidate,
    input wire [ 8:0] i_asid,
    input wire [ 0:0] i_flush_all,
    input wire [ 0:0] i_flush_en,
    input wire [ 4:0] i_flush_tag,
    input wire [ 4:0] i_head_tag,
    input wire [ 0:0] i_iss_valid,
    input wire [ 4:0] i_iss_rob_tag,
    input wire [63:0] i_iss_base,
    input wire [63:0] i_iss_offset,
    input wire [ 0:0] i_iss_needs_sq,
    input wire [ 0:0] i_iss_store_perms,
    input wire [ 0:0] i_iss_is_sc,
    input wire [ 0:0] i_iss_is_cmo,
    input wire [ 0:0] i_iss_atomic,
    input wire [63:0] i_iss_store_data,
    input wire [63:0] i_iss_amo_rs2,
    input wire [ 0:0] i_iss_cheri,
    input wire [ 0:0] i_yrge,
    input wire [ 0:0] i_uyrg,
    input wire [ 0:0] i_syrg,
    input wire [ 0:0] i_iss_y_cap,
    input wire [ 0:0] i_iss_y_store_tag,
    input wire [ 0:0] i_iss_y_load_c,
    input wire [ 4:0] i_walk_resp_rvy,
    input wire [ 0:0] i_early_valid,
    input wire [63:0] i_early_va,
    input wire [ 0:0] i_early2_valid,
    input wire [63:0] i_early2_va,
    input wire [ 0:0] i_walk_req_ready,
    input wire [ 0:0] i_walk_resp_valid,
    input wire [38:0] i_tlb_flush,
    input wire [ 1:0] i_iss_size,
    input wire [82:0] i_walk_resp
);
  wire [0:0] g_o_iss_out_valid, c_o_iss_out_valid;
  wire [0:0] g_o_iss_out_lq_capture_valid, c_o_iss_out_lq_capture_valid;
  wire [0:0] g_o_iss_out_sq_capture_valid, c_o_iss_out_sq_capture_valid;
  wire [4:0] g_o_iss_out_rob_tag, c_o_iss_out_rob_tag;
  wire [63:0] g_o_iss_out_addr, c_o_iss_out_addr;
  wire [0:0] g_o_iss_out_is_mmio, c_o_iss_out_is_mmio;
  wire [0:0] g_o_iss_out_needs_sq, c_o_iss_out_needs_sq;
  wire [0:0] g_o_iss_out_is_sc, c_o_iss_out_is_sc;
  wire [0:0] g_o_iss_out_is_cmo, c_o_iss_out_is_cmo;
  wire [63:0] g_o_iss_out_store_data, c_o_iss_out_store_data;
  wire [63:0] g_o_iss_out_amo_rs2, c_o_iss_out_amo_rs2;
  wire [0:0] g_o_iss_out_cheri, c_o_iss_out_cheri;
  wire [1:0] g_o_iss_out_y_fault, c_o_iss_out_y_fault;
  wire [0:0] g_o_iss_out_y_load_clear, c_o_iss_out_y_load_clear;
  wire [4:0] g_o_pre_rob_tag, c_o_pre_rob_tag;
  wire [0:0] g_o_pre_needs_lq, c_o_pre_needs_lq;
  wire [0:0] g_o_stall, c_o_stall;
  wire [0:0] g_o_early_ok, c_o_early_ok;
  wire [63:0] g_o_early_pa, c_o_early_pa;
  wire [0:0] g_o_early_is_mmio, c_o_early_is_mmio;
  wire [0:0] g_o_early2_ok, c_o_early2_ok;
  wire [63:0] g_o_early2_pa, c_o_early2_pa;
  wire [0:0] g_o_early2_is_mmio, c_o_early2_is_mmio;
  wire [0:0] g_o_walk_req_valid, c_o_walk_req_valid;
  wire [26:0] g_o_walk_vpn, c_o_walk_vpn;
  wire [0:0] g_o_walk_hold, c_o_walk_hold;
  wire [1:0] g_o_iss_out_fault, c_o_iss_out_fault;
  wire [17606:0] g_f_state, c_f_state;
  wire [0:0] g_f_bypass, c_f_bypass;
  wire [0:0] g_f_s1_move, c_f_s1_move;
  wire [15:0] g_f_match, c_f_match;
  wire [31:0] g_f_level, c_f_level;
  wire [0:0] g_f_install, c_f_install;
  wire [21:0] g_f_leaf, c_f_leaf;
  wire c_o_iss_out_pbmt_io;
  gold g (
      .i_clk(i_clk),
      .i_rst_n(i_rst_n),
      .i_active(i_active),
      .i_sum(i_sum),
      .i_mxr(i_mxr),
      .i_eff_priv_u(i_eff_priv_u),
      .i_trap_misaligned(i_trap_misaligned),
      .i_tlb_invalidate(i_tlb_invalidate),
      .i_asid(i_asid),
      .i_flush_all(i_flush_all),
      .i_flush_en(i_flush_en),
      .i_flush_tag(i_flush_tag),
      .i_head_tag(i_head_tag),
      .i_iss_valid(i_iss_valid),
      .i_iss_rob_tag(i_iss_rob_tag),
      .i_iss_base(i_iss_base),
      .i_iss_offset(i_iss_offset),
      .i_iss_needs_sq(i_iss_needs_sq),
      .i_iss_store_perms(i_iss_store_perms),
      .i_iss_is_sc(i_iss_is_sc),
      .i_iss_is_cmo(i_iss_is_cmo),
      .i_iss_atomic(i_iss_atomic),
      .i_iss_store_data(i_iss_store_data),
      .i_iss_amo_rs2(i_iss_amo_rs2),
      .i_iss_cheri(i_iss_cheri),
      .i_yrge(i_yrge),
      .i_uyrg(i_uyrg),
      .i_syrg(i_syrg),
      .i_iss_y_cap(i_iss_y_cap),
      .i_iss_y_store_tag(i_iss_y_store_tag),
      .i_iss_y_load_c(i_iss_y_load_c),
      .i_walk_resp_rvy(i_walk_resp_rvy),
      .o_iss_out_valid(g_o_iss_out_valid),
      .o_iss_out_lq_capture_valid(g_o_iss_out_lq_capture_valid),
      .o_iss_out_sq_capture_valid(g_o_iss_out_sq_capture_valid),
      .o_iss_out_rob_tag(g_o_iss_out_rob_tag),
      .o_iss_out_addr(g_o_iss_out_addr),
      .o_iss_out_is_mmio(g_o_iss_out_is_mmio),
      .o_iss_out_needs_sq(g_o_iss_out_needs_sq),
      .o_iss_out_is_sc(g_o_iss_out_is_sc),
      .o_iss_out_is_cmo(g_o_iss_out_is_cmo),
      .o_iss_out_store_data(g_o_iss_out_store_data),
      .o_iss_out_amo_rs2(g_o_iss_out_amo_rs2),
      .o_iss_out_cheri(g_o_iss_out_cheri),
      .o_iss_out_y_fault(g_o_iss_out_y_fault),
      .o_iss_out_y_load_clear(g_o_iss_out_y_load_clear),
      .o_pre_rob_tag(g_o_pre_rob_tag),
      .o_pre_needs_lq(g_o_pre_needs_lq),
      .o_stall(g_o_stall),
      .i_early_valid(i_early_valid),
      .i_early_va(i_early_va),
      .i_early2_valid(i_early2_valid),
      .i_early2_va(i_early2_va),
      .o_early_ok(g_o_early_ok),
      .o_early_pa(g_o_early_pa),
      .o_early_is_mmio(g_o_early_is_mmio),
      .o_early2_ok(g_o_early2_ok),
      .o_early2_pa(g_o_early2_pa),
      .o_early2_is_mmio(g_o_early2_is_mmio),
      .o_walk_req_valid(g_o_walk_req_valid),
      .i_walk_req_ready(i_walk_req_ready),
      .o_walk_vpn(g_o_walk_vpn),
      .o_walk_hold(g_o_walk_hold),
      .i_walk_resp_valid(i_walk_resp_valid),
      .i_tlb_flush(i_tlb_flush),
      .i_iss_size(i_iss_size),
      .o_iss_out_fault(g_o_iss_out_fault),
      .i_walk_resp(i_walk_resp),
      .f_state(g_f_state),
      .f_bypass(g_f_bypass),
      .f_s1_move(g_f_s1_move),
      .f_match(g_f_match),
      .f_level(g_f_level),
      .f_leaf(g_f_leaf),
      .f_install(g_f_install)
  );
  gate c (
      .i_clk(i_clk),
      .i_rst_n(i_rst_n),
      .i_active(i_active),
      .i_sum(i_sum),
      .i_mxr(i_mxr),
      .i_eff_priv_u(i_eff_priv_u),
      .i_trap_misaligned(i_trap_misaligned),
      .i_tlb_invalidate(i_tlb_invalidate),
      .i_asid(i_asid),
      .i_flush_all(i_flush_all),
      .i_flush_en(i_flush_en),
      .i_flush_tag(i_flush_tag),
      .i_head_tag(i_head_tag),
      .i_iss_valid(i_iss_valid),
      .i_iss_rob_tag(i_iss_rob_tag),
      .i_iss_base(i_iss_base),
      .i_iss_offset(i_iss_offset),
      .i_iss_needs_sq(i_iss_needs_sq),
      .i_iss_store_perms(i_iss_store_perms),
      .i_iss_is_sc(i_iss_is_sc),
      .i_iss_is_cmo(i_iss_is_cmo),
      .i_iss_atomic(i_iss_atomic),
      .i_iss_store_data(i_iss_store_data),
      .i_iss_amo_rs2(i_iss_amo_rs2),
      .i_iss_cheri(i_iss_cheri),
      .i_yrge(i_yrge),
      .i_uyrg(i_uyrg),
      .i_syrg(i_syrg),
      .i_iss_y_cap(i_iss_y_cap),
      .i_iss_y_store_tag(i_iss_y_store_tag),
      .i_iss_y_load_c(i_iss_y_load_c),
      .i_walk_resp_rvy(i_walk_resp_rvy),
      .o_iss_out_valid(c_o_iss_out_valid),
      .o_iss_out_lq_capture_valid(c_o_iss_out_lq_capture_valid),
      .o_iss_out_sq_capture_valid(c_o_iss_out_sq_capture_valid),
      .o_iss_out_rob_tag(c_o_iss_out_rob_tag),
      .o_iss_out_addr(c_o_iss_out_addr),
      .o_iss_out_is_mmio(c_o_iss_out_is_mmio),
      .o_iss_out_pbmt_io(c_o_iss_out_pbmt_io),
      .o_iss_out_needs_sq(c_o_iss_out_needs_sq),
      .o_iss_out_is_sc(c_o_iss_out_is_sc),
      .o_iss_out_is_cmo(c_o_iss_out_is_cmo),
      .o_iss_out_store_data(c_o_iss_out_store_data),
      .o_iss_out_amo_rs2(c_o_iss_out_amo_rs2),
      .o_iss_out_cheri(c_o_iss_out_cheri),
      .o_iss_out_y_fault(c_o_iss_out_y_fault),
      .o_iss_out_y_load_clear(c_o_iss_out_y_load_clear),
      .o_pre_rob_tag(c_o_pre_rob_tag),
      .o_pre_needs_lq(c_o_pre_needs_lq),
      .o_stall(c_o_stall),
      .i_early_valid(i_early_valid),
      .i_early_va(i_early_va),
      .i_early2_valid(i_early2_valid),
      .i_early2_va(i_early2_va),
      .o_early_ok(c_o_early_ok),
      .o_early_pa(c_o_early_pa),
      .o_early_is_mmio(c_o_early_is_mmio),
      .o_early2_ok(c_o_early2_ok),
      .o_early2_pa(c_o_early2_pa),
      .o_early2_is_mmio(c_o_early2_is_mmio),
      .o_walk_req_valid(c_o_walk_req_valid),
      .i_walk_req_ready(i_walk_req_ready),
      .o_walk_vpn(c_o_walk_vpn),
      .o_walk_hold(c_o_walk_hold),
      .i_walk_resp_valid(i_walk_resp_valid),
      .i_tlb_flush(i_tlb_flush),
      .i_iss_size(i_iss_size),
      .o_iss_out_fault(c_o_iss_out_fault),
      .i_walk_resp(i_walk_resp),
      .f_state(c_f_state),
      .f_bypass(c_f_bypass),
      .f_s1_move(c_f_s1_move),
      .f_match(c_f_match),
      .f_level(c_f_level),
      .f_leaf(c_f_leaf),
      .f_install(c_f_install)
  );
  // The original DMMU has no IO output. Read PBMT from its stored leaves
  // and select the lowest matching entry independently of the PPN tree.
  // Without an issue match the tree carries the last entry's payload.
  wire  [31:0] entry_pbmt = {g_f_state[17579:17568], g_f_state[17547:17528]};
  logic [ 1:0] leaf_pbmt;
  always_comb begin
    leaf_pbmt = entry_pbmt[31:30];
    if (g_f_s1_move) begin
      leaf_pbmt = i_walk_resp[82:81];
      if (g_f_leaf[17]) leaf_pbmt = g_f_leaf[21:20];
      if (g_f_leaf[16]) leaf_pbmt = g_f_leaf[19:18];
    end
    for (int e = 15; e >= 0; e--) begin
      if (g_f_s1_move ? g_f_leaf[e] : g_f_match[e]) leaf_pbmt = entry_pbmt[2*e+:2];
    end
  end
  reg expected_pbmt_io;
  always @(posedge i_clk) expected_pbmt_io <= leaf_pbmt == 2'd2;

  reg past_valid = 1'b0;
  initial assume (!i_rst_n);
  // Pair arbitrary initial payload and RAM contents; choose no data values.
  initial assume (g_f_state == c_f_state);
  always @(posedge i_clk) past_valid <= 1'b1;
  always_comb begin
    p_started : assert (past_valid || $initstate);
    if (past_valid) begin
      p_o_iss_out_valid : assert (g_o_iss_out_valid == c_o_iss_out_valid);
      p_o_iss_out_lq_capture_valid :
      assert (g_o_iss_out_lq_capture_valid == c_o_iss_out_lq_capture_valid);
      p_o_iss_out_sq_capture_valid :
      assert (g_o_iss_out_sq_capture_valid == c_o_iss_out_sq_capture_valid);
      p_o_iss_out_rob_tag : assert (g_o_iss_out_rob_tag == c_o_iss_out_rob_tag);
      p_o_iss_out_addr : assert (g_o_iss_out_addr == c_o_iss_out_addr);
      p_o_iss_out_is_mmio : assert (g_o_iss_out_is_mmio == c_o_iss_out_is_mmio);
      p_leaf_sources : assert (g_f_leaf == c_f_leaf);
      p_o_iss_out_pbmt_io : assert (expected_pbmt_io == c_o_iss_out_pbmt_io);
      p_o_iss_out_needs_sq : assert (g_o_iss_out_needs_sq == c_o_iss_out_needs_sq);
      p_o_iss_out_is_sc : assert (g_o_iss_out_is_sc == c_o_iss_out_is_sc);
      p_o_iss_out_is_cmo : assert (g_o_iss_out_is_cmo == c_o_iss_out_is_cmo);
      p_o_iss_out_store_data : assert (g_o_iss_out_store_data == c_o_iss_out_store_data);
      p_o_iss_out_amo_rs2 : assert (g_o_iss_out_amo_rs2 == c_o_iss_out_amo_rs2);
      p_o_iss_out_cheri : assert (g_o_iss_out_cheri == c_o_iss_out_cheri);
      p_o_iss_out_y_fault : assert (g_o_iss_out_y_fault == c_o_iss_out_y_fault);
      p_o_iss_out_y_load_clear : assert (g_o_iss_out_y_load_clear == c_o_iss_out_y_load_clear);
      p_o_pre_rob_tag : assert (g_o_pre_rob_tag == c_o_pre_rob_tag);
      p_o_pre_needs_lq : assert (g_o_pre_needs_lq == c_o_pre_needs_lq);
      p_o_stall : assert (g_o_stall == c_o_stall);
      p_o_early_ok : assert (g_o_early_ok == c_o_early_ok);
      p_o_early_pa : assert (g_o_early_pa == c_o_early_pa);
      p_o_early_is_mmio : assert (g_o_early_is_mmio == c_o_early_is_mmio);
      p_o_early2_ok : assert (g_o_early2_ok == c_o_early2_ok);
      p_o_early2_pa : assert (g_o_early2_pa == c_o_early2_pa);
      p_o_early2_is_mmio : assert (g_o_early2_is_mmio == c_o_early2_is_mmio);
      p_o_walk_req_valid : assert (g_o_walk_req_valid == c_o_walk_req_valid);
      p_o_walk_vpn : assert (g_o_walk_vpn == c_o_walk_vpn);
      p_o_walk_hold : assert (g_o_walk_hold == c_o_walk_hold);
      p_o_iss_out_fault : assert (g_o_iss_out_fault == c_o_iss_out_fault);
      p_f_state : assert (g_f_state == c_f_state);
      p_f_bypass : assert (g_f_bypass == c_f_bypass);
      p_f_s1_move : assert (g_f_s1_move == c_f_s1_move);
      p_f_match : assert (g_f_match == c_f_match);
      p_f_level : assert (g_f_level == c_f_level);
      p_f_install : assert (g_f_install == c_f_install);
      // s1c_valid_q
      p_state_0 : assert (g_f_state[255:0] == c_f_state[255:0]);
      // s0_q
      p_state_1 : assert (g_f_state[459:256] == c_f_state[459:256]);
      // s1_q
      p_state_2 : assert (g_f_state[663:460] == c_f_state[663:460]);
      // s1c_repl_q
      p_state_3 : assert (g_f_state[791:664] == c_f_state[791:664]);
      // tlb_vpn
      p_state_4 : assert (g_f_state[872:792] == c_f_state[872:792]);
      // e1_va_q
      p_state_5 : assert (g_f_state[936:873] == c_f_state[936:873]);
      // e2_va_q
      p_state_6 : assert (g_f_state[1000:937] == c_f_state[1000:937]);
      // s2_va_q
      p_state_7 : assert (g_f_state[1064:1001] == c_f_state[1064:1001]);
      // o_early_pa
      p_state_8 : assert (g_f_state[1128:1065] == c_f_state[1128:1065]);
      // o_early2_pa
      p_state_9 : assert (g_f_state[1192:1129] == c_f_state[1192:1129]);
      // s2_amo_rs2_q
      p_state_10 : assert (g_f_state[1256:1193] == c_f_state[1256:1193]);
      // s2_store_data_q
      p_state_11 : assert (g_f_state[1320:1257] == c_f_state[1320:1257]);
      // s1c_ram0[0]
      p_state_12 : assert (g_f_state[1378:1321] == c_f_state[1378:1321]);
      // s1c_ram0[1]
      p_state_13 : assert (g_f_state[1436:1379] == c_f_state[1436:1379]);
      // s1c_ram0[2]
      p_state_14 : assert (g_f_state[1494:1437] == c_f_state[1494:1437]);
      // s1c_ram0[3]
      p_state_15 : assert (g_f_state[1552:1495] == c_f_state[1552:1495]);
      // s1c_ram0[4]
      p_state_16 : assert (g_f_state[1610:1553] == c_f_state[1610:1553]);
      // s1c_ram0[5]
      p_state_17 : assert (g_f_state[1668:1611] == c_f_state[1668:1611]);
      // s1c_ram0[6]
      p_state_18 : assert (g_f_state[1726:1669] == c_f_state[1726:1669]);
      // s1c_ram0[7]
      p_state_19 : assert (g_f_state[1784:1727] == c_f_state[1784:1727]);
      // s1c_ram0[8]
      p_state_20 : assert (g_f_state[1842:1785] == c_f_state[1842:1785]);
      // s1c_ram0[9]
      p_state_21 : assert (g_f_state[1900:1843] == c_f_state[1900:1843]);
      // s1c_ram1[0]
      p_state_22 : assert (g_f_state[1958:1901] == c_f_state[1958:1901]);
      // s1c_ram1[1]
      p_state_23 : assert (g_f_state[2016:1959] == c_f_state[2016:1959]);
      // s1c_ram1[2]
      p_state_24 : assert (g_f_state[2074:2017] == c_f_state[2074:2017]);
      // s1c_ram1[3]
      p_state_25 : assert (g_f_state[2132:2075] == c_f_state[2132:2075]);
      // s1c_ram1[4]
      p_state_26 : assert (g_f_state[2190:2133] == c_f_state[2190:2133]);
      // s1c_ram1[5]
      p_state_27 : assert (g_f_state[2248:2191] == c_f_state[2248:2191]);
      // s1c_ram1[6]
      p_state_28 : assert (g_f_state[2306:2249] == c_f_state[2306:2249]);
      // s1c_ram1[7]
      p_state_29 : assert (g_f_state[2364:2307] == c_f_state[2364:2307]);
      // s1c_ram1[8]
      p_state_30 : assert (g_f_state[2422:2365] == c_f_state[2422:2365]);
      // s1c_ram1[9]
      p_state_31 : assert (g_f_state[2480:2423] == c_f_state[2480:2423]);
      // s1c_ram0[10]
      p_state_32 : assert (g_f_state[2538:2481] == c_f_state[2538:2481]);
      // s1c_ram0[11]
      p_state_33 : assert (g_f_state[2596:2539] == c_f_state[2596:2539]);
      // s1c_ram0[12]
      p_state_34 : assert (g_f_state[2654:2597] == c_f_state[2654:2597]);
      // s1c_ram0[13]
      p_state_35 : assert (g_f_state[2712:2655] == c_f_state[2712:2655]);
      // s1c_ram0[14]
      p_state_36 : assert (g_f_state[2770:2713] == c_f_state[2770:2713]);
      // s1c_ram0[15]
      p_state_37 : assert (g_f_state[2828:2771] == c_f_state[2828:2771]);
      // s1c_ram0[16]
      p_state_38 : assert (g_f_state[2886:2829] == c_f_state[2886:2829]);
      // s1c_ram0[17]
      p_state_39 : assert (g_f_state[2944:2887] == c_f_state[2944:2887]);
      // s1c_ram0[18]
      p_state_40 : assert (g_f_state[3002:2945] == c_f_state[3002:2945]);
      // s1c_ram0[19]
      p_state_41 : assert (g_f_state[3060:3003] == c_f_state[3060:3003]);
      // s1c_ram0[20]
      p_state_42 : assert (g_f_state[3118:3061] == c_f_state[3118:3061]);
      // s1c_ram0[21]
      p_state_43 : assert (g_f_state[3176:3119] == c_f_state[3176:3119]);
      // s1c_ram0[22]
      p_state_44 : assert (g_f_state[3234:3177] == c_f_state[3234:3177]);
      // s1c_ram0[23]
      p_state_45 : assert (g_f_state[3292:3235] == c_f_state[3292:3235]);
      // s1c_ram0[24]
      p_state_46 : assert (g_f_state[3350:3293] == c_f_state[3350:3293]);
      // s1c_ram0[25]
      p_state_47 : assert (g_f_state[3408:3351] == c_f_state[3408:3351]);
      // s1c_ram0[26]
      p_state_48 : assert (g_f_state[3466:3409] == c_f_state[3466:3409]);
      // s1c_ram0[27]
      p_state_49 : assert (g_f_state[3524:3467] == c_f_state[3524:3467]);
      // s1c_ram0[28]
      p_state_50 : assert (g_f_state[3582:3525] == c_f_state[3582:3525]);
      // s1c_ram0[29]
      p_state_51 : assert (g_f_state[3640:3583] == c_f_state[3640:3583]);
      // s1c_ram0[30]
      p_state_52 : assert (g_f_state[3698:3641] == c_f_state[3698:3641]);
      // s1c_ram0[31]
      p_state_53 : assert (g_f_state[3756:3699] == c_f_state[3756:3699]);
      // s1c_ram0[32]
      p_state_54 : assert (g_f_state[3814:3757] == c_f_state[3814:3757]);
      // s1c_ram0[33]
      p_state_55 : assert (g_f_state[3872:3815] == c_f_state[3872:3815]);
      // s1c_ram0[34]
      p_state_56 : assert (g_f_state[3930:3873] == c_f_state[3930:3873]);
      // s1c_ram0[35]
      p_state_57 : assert (g_f_state[3988:3931] == c_f_state[3988:3931]);
      // s1c_ram0[36]
      p_state_58 : assert (g_f_state[4046:3989] == c_f_state[4046:3989]);
      // s1c_ram0[37]
      p_state_59 : assert (g_f_state[4104:4047] == c_f_state[4104:4047]);
      // s1c_ram0[38]
      p_state_60 : assert (g_f_state[4162:4105] == c_f_state[4162:4105]);
      // s1c_ram0[39]
      p_state_61 : assert (g_f_state[4220:4163] == c_f_state[4220:4163]);
      // s1c_ram0[40]
      p_state_62 : assert (g_f_state[4278:4221] == c_f_state[4278:4221]);
      // s1c_ram0[41]
      p_state_63 : assert (g_f_state[4336:4279] == c_f_state[4336:4279]);
      // s1c_ram0[42]
      p_state_64 : assert (g_f_state[4394:4337] == c_f_state[4394:4337]);
      // s1c_ram0[43]
      p_state_65 : assert (g_f_state[4452:4395] == c_f_state[4452:4395]);
      // s1c_ram0[44]
      p_state_66 : assert (g_f_state[4510:4453] == c_f_state[4510:4453]);
      // s1c_ram0[45]
      p_state_67 : assert (g_f_state[4568:4511] == c_f_state[4568:4511]);
      // s1c_ram0[46]
      p_state_68 : assert (g_f_state[4626:4569] == c_f_state[4626:4569]);
      // s1c_ram0[47]
      p_state_69 : assert (g_f_state[4684:4627] == c_f_state[4684:4627]);
      // s1c_ram0[48]
      p_state_70 : assert (g_f_state[4742:4685] == c_f_state[4742:4685]);
      // s1c_ram0[49]
      p_state_71 : assert (g_f_state[4800:4743] == c_f_state[4800:4743]);
      // s1c_ram0[50]
      p_state_72 : assert (g_f_state[4858:4801] == c_f_state[4858:4801]);
      // s1c_ram0[51]
      p_state_73 : assert (g_f_state[4916:4859] == c_f_state[4916:4859]);
      // s1c_ram0[52]
      p_state_74 : assert (g_f_state[4974:4917] == c_f_state[4974:4917]);
      // s1c_ram0[53]
      p_state_75 : assert (g_f_state[5032:4975] == c_f_state[5032:4975]);
      // s1c_ram0[54]
      p_state_76 : assert (g_f_state[5090:5033] == c_f_state[5090:5033]);
      // s1c_ram0[55]
      p_state_77 : assert (g_f_state[5148:5091] == c_f_state[5148:5091]);
      // s1c_ram0[56]
      p_state_78 : assert (g_f_state[5206:5149] == c_f_state[5206:5149]);
      // s1c_ram0[57]
      p_state_79 : assert (g_f_state[5264:5207] == c_f_state[5264:5207]);
      // s1c_ram0[58]
      p_state_80 : assert (g_f_state[5322:5265] == c_f_state[5322:5265]);
      // s1c_ram0[59]
      p_state_81 : assert (g_f_state[5380:5323] == c_f_state[5380:5323]);
      // s1c_ram0[60]
      p_state_82 : assert (g_f_state[5438:5381] == c_f_state[5438:5381]);
      // s1c_ram0[61]
      p_state_83 : assert (g_f_state[5496:5439] == c_f_state[5496:5439]);
      // s1c_ram0[62]
      p_state_84 : assert (g_f_state[5554:5497] == c_f_state[5554:5497]);
      // s1c_ram0[63]
      p_state_85 : assert (g_f_state[5612:5555] == c_f_state[5612:5555]);
      // s1c_ram0[64]
      p_state_86 : assert (g_f_state[5670:5613] == c_f_state[5670:5613]);
      // s1c_ram0[65]
      p_state_87 : assert (g_f_state[5728:5671] == c_f_state[5728:5671]);
      // s1c_ram0[66]
      p_state_88 : assert (g_f_state[5786:5729] == c_f_state[5786:5729]);
      // s1c_ram0[67]
      p_state_89 : assert (g_f_state[5844:5787] == c_f_state[5844:5787]);
      // s1c_ram0[68]
      p_state_90 : assert (g_f_state[5902:5845] == c_f_state[5902:5845]);
      // s1c_ram0[69]
      p_state_91 : assert (g_f_state[5960:5903] == c_f_state[5960:5903]);
      // s1c_ram0[70]
      p_state_92 : assert (g_f_state[6018:5961] == c_f_state[6018:5961]);
      // s1c_ram0[71]
      p_state_93 : assert (g_f_state[6076:6019] == c_f_state[6076:6019]);
      // s1c_ram0[72]
      p_state_94 : assert (g_f_state[6134:6077] == c_f_state[6134:6077]);
      // s1c_ram0[73]
      p_state_95 : assert (g_f_state[6192:6135] == c_f_state[6192:6135]);
      // s1c_ram0[74]
      p_state_96 : assert (g_f_state[6250:6193] == c_f_state[6250:6193]);
      // s1c_ram0[75]
      p_state_97 : assert (g_f_state[6308:6251] == c_f_state[6308:6251]);
      // s1c_ram0[76]
      p_state_98 : assert (g_f_state[6366:6309] == c_f_state[6366:6309]);
      // s1c_ram0[77]
      p_state_99 : assert (g_f_state[6424:6367] == c_f_state[6424:6367]);
      // s1c_ram0[78]
      p_state_100 : assert (g_f_state[6482:6425] == c_f_state[6482:6425]);
      // s1c_ram0[79]
      p_state_101 : assert (g_f_state[6540:6483] == c_f_state[6540:6483]);
      // s1c_ram0[80]
      p_state_102 : assert (g_f_state[6598:6541] == c_f_state[6598:6541]);
      // s1c_ram0[81]
      p_state_103 : assert (g_f_state[6656:6599] == c_f_state[6656:6599]);
      // s1c_ram0[82]
      p_state_104 : assert (g_f_state[6714:6657] == c_f_state[6714:6657]);
      // s1c_ram0[83]
      p_state_105 : assert (g_f_state[6772:6715] == c_f_state[6772:6715]);
      // s1c_ram0[84]
      p_state_106 : assert (g_f_state[6830:6773] == c_f_state[6830:6773]);
      // s1c_ram0[85]
      p_state_107 : assert (g_f_state[6888:6831] == c_f_state[6888:6831]);
      // s1c_ram0[86]
      p_state_108 : assert (g_f_state[6946:6889] == c_f_state[6946:6889]);
      // s1c_ram0[87]
      p_state_109 : assert (g_f_state[7004:6947] == c_f_state[7004:6947]);
      // s1c_ram0[88]
      p_state_110 : assert (g_f_state[7062:7005] == c_f_state[7062:7005]);
      // s1c_ram0[89]
      p_state_111 : assert (g_f_state[7120:7063] == c_f_state[7120:7063]);
      // s1c_ram0[90]
      p_state_112 : assert (g_f_state[7178:7121] == c_f_state[7178:7121]);
      // s1c_ram0[91]
      p_state_113 : assert (g_f_state[7236:7179] == c_f_state[7236:7179]);
      // s1c_ram0[92]
      p_state_114 : assert (g_f_state[7294:7237] == c_f_state[7294:7237]);
      // s1c_ram0[93]
      p_state_115 : assert (g_f_state[7352:7295] == c_f_state[7352:7295]);
      // s1c_ram0[94]
      p_state_116 : assert (g_f_state[7410:7353] == c_f_state[7410:7353]);
      // s1c_ram0[95]
      p_state_117 : assert (g_f_state[7468:7411] == c_f_state[7468:7411]);
      // s1c_ram0[96]
      p_state_118 : assert (g_f_state[7526:7469] == c_f_state[7526:7469]);
      // s1c_ram0[97]
      p_state_119 : assert (g_f_state[7584:7527] == c_f_state[7584:7527]);
      // s1c_ram0[98]
      p_state_120 : assert (g_f_state[7642:7585] == c_f_state[7642:7585]);
      // s1c_ram0[99]
      p_state_121 : assert (g_f_state[7700:7643] == c_f_state[7700:7643]);
      // s1c_ram1[10]
      p_state_122 : assert (g_f_state[7758:7701] == c_f_state[7758:7701]);
      // s1c_ram1[11]
      p_state_123 : assert (g_f_state[7816:7759] == c_f_state[7816:7759]);
      // s1c_ram1[12]
      p_state_124 : assert (g_f_state[7874:7817] == c_f_state[7874:7817]);
      // s1c_ram1[13]
      p_state_125 : assert (g_f_state[7932:7875] == c_f_state[7932:7875]);
      // s1c_ram1[14]
      p_state_126 : assert (g_f_state[7990:7933] == c_f_state[7990:7933]);
      // s1c_ram1[15]
      p_state_127 : assert (g_f_state[8048:7991] == c_f_state[8048:7991]);
      // s1c_ram1[16]
      p_state_128 : assert (g_f_state[8106:8049] == c_f_state[8106:8049]);
      // s1c_ram1[17]
      p_state_129 : assert (g_f_state[8164:8107] == c_f_state[8164:8107]);
      // s1c_ram1[18]
      p_state_130 : assert (g_f_state[8222:8165] == c_f_state[8222:8165]);
      // s1c_ram1[19]
      p_state_131 : assert (g_f_state[8280:8223] == c_f_state[8280:8223]);
      // s1c_ram1[20]
      p_state_132 : assert (g_f_state[8338:8281] == c_f_state[8338:8281]);
      // s1c_ram1[21]
      p_state_133 : assert (g_f_state[8396:8339] == c_f_state[8396:8339]);
      // s1c_ram1[22]
      p_state_134 : assert (g_f_state[8454:8397] == c_f_state[8454:8397]);
      // s1c_ram1[23]
      p_state_135 : assert (g_f_state[8512:8455] == c_f_state[8512:8455]);
      // s1c_ram1[24]
      p_state_136 : assert (g_f_state[8570:8513] == c_f_state[8570:8513]);
      // s1c_ram1[25]
      p_state_137 : assert (g_f_state[8628:8571] == c_f_state[8628:8571]);
      // s1c_ram1[26]
      p_state_138 : assert (g_f_state[8686:8629] == c_f_state[8686:8629]);
      // s1c_ram1[27]
      p_state_139 : assert (g_f_state[8744:8687] == c_f_state[8744:8687]);
      // s1c_ram1[28]
      p_state_140 : assert (g_f_state[8802:8745] == c_f_state[8802:8745]);
      // s1c_ram1[29]
      p_state_141 : assert (g_f_state[8860:8803] == c_f_state[8860:8803]);
      // s1c_ram1[30]
      p_state_142 : assert (g_f_state[8918:8861] == c_f_state[8918:8861]);
      // s1c_ram1[31]
      p_state_143 : assert (g_f_state[8976:8919] == c_f_state[8976:8919]);
      // s1c_ram1[32]
      p_state_144 : assert (g_f_state[9034:8977] == c_f_state[9034:8977]);
      // s1c_ram1[33]
      p_state_145 : assert (g_f_state[9092:9035] == c_f_state[9092:9035]);
      // s1c_ram1[34]
      p_state_146 : assert (g_f_state[9150:9093] == c_f_state[9150:9093]);
      // s1c_ram1[35]
      p_state_147 : assert (g_f_state[9208:9151] == c_f_state[9208:9151]);
      // s1c_ram1[36]
      p_state_148 : assert (g_f_state[9266:9209] == c_f_state[9266:9209]);
      // s1c_ram1[37]
      p_state_149 : assert (g_f_state[9324:9267] == c_f_state[9324:9267]);
      // s1c_ram1[38]
      p_state_150 : assert (g_f_state[9382:9325] == c_f_state[9382:9325]);
      // s1c_ram1[39]
      p_state_151 : assert (g_f_state[9440:9383] == c_f_state[9440:9383]);
      // s1c_ram1[40]
      p_state_152 : assert (g_f_state[9498:9441] == c_f_state[9498:9441]);
      // s1c_ram1[41]
      p_state_153 : assert (g_f_state[9556:9499] == c_f_state[9556:9499]);
      // s1c_ram1[42]
      p_state_154 : assert (g_f_state[9614:9557] == c_f_state[9614:9557]);
      // s1c_ram1[43]
      p_state_155 : assert (g_f_state[9672:9615] == c_f_state[9672:9615]);
      // s1c_ram1[44]
      p_state_156 : assert (g_f_state[9730:9673] == c_f_state[9730:9673]);
      // s1c_ram1[45]
      p_state_157 : assert (g_f_state[9788:9731] == c_f_state[9788:9731]);
      // s1c_ram1[46]
      p_state_158 : assert (g_f_state[9846:9789] == c_f_state[9846:9789]);
      // s1c_ram1[47]
      p_state_159 : assert (g_f_state[9904:9847] == c_f_state[9904:9847]);
      // s1c_ram1[48]
      p_state_160 : assert (g_f_state[9962:9905] == c_f_state[9962:9905]);
      // s1c_ram1[49]
      p_state_161 : assert (g_f_state[10020:9963] == c_f_state[10020:9963]);
      // s1c_ram1[50]
      p_state_162 : assert (g_f_state[10078:10021] == c_f_state[10078:10021]);
      // s1c_ram1[51]
      p_state_163 : assert (g_f_state[10136:10079] == c_f_state[10136:10079]);
      // s1c_ram1[52]
      p_state_164 : assert (g_f_state[10194:10137] == c_f_state[10194:10137]);
      // s1c_ram1[53]
      p_state_165 : assert (g_f_state[10252:10195] == c_f_state[10252:10195]);
      // s1c_ram1[54]
      p_state_166 : assert (g_f_state[10310:10253] == c_f_state[10310:10253]);
      // s1c_ram1[55]
      p_state_167 : assert (g_f_state[10368:10311] == c_f_state[10368:10311]);
      // s1c_ram1[56]
      p_state_168 : assert (g_f_state[10426:10369] == c_f_state[10426:10369]);
      // s1c_ram1[57]
      p_state_169 : assert (g_f_state[10484:10427] == c_f_state[10484:10427]);
      // s1c_ram1[58]
      p_state_170 : assert (g_f_state[10542:10485] == c_f_state[10542:10485]);
      // s1c_ram1[59]
      p_state_171 : assert (g_f_state[10600:10543] == c_f_state[10600:10543]);
      // s1c_ram1[60]
      p_state_172 : assert (g_f_state[10658:10601] == c_f_state[10658:10601]);
      // s1c_ram1[61]
      p_state_173 : assert (g_f_state[10716:10659] == c_f_state[10716:10659]);
      // s1c_ram1[62]
      p_state_174 : assert (g_f_state[10774:10717] == c_f_state[10774:10717]);
      // s1c_ram1[63]
      p_state_175 : assert (g_f_state[10832:10775] == c_f_state[10832:10775]);
      // s1c_ram1[64]
      p_state_176 : assert (g_f_state[10890:10833] == c_f_state[10890:10833]);
      // s1c_ram1[65]
      p_state_177 : assert (g_f_state[10948:10891] == c_f_state[10948:10891]);
      // s1c_ram1[66]
      p_state_178 : assert (g_f_state[11006:10949] == c_f_state[11006:10949]);
      // s1c_ram1[67]
      p_state_179 : assert (g_f_state[11064:11007] == c_f_state[11064:11007]);
      // s1c_ram1[68]
      p_state_180 : assert (g_f_state[11122:11065] == c_f_state[11122:11065]);
      // s1c_ram1[69]
      p_state_181 : assert (g_f_state[11180:11123] == c_f_state[11180:11123]);
      // s1c_ram1[70]
      p_state_182 : assert (g_f_state[11238:11181] == c_f_state[11238:11181]);
      // s1c_ram1[71]
      p_state_183 : assert (g_f_state[11296:11239] == c_f_state[11296:11239]);
      // s1c_ram1[72]
      p_state_184 : assert (g_f_state[11354:11297] == c_f_state[11354:11297]);
      // s1c_ram1[73]
      p_state_185 : assert (g_f_state[11412:11355] == c_f_state[11412:11355]);
      // s1c_ram1[74]
      p_state_186 : assert (g_f_state[11470:11413] == c_f_state[11470:11413]);
      // s1c_ram1[75]
      p_state_187 : assert (g_f_state[11528:11471] == c_f_state[11528:11471]);
      // s1c_ram1[76]
      p_state_188 : assert (g_f_state[11586:11529] == c_f_state[11586:11529]);
      // s1c_ram1[77]
      p_state_189 : assert (g_f_state[11644:11587] == c_f_state[11644:11587]);
      // s1c_ram1[78]
      p_state_190 : assert (g_f_state[11702:11645] == c_f_state[11702:11645]);
      // s1c_ram1[79]
      p_state_191 : assert (g_f_state[11760:11703] == c_f_state[11760:11703]);
      // s1c_ram1[80]
      p_state_192 : assert (g_f_state[11818:11761] == c_f_state[11818:11761]);
      // s1c_ram1[81]
      p_state_193 : assert (g_f_state[11876:11819] == c_f_state[11876:11819]);
      // s1c_ram1[82]
      p_state_194 : assert (g_f_state[11934:11877] == c_f_state[11934:11877]);
      // s1c_ram1[83]
      p_state_195 : assert (g_f_state[11992:11935] == c_f_state[11992:11935]);
      // s1c_ram1[84]
      p_state_196 : assert (g_f_state[12050:11993] == c_f_state[12050:11993]);
      // s1c_ram1[85]
      p_state_197 : assert (g_f_state[12108:12051] == c_f_state[12108:12051]);
      // s1c_ram1[86]
      p_state_198 : assert (g_f_state[12166:12109] == c_f_state[12166:12109]);
      // s1c_ram1[87]
      p_state_199 : assert (g_f_state[12224:12167] == c_f_state[12224:12167]);
      // s1c_ram1[88]
      p_state_200 : assert (g_f_state[12282:12225] == c_f_state[12282:12225]);
      // s1c_ram1[89]
      p_state_201 : assert (g_f_state[12340:12283] == c_f_state[12340:12283]);
      // s1c_ram1[90]
      p_state_202 : assert (g_f_state[12398:12341] == c_f_state[12398:12341]);
      // s1c_ram1[91]
      p_state_203 : assert (g_f_state[12456:12399] == c_f_state[12456:12399]);
      // s1c_ram1[92]
      p_state_204 : assert (g_f_state[12514:12457] == c_f_state[12514:12457]);
      // s1c_ram1[93]
      p_state_205 : assert (g_f_state[12572:12515] == c_f_state[12572:12515]);
      // s1c_ram1[94]
      p_state_206 : assert (g_f_state[12630:12573] == c_f_state[12630:12573]);
      // s1c_ram1[95]
      p_state_207 : assert (g_f_state[12688:12631] == c_f_state[12688:12631]);
      // s1c_ram1[96]
      p_state_208 : assert (g_f_state[12746:12689] == c_f_state[12746:12689]);
      // s1c_ram1[97]
      p_state_209 : assert (g_f_state[12804:12747] == c_f_state[12804:12747]);
      // s1c_ram1[98]
      p_state_210 : assert (g_f_state[12862:12805] == c_f_state[12862:12805]);
      // s1c_ram1[99]
      p_state_211 : assert (g_f_state[12920:12863] == c_f_state[12920:12863]);
      // s1c_ram0[100]
      p_state_212 : assert (g_f_state[12978:12921] == c_f_state[12978:12921]);
      // s1c_ram0[101]
      p_state_213 : assert (g_f_state[13036:12979] == c_f_state[13036:12979]);
      // s1c_ram0[102]
      p_state_214 : assert (g_f_state[13094:13037] == c_f_state[13094:13037]);
      // s1c_ram0[103]
      p_state_215 : assert (g_f_state[13152:13095] == c_f_state[13152:13095]);
      // s1c_ram0[104]
      p_state_216 : assert (g_f_state[13210:13153] == c_f_state[13210:13153]);
      // s1c_ram0[105]
      p_state_217 : assert (g_f_state[13268:13211] == c_f_state[13268:13211]);
      // s1c_ram0[106]
      p_state_218 : assert (g_f_state[13326:13269] == c_f_state[13326:13269]);
      // s1c_ram0[107]
      p_state_219 : assert (g_f_state[13384:13327] == c_f_state[13384:13327]);
      // s1c_ram0[108]
      p_state_220 : assert (g_f_state[13442:13385] == c_f_state[13442:13385]);
      // s1c_ram0[109]
      p_state_221 : assert (g_f_state[13500:13443] == c_f_state[13500:13443]);
      // s1c_ram0[110]
      p_state_222 : assert (g_f_state[13558:13501] == c_f_state[13558:13501]);
      // s1c_ram0[111]
      p_state_223 : assert (g_f_state[13616:13559] == c_f_state[13616:13559]);
      // s1c_ram0[112]
      p_state_224 : assert (g_f_state[13674:13617] == c_f_state[13674:13617]);
      // s1c_ram0[113]
      p_state_225 : assert (g_f_state[13732:13675] == c_f_state[13732:13675]);
      // s1c_ram0[114]
      p_state_226 : assert (g_f_state[13790:13733] == c_f_state[13790:13733]);
      // s1c_ram0[115]
      p_state_227 : assert (g_f_state[13848:13791] == c_f_state[13848:13791]);
      // s1c_ram0[116]
      p_state_228 : assert (g_f_state[13906:13849] == c_f_state[13906:13849]);
      // s1c_ram0[117]
      p_state_229 : assert (g_f_state[13964:13907] == c_f_state[13964:13907]);
      // s1c_ram0[118]
      p_state_230 : assert (g_f_state[14022:13965] == c_f_state[14022:13965]);
      // s1c_ram0[119]
      p_state_231 : assert (g_f_state[14080:14023] == c_f_state[14080:14023]);
      // s1c_ram0[120]
      p_state_232 : assert (g_f_state[14138:14081] == c_f_state[14138:14081]);
      // s1c_ram0[121]
      p_state_233 : assert (g_f_state[14196:14139] == c_f_state[14196:14139]);
      // s1c_ram0[122]
      p_state_234 : assert (g_f_state[14254:14197] == c_f_state[14254:14197]);
      // s1c_ram0[123]
      p_state_235 : assert (g_f_state[14312:14255] == c_f_state[14312:14255]);
      // s1c_ram0[124]
      p_state_236 : assert (g_f_state[14370:14313] == c_f_state[14370:14313]);
      // s1c_ram0[125]
      p_state_237 : assert (g_f_state[14428:14371] == c_f_state[14428:14371]);
      // s1c_ram0[126]
      p_state_238 : assert (g_f_state[14486:14429] == c_f_state[14486:14429]);
      // s1c_ram0[127]
      p_state_239 : assert (g_f_state[14544:14487] == c_f_state[14544:14487]);
      // s1c_ram1[100]
      p_state_240 : assert (g_f_state[14602:14545] == c_f_state[14602:14545]);
      // s1c_ram1[101]
      p_state_241 : assert (g_f_state[14660:14603] == c_f_state[14660:14603]);
      // s1c_ram1[102]
      p_state_242 : assert (g_f_state[14718:14661] == c_f_state[14718:14661]);
      // s1c_ram1[103]
      p_state_243 : assert (g_f_state[14776:14719] == c_f_state[14776:14719]);
      // s1c_ram1[104]
      p_state_244 : assert (g_f_state[14834:14777] == c_f_state[14834:14777]);
      // s1c_ram1[105]
      p_state_245 : assert (g_f_state[14892:14835] == c_f_state[14892:14835]);
      // s1c_ram1[106]
      p_state_246 : assert (g_f_state[14950:14893] == c_f_state[14950:14893]);
      // s1c_ram1[107]
      p_state_247 : assert (g_f_state[15008:14951] == c_f_state[15008:14951]);
      // s1c_ram1[108]
      p_state_248 : assert (g_f_state[15066:15009] == c_f_state[15066:15009]);
      // s1c_ram1[109]
      p_state_249 : assert (g_f_state[15124:15067] == c_f_state[15124:15067]);
      // s1c_ram1[110]
      p_state_250 : assert (g_f_state[15182:15125] == c_f_state[15182:15125]);
      // s1c_ram1[111]
      p_state_251 : assert (g_f_state[15240:15183] == c_f_state[15240:15183]);
      // s1c_ram1[112]
      p_state_252 : assert (g_f_state[15298:15241] == c_f_state[15298:15241]);
      // s1c_ram1[113]
      p_state_253 : assert (g_f_state[15356:15299] == c_f_state[15356:15299]);
      // s1c_ram1[114]
      p_state_254 : assert (g_f_state[15414:15357] == c_f_state[15414:15357]);
      // s1c_ram1[115]
      p_state_255 : assert (g_f_state[15472:15415] == c_f_state[15472:15415]);
      // s1c_ram1[116]
      p_state_256 : assert (g_f_state[15530:15473] == c_f_state[15530:15473]);
      // s1c_ram1[117]
      p_state_257 : assert (g_f_state[15588:15531] == c_f_state[15588:15531]);
      // s1c_ram1[118]
      p_state_258 : assert (g_f_state[15646:15589] == c_f_state[15646:15589]);
      // s1c_ram1[119]
      p_state_259 : assert (g_f_state[15704:15647] == c_f_state[15704:15647]);
      // s1c_ram1[120]
      p_state_260 : assert (g_f_state[15762:15705] == c_f_state[15762:15705]);
      // s1c_ram1[121]
      p_state_261 : assert (g_f_state[15820:15763] == c_f_state[15820:15763]);
      // s1c_ram1[122]
      p_state_262 : assert (g_f_state[15878:15821] == c_f_state[15878:15821]);
      // s1c_ram1[123]
      p_state_263 : assert (g_f_state[15936:15879] == c_f_state[15936:15879]);
      // s1c_ram1[124]
      p_state_264 : assert (g_f_state[15994:15937] == c_f_state[15994:15937]);
      // s1c_ram1[125]
      p_state_265 : assert (g_f_state[16052:15995] == c_f_state[16052:15995]);
      // s1c_ram1[126]
      p_state_266 : assert (g_f_state[16110:16053] == c_f_state[16110:16053]);
      // s1c_ram1[127]
      p_state_267 : assert (g_f_state[16168:16111] == c_f_state[16168:16111]);
      // s1c_fill_wdata_q
      p_state_268 : assert (g_f_state[16226:16169] == c_f_state[16226:16169]);
      // s1c_refill_rd0_q
      p_state_269 : assert (g_f_state[16284:16227] == c_f_state[16284:16227]);
      // s1c_refill_rd1_q
      p_state_270 : assert (g_f_state[16342:16285] == c_f_state[16342:16285]);
      // u_dtlb.e_vpn[0]
      p_state_271 : assert (g_f_state[16369:16343] == c_f_state[16369:16343]);
      // u_dtlb.e_vpn[1]
      p_state_272 : assert (g_f_state[16396:16370] == c_f_state[16396:16370]);
      // u_dtlb.e_vpn[2]
      p_state_273 : assert (g_f_state[16423:16397] == c_f_state[16423:16397]);
      // u_dtlb.e_vpn[3]
      p_state_274 : assert (g_f_state[16450:16424] == c_f_state[16450:16424]);
      // u_dtlb.e_vpn[4]
      p_state_275 : assert (g_f_state[16477:16451] == c_f_state[16477:16451]);
      // u_dtlb.e_vpn[5]
      p_state_276 : assert (g_f_state[16504:16478] == c_f_state[16504:16478]);
      // u_dtlb.e_vpn[6]
      p_state_277 : assert (g_f_state[16531:16505] == c_f_state[16531:16505]);
      // u_dtlb.e_vpn[7]
      p_state_278 : assert (g_f_state[16558:16532] == c_f_state[16558:16532]);
      // u_dtlb.e_vpn[8]
      p_state_279 : assert (g_f_state[16585:16559] == c_f_state[16585:16559]);
      // u_dtlb.e_vpn[9]
      p_state_280 : assert (g_f_state[16612:16586] == c_f_state[16612:16586]);
      // s1c_refill_vpn_q
      p_state_281 : assert (g_f_state[16639:16613] == c_f_state[16639:16613]);
      // u_dtlb.e_vpn[10]
      p_state_282 : assert (g_f_state[16666:16640] == c_f_state[16666:16640]);
      // u_dtlb.e_vpn[11]
      p_state_283 : assert (g_f_state[16693:16667] == c_f_state[16693:16667]);
      // u_dtlb.e_vpn[12]
      p_state_284 : assert (g_f_state[16720:16694] == c_f_state[16720:16694]);
      // u_dtlb.e_vpn[13]
      p_state_285 : assert (g_f_state[16747:16721] == c_f_state[16747:16721]);
      // u_dtlb.e_vpn[14]
      p_state_286 : assert (g_f_state[16774:16748] == c_f_state[16774:16748]);
      // u_dtlb.e_vpn[15]
      p_state_287 : assert (g_f_state[16801:16775] == c_f_state[16801:16775]);
      // s2_ppn_q
      p_state_288 : assert (g_f_state[16821:16802] == c_f_state[16821:16802]);
      // u_dtlb.e_ppn[0]
      p_state_289 : assert (g_f_state[16841:16822] == c_f_state[16841:16822]);
      // u_dtlb.e_ppn[1]
      p_state_290 : assert (g_f_state[16861:16842] == c_f_state[16861:16842]);
      // u_dtlb.e_ppn[2]
      p_state_291 : assert (g_f_state[16881:16862] == c_f_state[16881:16862]);
      // u_dtlb.e_ppn[3]
      p_state_292 : assert (g_f_state[16901:16882] == c_f_state[16901:16882]);
      // u_dtlb.e_ppn[4]
      p_state_293 : assert (g_f_state[16921:16902] == c_f_state[16921:16902]);
      // u_dtlb.e_ppn[5]
      p_state_294 : assert (g_f_state[16941:16922] == c_f_state[16941:16922]);
      // u_dtlb.e_ppn[6]
      p_state_295 : assert (g_f_state[16961:16942] == c_f_state[16961:16942]);
      // u_dtlb.e_ppn[7]
      p_state_296 : assert (g_f_state[16981:16962] == c_f_state[16981:16962]);
      // u_dtlb.e_ppn[8]
      p_state_297 : assert (g_f_state[17001:16982] == c_f_state[17001:16982]);
      // u_dtlb.e_ppn[9]
      p_state_298 : assert (g_f_state[17021:17002] == c_f_state[17021:17002]);
      // u_dtlb.e_ppn[10]
      p_state_299 : assert (g_f_state[17041:17022] == c_f_state[17041:17022]);
      // u_dtlb.e_ppn[11]
      p_state_300 : assert (g_f_state[17061:17042] == c_f_state[17061:17042]);
      // u_dtlb.e_ppn[12]
      p_state_301 : assert (g_f_state[17081:17062] == c_f_state[17081:17062]);
      // u_dtlb.e_ppn[13]
      p_state_302 : assert (g_f_state[17101:17082] == c_f_state[17101:17082]);
      // u_dtlb.e_ppn[14]
      p_state_303 : assert (g_f_state[17121:17102] == c_f_state[17121:17102]);
      // u_dtlb.e_ppn[15]
      p_state_304 : assert (g_f_state[17141:17122] == c_f_state[17141:17122]);
      // entry_high
      p_state_305 : assert (g_f_state[17157:17142] == c_f_state[17157:17142]);
      // u_dtlb.e_d
      p_state_306 : assert (g_f_state[17173:17158] == c_f_state[17173:17158]);
      // u_dtlb.e_g
      p_state_307 : assert (g_f_state[17189:17174] == c_f_state[17189:17174]);
      // u_dtlb.e_r
      p_state_308 : assert (g_f_state[17205:17190] == c_f_state[17205:17190]);
      // u_dtlb.e_u
      p_state_309 : assert (g_f_state[17221:17206] == c_f_state[17221:17206]);
      // u_dtlb.e_w
      p_state_310 : assert (g_f_state[17237:17222] == c_f_state[17237:17222]);
      // u_dtlb.e_x
      p_state_311 : assert (g_f_state[17253:17238] == c_f_state[17253:17238]);
      // entry_whole
      p_state_312 : assert (g_f_state[17269:17254] == c_f_state[17269:17254]);
      // entry_atomic
      p_state_313 : assert (g_f_state[17285:17270] == c_f_state[17285:17270]);
      // entry_device
      p_state_314 : assert (g_f_state[17301:17286] == c_f_state[17301:17286]);
      // entry_load_ok
      p_state_315 : assert (g_f_state[17317:17302] == c_f_state[17317:17302]);
      // entry_store_ok
      p_state_316 : assert (g_f_state[17333:17318] == c_f_state[17333:17318]);
      // u_dtlb.e_valid
      p_state_317 : assert (g_f_state[17349:17334] == c_f_state[17349:17334]);
      // u_dtlb.e_asid[0]
      p_state_318 : assert (g_f_state[17358:17350] == c_f_state[17358:17350]);
      // u_dtlb.e_asid[1]
      p_state_319 : assert (g_f_state[17367:17359] == c_f_state[17367:17359]);
      // u_dtlb.e_asid[2]
      p_state_320 : assert (g_f_state[17376:17368] == c_f_state[17376:17368]);
      // u_dtlb.e_asid[3]
      p_state_321 : assert (g_f_state[17385:17377] == c_f_state[17385:17377]);
      // u_dtlb.e_asid[4]
      p_state_322 : assert (g_f_state[17394:17386] == c_f_state[17394:17386]);
      // u_dtlb.e_asid[5]
      p_state_323 : assert (g_f_state[17403:17395] == c_f_state[17403:17395]);
      // u_dtlb.e_asid[6]
      p_state_324 : assert (g_f_state[17412:17404] == c_f_state[17412:17404]);
      // u_dtlb.e_asid[7]
      p_state_325 : assert (g_f_state[17421:17413] == c_f_state[17421:17413]);
      // u_dtlb.e_asid[8]
      p_state_326 : assert (g_f_state[17430:17422] == c_f_state[17430:17422]);
      // u_dtlb.e_asid[9]
      p_state_327 : assert (g_f_state[17439:17431] == c_f_state[17439:17431]);
      // s1c_refill_asid_q
      p_state_328 : assert (g_f_state[17448:17440] == c_f_state[17448:17440]);
      // u_dtlb.e_asid[10]
      p_state_329 : assert (g_f_state[17457:17449] == c_f_state[17457:17449]);
      // u_dtlb.e_asid[11]
      p_state_330 : assert (g_f_state[17466:17458] == c_f_state[17466:17458]);
      // u_dtlb.e_asid[12]
      p_state_331 : assert (g_f_state[17475:17467] == c_f_state[17475:17467]);
      // u_dtlb.e_asid[13]
      p_state_332 : assert (g_f_state[17484:17476] == c_f_state[17484:17476]);
      // u_dtlb.e_asid[14]
      p_state_333 : assert (g_f_state[17493:17485] == c_f_state[17493:17485]);
      // u_dtlb.e_asid[15]
      p_state_334 : assert (g_f_state[17502:17494] == c_f_state[17502:17494]);
      // s1c_fill_widx_q
      p_state_335 : assert (g_f_state[17509:17503] == c_f_state[17509:17503]);
      // s2_tag_q
      p_state_336 : assert (g_f_state[17514:17510] == c_f_state[17514:17510]);
      // u_dtlb.repl_ptr_q
      p_state_337 : assert (g_f_state[17518:17515] == c_f_state[17518:17515]);
      // u_dtlb.gen_entry_verdicts.perm_context_q
      p_state_338 : assert (g_f_state[17521:17519] == c_f_state[17521:17519]);
      // early_ok_q
      p_state_339 : assert (g_f_state[17523:17522] == c_f_state[17523:17522]);
      // s2_fault_q
      p_state_340 : assert (g_f_state[17525:17524] == c_f_state[17525:17524]);
      // early_mmio_q
      p_state_341 : assert (g_f_state[17527:17526] == c_f_state[17527:17526]);
      // u_dtlb.e_pbmt[0]
      p_state_342 : assert (g_f_state[17529:17528] == c_f_state[17529:17528]);
      // u_dtlb.e_pbmt[1]
      p_state_343 : assert (g_f_state[17531:17530] == c_f_state[17531:17530]);
      // u_dtlb.e_pbmt[2]
      p_state_344 : assert (g_f_state[17533:17532] == c_f_state[17533:17532]);
      // u_dtlb.e_pbmt[3]
      p_state_345 : assert (g_f_state[17535:17534] == c_f_state[17535:17534]);
      // u_dtlb.e_pbmt[4]
      p_state_346 : assert (g_f_state[17537:17536] == c_f_state[17537:17536]);
      // u_dtlb.e_pbmt[5]
      p_state_347 : assert (g_f_state[17539:17538] == c_f_state[17539:17538]);
      // u_dtlb.e_pbmt[6]
      p_state_348 : assert (g_f_state[17541:17540] == c_f_state[17541:17540]);
      // u_dtlb.e_pbmt[7]
      p_state_349 : assert (g_f_state[17543:17542] == c_f_state[17543:17542]);
      // u_dtlb.e_pbmt[8]
      p_state_350 : assert (g_f_state[17545:17544] == c_f_state[17545:17544]);
      // u_dtlb.e_pbmt[9]
      p_state_351 : assert (g_f_state[17547:17546] == c_f_state[17547:17546]);
      // u_dtlb.e_level[0]
      p_state_352 : assert (g_f_state[17549:17548] == c_f_state[17549:17548]);
      // u_dtlb.e_level[1]
      p_state_353 : assert (g_f_state[17551:17550] == c_f_state[17551:17550]);
      // u_dtlb.e_level[2]
      p_state_354 : assert (g_f_state[17553:17552] == c_f_state[17553:17552]);
      // u_dtlb.e_level[3]
      p_state_355 : assert (g_f_state[17555:17554] == c_f_state[17555:17554]);
      // u_dtlb.e_level[4]
      p_state_356 : assert (g_f_state[17557:17556] == c_f_state[17557:17556]);
      // u_dtlb.e_level[5]
      p_state_357 : assert (g_f_state[17559:17558] == c_f_state[17559:17558]);
      // u_dtlb.e_level[6]
      p_state_358 : assert (g_f_state[17561:17560] == c_f_state[17561:17560]);
      // u_dtlb.e_level[7]
      p_state_359 : assert (g_f_state[17563:17562] == c_f_state[17563:17562]);
      // u_dtlb.e_level[8]
      p_state_360 : assert (g_f_state[17565:17564] == c_f_state[17565:17564]);
      // u_dtlb.e_level[9]
      p_state_361 : assert (g_f_state[17567:17566] == c_f_state[17567:17566]);
      // u_dtlb.e_pbmt[10]
      p_state_362 : assert (g_f_state[17569:17568] == c_f_state[17569:17568]);
      // u_dtlb.e_pbmt[11]
      p_state_363 : assert (g_f_state[17571:17570] == c_f_state[17571:17570]);
      // u_dtlb.e_pbmt[12]
      p_state_364 : assert (g_f_state[17573:17572] == c_f_state[17573:17572]);
      // u_dtlb.e_pbmt[13]
      p_state_365 : assert (g_f_state[17575:17574] == c_f_state[17575:17574]);
      // u_dtlb.e_pbmt[14]
      p_state_366 : assert (g_f_state[17577:17576] == c_f_state[17577:17576]);
      // u_dtlb.e_pbmt[15]
      p_state_367 : assert (g_f_state[17579:17578] == c_f_state[17579:17578]);
      // u_dtlb.e_level[10]
      p_state_368 : assert (g_f_state[17581:17580] == c_f_state[17581:17580]);
      // u_dtlb.e_level[11]
      p_state_369 : assert (g_f_state[17583:17582] == c_f_state[17583:17582]);
      // u_dtlb.e_level[12]
      p_state_370 : assert (g_f_state[17585:17584] == c_f_state[17585:17584]);
      // u_dtlb.e_level[13]
      p_state_371 : assert (g_f_state[17587:17586] == c_f_state[17587:17586]);
      // u_dtlb.e_level[14]
      p_state_372 : assert (g_f_state[17589:17588] == c_f_state[17589:17588]);
      // u_dtlb.e_level[15]
      p_state_373 : assert (g_f_state[17591:17590] == c_f_state[17591:17590]);
      // o_stall
      p_state_374 : assert (g_f_state[17592:17592] == c_f_state[17592:17592]);
      // s2_pa_q
      p_state_375 : assert (g_f_state[17593:17593] == c_f_state[17593:17593]);
      // e1_valid_q
      p_state_376 : assert (g_f_state[17594:17594] == c_f_state[17594:17594]);
      // e2_valid_q
      p_state_377 : assert (g_f_state[17595:17595] == c_f_state[17595:17595]);
      // s1_valid_q
      p_state_378 : assert (g_f_state[17596:17596] == c_f_state[17596:17596]);
      // s2_is_sc_q
      p_state_379 : assert (g_f_state[17597:17597] == c_f_state[17597:17597]);
      // s2_valid_q
      p_state_380 : assert (g_f_state[17598:17598] == c_f_state[17598:17598]);
      // s2_is_cmo_q
      p_state_381 : assert (g_f_state[17599:17599] == c_f_state[17599:17599]);
      // s2_is_mmio_q
      p_state_382 : assert (g_f_state[17600:17600] == c_f_state[17600:17600]);
      // s2_needs_sq_q
      p_state_383 : assert (g_f_state[17601:17601] == c_f_state[17601:17601]);
      // s1c_fill_way_q
      p_state_384 : assert (g_f_state[17602:17602] == c_f_state[17602:17602]);
      // s1_walk_asked_q
      p_state_385 : assert (g_f_state[17603:17603] == c_f_state[17603:17603]);
      // s1c_fill_valid_q
      p_state_386 : assert (g_f_state[17604:17604] == c_f_state[17604:17604]);
      // s1c_refill_way_q
      p_state_387 : assert (g_f_state[17605:17605] == c_f_state[17605:17605]);
      // s1c_refill_valid_q
      p_state_388 : assert (g_f_state[17606:17606] == c_f_state[17606:17606]);
    end
  end
  reg installed = 1'b0;
  always @(posedge i_clk) begin
    if (!i_rst_n) installed <= 1'b0;
    else if (g_f_install) installed <= 1'b1;
    if (past_valid && i_rst_n && installed && g_o_iss_out_valid) begin
      c_bypass_load :
      cover ($past(
          i_rst_n && g_f_bypass && !i_iss_needs_sq && !i_iss_store_perms &&
          !i_iss_atomic && !i_iss_is_sc && !i_iss_is_cmo
      ) && !g_o_iss_out_needs_sq && g_o_iss_out_fault == 0 && g_o_iss_out_addr != 0);
      c_bypass_store :
      cover ($past(
          i_rst_n && g_f_bypass && i_iss_needs_sq && i_iss_store_perms &&
          !i_iss_atomic && !i_iss_is_sc && !i_iss_is_cmo
      ) && g_o_iss_out_needs_sq && g_o_iss_out_fault == 0 && g_o_iss_out_addr != 0);
      c_s1_load :
      cover ($past(i_rst_n && g_f_s1_move) && !g_o_iss_out_needs_sq && g_o_iss_out_fault == 0);
      c_s1_store :
      cover ($past(i_rst_n && g_f_s1_move) && g_o_iss_out_needs_sq && g_o_iss_out_fault == 0);
      c_superpage : cover ($past(i_rst_n && g_f_bypass && g_f_match[0] && g_f_level[1:0] == 2));
      c_upper_group :
      cover ($past(i_rst_n && g_f_bypass && !(|g_f_match[5:0]) && |g_f_match[11:6]));
      c_last_group :
      cover ($past(i_rst_n && g_f_bypass && !(|g_f_match[11:0]) && |g_f_match[15:12]));
    end
  end
endmodule
