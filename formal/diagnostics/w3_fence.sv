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

// Keep the actual allocation, retirement, store drain and serializer paths.
// The witness and safety jobs bind the same observer to the same wrapper.
module w3_fence (
    input logic i_clk,
    input logic i_rst_n,
    input riscv_pkg::reorder_buffer_alloc_req_t i_alloc_req,
    input riscv_pkg::reorder_buffer_alloc_req_t i_alloc_req_2,
    input riscv_pkg::reorder_buffer_alloc_resp_t o_alloc_resp,
    input riscv_pkg::reorder_buffer_alloc_resp_t o_alloc_resp_2,
    input riscv_pkg::reorder_buffer_commit_t o_commit_comb,
    input riscv_pkg::reorder_buffer_commit_t o_commit_comb_2,
    input logic i_flush_en,
    input logic i_flush_all,
    input logic i_flush_after_head_commit,
    input logic [riscv_pkg::ReorderBufferTagWidth-1:0] head_tag,
    input logic [riscv_pkg::ReorderBufferTagWidth-1:0] i_flush_tag,
    input logic [riscv_pkg::ReorderBufferTagWidth:0] o_rob_count,
    input logic o_commit_misprediction_raw,
    input logic [2:0] wbuf_count,
    input logic sq_store_pending,
    input logic lq_sq_empty,
    input logic wbuf_drain_write,
    input logic o_coherent_write_zero,
    input logic o_sq_mem_write_en,
    input logic i_sq_mem_write_done,
    input logic i_sq_mem_write_error
);
  // A branch never serializes. SFENCE.VMA and xRET subtypes are qualifiers.
  function automatic logic legal_class(input riscv_pkg::reorder_buffer_alloc_req_t req);
    logic [4:0] serial;
    serial = {req.is_wfi, req.is_csr, req.is_fence, req.is_fence_i, req.is_mret};
    return !req.alloc_valid || ($onehot0(serial) && !(req.is_branch && |serial));
  endfunction

  // The same reset, class, recovery and router premises as the memory
  // boundary. A cut after a retired head need not name a live entry.
  logic started = 0;
  logic recovery, plain, zero;
  logic [2:0] credits;
  wire launch = o_sq_mem_write_en && !wbuf_drain_write;
  wire reply = i_sq_mem_write_done && !plain && !zero;
  always @(posedge i_clk) begin
    a_reset : assume (i_rst_n == started);
    started <= 1;
    a_first : assume (legal_class(i_alloc_req));
    a_second : assume (legal_class(i_alloc_req_2));
    if (!i_rst_n) begin
      recovery <= 0;
      plain <= 0;
      zero <= 0;
      credits <= 0;
    end else begin
      recovery <= !i_flush_all && o_commit_misprediction_raw;
      if (i_flush_after_head_commit) a_after : assume (recovery && (i_flush_en || i_flush_all));
      if (i_flush_en && !i_flush_all && !i_flush_after_head_commit)
        a_live : assume ({1'b0, i_flush_tag - head_tag} < o_rob_count);
      if (plain) a_ack : assume (i_sq_mem_write_done);
      if (reply) a_credit : assume (credits != 0);
      if (i_sq_mem_write_error) a_error : assume (reply);
      credits <= credits + 3'(launch) - 3'(reply);
      plain   <= wbuf_drain_write && !o_coherent_write_zero;
      if (wbuf_drain_write && o_coherent_write_zero) zero <= 1;
      else if (i_sq_mem_write_done) zero <= 0;
    end
  end

  // Pick a fixed tag, never a fixed cycle or a preferred allocation port.
  // Flush keeps the cut itself. Compare modular distances in the ROB ring.
  localparam int TagWidth = riscv_pkg::ReorderBufferTagWidth;
  // Sample the free choice explicitly. The Slang frontend passes through
  // attributes on undriven wires, which setundef then makes time-varying.
  (* anyseq *)logic [TagWidth-1:0] choice;
  logic [TagWidth-1:0] watch;
  always @(posedge i_clk) begin
    if (!i_rst_n) watch <= choice;
    if (started && $past(i_rst_n)) p_fixed : assert (watch == $past(watch));
  end
  wire first = i_alloc_req.alloc_valid && o_alloc_resp.alloc_ready &&
               o_alloc_resp.alloc_tag == watch;
  wire second = i_alloc_req.alloc_valid && i_alloc_req_2.alloc_valid &&
                o_alloc_resp_2.alloc_ready && o_alloc_resp_2.alloc_tag == watch;
  wire capture = wbuf_count != 0 && ((first && i_alloc_req.is_fence) ||
                 (second && i_alloc_req_2.is_fence));
  wire [TagWidth-1:0] age = watch - head_tag;
  wire [TagWidth-1:0] cut = i_flush_tag - head_tag;
  wire drop = i_flush_all || (i_flush_en && (i_flush_after_head_commit || age > cut));
  wire retire = o_commit_comb.valid && o_commit_comb.tag == watch;
  wire retire2 = o_commit_comb_2.valid && o_commit_comb_2.tag == watch;
  logic watching, survived, from_second;
  always @(posedge i_clk) begin
    if (!i_rst_n || drop) begin
      watching <= 0;
      survived <= 0;
      from_second <= 0;
    end else if (first || second) begin
      watching <= capture;
      survived <= 0;
      from_second <= second;
    end else if (retire || retire2) begin
      watching <= 0;
      survived <= 0;
    end else if (watching && i_flush_en && age < cut) begin
      survived <= 1;
    end

    if (i_rst_n) begin
      if (wbuf_count != 0) p_wbuf_pending : assert (sq_store_pending && !lq_sq_empty);
      if (watching && retire) begin
        p_watch_identity : assert (o_commit_comb.is_fence);
        p_wbuf_fence_empty : assert (wbuf_count == 0);
      end
      p_watch_lane : assert (!(watching && retire2));
      c_capture : cover (capture);
      c_pending : cover (wbuf_count != 0);
      c_fire : cover (watching && retire);
      c_first : cover (watching && retire && !from_second);
      c_second : cover (watching && retire && from_second);
      c_survivor : cover (watching && survived && retire);
      c_cut :
      cover (watching && i_flush_en && !i_flush_after_head_commit && !i_flush_all && age > cut);
      c_clear : cover (watching && i_flush_all);
      c_other_lane : cover (watching && o_commit_comb_2.valid && !retire2);
    end
  end
endmodule

bind tomasulo_wrapper w3_fence fence_observer (.*);
