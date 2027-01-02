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

// Follow one cached drain through the router, the L1D record input and the
// deferred L0 RAM port. An AMO launch owns the write data independently.
module coherence_drain_formal (
    input logic i_clk,
    input logic head_tags_match,
    i_rst,
    i_fatal_stop,
    coherent_cut_hold,
    input logic sq_copies_match,
    input logic amo,
    atomic,
    drain,
    issue,
    cached,
    mmio,
    sc,
    zero,
    input logic [63:0] address,
    bytes,
    input logic [7:0] mask,
    input logic push,
    input logic [riscv_pkg::PhysAddrBits-1:0] l1_addr,
    input logic [63:0] l1_data,
    input logic [7:0] l1_mask,
    input logic conflict,
    match,
    replace_entry,
    wt,
    input logic valid,
    block,
    reset_n,
    flush,
    pending,
    hit,
    input logic [63:0] l0_addr,
    l0_data,
    input logic [7:0] l0_mask,
    input logic update,
    write_en,
    input logic [63:0] payload,
    input logic [7:0] strobe,
    input logic [8:0] index,
    input logic [riscv_pkg::PhysAddrBits-13:0] tag
);
  logic start = 0;
  wire plain = issue && cached && !mmio && !sc && !zero && |mask &&
               !i_fatal_stop && !coherent_cut_hold && !amo && !atomic;
  wire both = plain && valid && !block && !flush && reset_n;
  wire next_update = !conflict && (&mask || (!replace_entry && match));
  // Direct SQ invalidation has its own address. Buffer drains use the
  // port address on both paths and XOR the bank bits with the physical tag.
  wire [8:0] selected = {l1_addr[11:6], l1_addr[5:3] ^ l1_addr[14:12]};
  always_ff @(posedge i_clk) begin
    // The SQ is free. Its two write ports agree after one edge.
    if (!start) assume (i_rst);
    if (start) assume (sq_copies_match);
    // The ROB is free here. rob_occupancy proves its head tag copies.
    if (start) assume (head_tags_match);
    start <= 1;
    if (start && !i_rst && reset_n) begin
      if (plain) begin
        p_l1 :
        assert (push && {l1_data,l1_mask} == {bytes,mask} &&
            l1_addr == address[riscv_pkg::PhysAddrBits-1:0]);
        p_l0 : assert ({l0_data, l0_mask} == {l1_data, l1_mask});
        if (drain)
          p_drain : assert (valid && !block && l0_addr[riscv_pkg::PhysAddrBits-1:0] == l1_addr);
      end
      if (issue && cached && !wt && (coherent_cut_hold || sc || zero))
        p_masked : assert (l0_mask == 0);
      if ($past(both && !i_rst)) begin
        p_decision : assert (update == $past(next_update));
        c_block : cover ($past(drain && conflict) && !update);
        c_consecutive : cover ($past(drain) && update && both && drain);
      end
      if (pending) p_wait : assert (!hit);
      if ($past(both && !i_rst) && update) begin
        p_ram : assert (write_en && {payload, strobe} == $past({l1_data, l1_mask}));
        if ($past(drain))
          p_row : assert ({tag, index} == $past({l1_addr[riscv_pkg::PhysAddrBits-1:12], selected}));
        c_full : cover ($past(drain && &l1_mask));
        c_partial : cover ($past(drain && !(&l1_mask)));
      end
    end
  end
endmodule

bind frost_hart coherence_drain_formal store_crossing (
    .i_clk,
    .head_tags_match(cpu_inst.u_tomasulo.head_tags ==
                     {(VECTOR ? 6 : 5){cpu_inst.u_tomasulo.head_tag}}),
    .i_rst,
    .i_fatal_stop,
    .sq_copies_match({cpu_inst.u_tomasulo.sq_route_en, cpu_inst.u_tomasulo.sq_route_cached,
                       cpu_inst.u_tomasulo.sq_route_sector} ==
                      {cpu_inst.u_tomasulo.sq_wr_en, cpu_inst.u_tomasulo.sq_wr_is_cached,
                       cpu_inst.u_tomasulo.sq_wr_addr[riscv_pkg::XLEN-1:5]}),
    .coherent_cut_hold,
    .amo(cpu_inst.data_mem_request_router_inst.amo_cached_write_launch),
    .atomic(gen_coherent_tier.hart_cache.l1d.atomic_q),
    .drain(cpu_inst.u_tomasulo.wbuf_drain_write),
    .issue(cpu_inst.u_tomasulo.o_sq_mem_write_en),
    .cached(cpu_inst.u_tomasulo.o_sq_mem_write_is_cached),
    .mmio(cpu_inst.u_tomasulo.o_sq_mem_write_is_mmio),
    .sc(cpu_inst.u_tomasulo.o_coherent_write_sc),
    .zero(cpu_inst.u_tomasulo.o_coherent_write_zero),
    .address(cpu_inst.u_tomasulo.o_sq_mem_write_addr),
    .bytes(cpu_inst.u_tomasulo.o_sq_mem_write_data),
    .mask(cpu_inst.u_tomasulo.o_sq_mem_write_byte_en),
    .push(gen_coherent_tier.hart_cache.l1d.store_buffer.i_push),
    .l1_addr(gen_coherent_tier.hart_cache.l1d.store_buffer.i_addr),
    .l1_data(gen_coherent_tier.hart_cache.l1d.store_buffer.i_data),
    .l1_mask(gen_coherent_tier.hart_cache.l1d.store_buffer.i_mask),
    .conflict(
        cpu_inst.u_tomasulo.u_lq.u_l0_cache.gen_store_defer.line_same ||
        cpu_inst.u_tomasulo.u_lq.u_l0_cache.gen_store_defer.inv2_same),
    .match(cpu_inst.u_tomasulo.u_lq.u_l0_cache.gen_store_defer.hit_nofill),
    .replace_entry(cpu_inst.u_tomasulo.u_lq.u_l0_cache.gen_store_defer.replace_entry),
    .wt(cpu_inst.u_tomasulo.l0_store_writethrough),
    .valid(cpu_inst.u_tomasulo.u_lq.u_l0_cache.i_invalidate_valid),
    .block(cpu_inst.u_tomasulo.u_lq.u_l0_cache.i_invalidate_block),
    .reset_n(cpu_inst.u_tomasulo.u_lq.u_l0_cache.i_rst_n),
    .flush(cpu_inst.u_tomasulo.u_lq.u_l0_cache.i_flush_all),
    .pending(cpu_inst.u_tomasulo.u_lq.u_l0_cache.lookup_pending),
    .hit(cpu_inst.u_tomasulo.u_lq.u_l0_cache.o_lookup_hit),
    .l0_addr(cpu_inst.u_tomasulo.u_lq.u_l0_cache.i_invalidate_addr),
    .l0_data(cpu_inst.u_tomasulo.u_lq.u_l0_cache.i_store_data),
    .l0_mask(cpu_inst.u_tomasulo.u_lq.u_l0_cache.i_store_strb),
    .update(cpu_inst.u_tomasulo.u_lq.u_l0_cache.store_update),
    .write_en(cpu_inst.u_tomasulo.u_lq.u_l0_cache.ram_write_en),
    .payload(cpu_inst.u_tomasulo.u_lq.u_l0_cache.ram_data),
    .strobe(cpu_inst.u_tomasulo.u_lq.u_l0_cache.ram_strobe),
    .index(cpu_inst.u_tomasulo.u_lq.u_l0_cache.ram_index),
    .tag(cpu_inst.u_tomasulo.u_lq.u_l0_cache.ram_tag)
);
