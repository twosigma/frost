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

/*
  Vector memory unit using the hart coherence line client.

  Splits a translated contiguous vector (or single-row matrix) byte span into
  32-byte sector requests on the hart's coherence line client using six
  dedicated request identities (hart line-client IDs 2..7).

  Coordinates are Page-0-relative starting from i_page_offset (va_first[11:0])
  at element i_first_elem through element i_last_elem:
    - Sectors whose active byte mask is all-zero (all elements masked off) are
      skipped without issuing a line-client request.
    - Store sectors gather their active VRF bytes across 1..3 VRF read beats
      before issuing a masked 32-byte sector write. The shared read-port
      grant precedes each beat and is retained through synchronous capture;
      a denied grant leaves the read address and gather state unchanged.
    - Load sectors issue up to 6 concurrent 32-byte sector reads, buffer out-of-
      order responses per identity, and write active bytes into the VRF through
      registered write-port flops (preserving undisturbed prestart, masked-off,
      and tail bytes).
    - A response error on a retired command or Case-C partial Page-0 raises
      a sticky hart fatal error and suppresses further VRF writes. A
      head-executed run reports o_run_error with o_done after draining its
      requests. A split load waits for both responses before writing either part.

  i_run_sector identifies the sectors of one isolated run command: a load
  or store of one element or segment field (at most two sectors), or a load
  group within one sector. i_stride2 selects the stride-8 layout: four word muxes
  compact the response before ordinary contiguous writeback. The descriptor
  still names architectural element indices and their active mask. With
  STRIDE_SPAN = 1 a retired span may use this layout as well: each of its
  sectors then supplies 16 consecutive bytes of the register group. A cancelled
  run drops an unissued sector, drains an issued response, and inhibits further
  VRF writes; retired commands continue through i_cancel_run. The head owns
  run-sector VMT release, including faults and cancellation.

  Each accepted command starts in one of two instruction contexts. A retired
  store can free its context before completion by moving to the record below.
  One four-stage pipelined issue datapath (address A, mask M,
  allocation L and streaming store gather G) forms, gathers and queues the
  sectors of one command at a time, in instruction order, into a two-entry
  request queue. A retired 16- or 32-byte contiguous load at element zero
  can start in L if it is 16-byte aligned and fits a sector. This saves
  two cycles before allocation, including for a partly masked load.
  Loads allocate up to one sector per cycle, and stores stream
  VRF reads across beats of a sector and overlap the next sector's word-0 read
  with the previous sector's final capture once that sector has spent a cycle
  in stage L (back-to-back across multi-word sectors at VLEN 128; two cycles
  of three for one-word sectors at VLEN 256 and 512). A store sector's 32-byte
  payload is copied into its entry when its last VRF beat is captured, and the
  entry is free again once the line client takes the request. Every identity
  records its context with the request kind, physical sector, byte mask and
  VRF routing of its request, and a response is routed by that record alone.
  A context asks for completion once issue has stopped, every sector has
  returned and every register write has landed. With FAST_TURN = 1 a
  retired load may ask on its last registered write edge. Context 0 wins
  a tie and the posted-store record waits for both contexts. The winner
  reports o_done and any VMT release in the following cycle. It can take
  its next command in that cycle with FAST_TURN = 1 or one cycle later
  with FAST_TURN = 0.

  With no context live, any command is accepted. A retired span
  (i_free_vmt_on_done) may also start in the free context while the other
  command drains, once the issue datapath is idle and a registered check,
  made from the command a cycle after it was first presented, finds no
  conflict with the live command: its registers must not meet a live load's
  destination group (a later load would reorder their writes; a later store
  would read before the load's data arrives), and its VMT sectors, which
  cover every sector it may touch, must not meet those of a live store, or
  for a store those of a live load. A store is therefore posted: once its
  payload is captured the next span can start while the store waits for its
  acknowledgements, and its VMT entry stays live until the last of them.
  The coherence home keeps admitted requests to one sector in order, and
  this unit admits them in instruction order, but the check keeps the local
  rule independent of that. Element runs and partial launches start only
  when the unit is empty. A store's source registers are free for later
  writers once every byte is captured: the datapath starts a later command
  only after the store's last sector is queued. o_load_mask and
  o_store_mask name the registers of live loads until completion and of
  live stores until capture; o_store_busy covers a store until its last
  acknowledgement. With FAST_TURN = 1 a load gives up its registers on the edge
  its last VRF write lands on, even if another context wins completion. A
  reader in the next cycle sees the written data. CONCURRENT = 0 keeps one command in the
  unit at a time, for comparison.

  With FORWARD = 1, a retired store may also start while a retired load whose
  destination group meets its source group is live in the other context
  (load-to-store forwarding). Before each VRF beat the store waits until no
  load identity, writeback beat or registered write still has to write a byte
  that beat captures: a load identity counts when its registers include the
  one the beat reads and its 32-byte VRF window meets the store sector's
  window, so a store sector need not wait for a load sector that writes only
  other bytes of the register. The read request rises on the cycle the
  verdict, computed from next-state values, says the last such write lands,
  and the read itself is also gated by the registered verdict, so any grant
  sequence is safe. A load or serial load still conflicts as before, and a store never
  forwards from a serial load. A captured retired store that still owns an
  identity moves into a one-entry posted-store record, which frees its context
  at once (no completion) and completes the store, with its VMT release, once
  its last acknowledgement has arrived. The record counts as a live store for
  the sector check, o_store_busy and the idle outputs. Serial stores never
  move. FORWARD = 0 keeps the unit without forwarding or the record.

  With EARLY_LOAD = 1 and FORWARD = 1, a retired load may also start while an
  older retired load into some of the same registers is live in the other
  context. The younger load's data then stay in the sector buffers until the
  older load has given up its registers, so the two write in instruction
  order. The caller can hold a context's writes in the same way with
  i_wb_hold, for instance while older arithmetic still uses the registers.
*/
module vec_vmu #(
    parameter int unsigned VLEN = 256,
    parameter bit CONCURRENT = 1'b1,
    parameter bit FORWARD = 1'b1,
    parameter bit PREDECODED_MASK = 1'b0,
    // Prefer consecutive IDs, skipping occupied slots. Zero waits in ring order.
    parameter bit ANY_FREE = 1'b1,
    // Start a retired load beside an older one into the same registers
    parameter bit EARLY_LOAD = 1'b0,
    // 1 accepts a stride-8 command that covers several sectors
    parameter bit STRIDE_SPAN = 1'b0,
    // Take the next command in the done cycle. Release a load's registers
    // with the last write and let a retired load request completion then.
    parameter bit FAST_TURN = 1'b0,
    localparam int unsigned NumSlots = 6,
    localparam int unsigned SlotBits = 3,
    localparam int unsigned NumCtx = 2,
    localparam int unsigned LineIdBase = 2,
    localparam int unsigned LineIdBits = 4,
    localparam int unsigned SectorBytes = 32,
    localparam int unsigned SectorBits = 256,
    localparam int unsigned VlenBytes = VLEN / 8,
    localparam int unsigned Log2VlenBytes = $clog2(VlenBytes),
    localparam int unsigned PhysAddrBits = riscv_pkg::PhysAddrBits,
    localparam int unsigned VmtPpnBits = riscv_pkg::VmtPpnBits,
    localparam int unsigned VmtIdxW = $clog2(riscv_pkg::VmtDepth),
    localparam int unsigned SegW = 1 + VmtPpnBits + 14
) (
`ifdef VEC_SECTOR_PROOF
    input wire f_mem_environment_pending,
    input wire [riscv_pkg::PhysAddrBits-1:0] f_flow_response_addr,
`endif
    input logic i_clk,
    input logic i_rst,
    input logic i_fatal_stop,

    // Command launch, accepted on an edge where o_ready is 1
    input logic                  i_cmd_valid,
    input logic [VmtPpnBits-1:0] i_ppn0,
    input logic [VmtPpnBits-1:0] i_ppn1,
    input logic [          11:0] i_page_offset,
    input logic [          15:0] i_first_elem,
    input logic [          15:0] i_last_elem,
    input logic [           1:0] i_eew_log2,
    input logic                  i_run_sector = 1'b0,
    input logic                  i_stride2 = 1'b0,
    input logic                  i_cancel_run = 1'b0,
    input logic [          63:0] i_row_stride,
    input logic [          15:0] i_row_count,
    input logic [      VLEN-1:0] i_active_mask,
    input logic                  i_is_store,
    input logic [           4:0] i_vd_vs3,
    // The descriptor's registered group mask when PREDECODED_MASK is set.
    input logic [          31:0] i_reg_mask = 32'd0,
    input logic [   VmtIdxW-1:0] i_vmt_idx,
    input logic                  i_free_vmt_on_done,
    // Contexts whose load data must stay in the sector buffers for now. A
    // hold starts on the edge that accepts the load and ends once.
    input logic [    NumCtx-1:0] i_wb_hold = '0,
    // The command's VMT segments: every sector it may touch
    input logic [      SegW-1:0] i_seg0,
    input logic [      SegW-1:0] i_seg1,

    // Status & VMT completion
    output logic                 o_ready,
    // The context an accepted command takes
    output logic                 o_accept_ctx,
    output logic                 o_pmu_wait,
    output logic                 o_idle,
    // Idle after this edge unless a command is accepted on it
    output logic                 o_idle_next,
    output logic                 o_done,
    output logic                 o_run_error,
    // Valid only with o_run_error. Only the upper sector failed.
    output logic                 o_run_error_upper,
    output logic                 o_vmt_done_valid,
    output logic [  VmtIdxW-1:0] o_vmt_done_idx,
    // Register ownership of live commands
    output logic [         31:0] o_load_mask,
    output logic [         31:0] o_store_mask,
    output logic                 o_store_busy,
    // The same masks after this edge for the commands already live; an
    // accepted command adds its register group from that edge.
    output logic [         31:0] o_load_mask_kept,
    output logic [         31:0] o_store_mask_kept,
    // Context groups and their ownership after this edge, kept separate so
    // the consumer can sample overlap and retirement independently.
    output logic [32*NumCtx-1:0] o_ctx_mask,
    output logic [   NumCtx-1:0] o_ctx_load_kept,
    output logic [   NumCtx-1:0] o_ctx_store_kept,

    // VRF read port (1-cycle registered read), granted through capture.
    output logic            o_xr_req,
    input  logic            i_xr_grant,
    output logic            o_xr_en,
    output logic [     4:0] o_xr_addr,
    input  logic [VLEN-1:0] i_xr_data,

    // VRF write port
    output logic                 o_xw_en,
    output logic [          4:0] o_xw_addr,
    output logic [     VLEN-1:0] o_xw_data,
    output logic [VlenBytes-1:0] o_xw_be,

    // Line-client port (identities 2..7)
    output logic                    o_lc_req_valid,
    input  logic                    i_lc_req_ready,
    output logic                    o_lc_req_write,
    output logic [PhysAddrBits-1:0] o_lc_req_addr,
    output logic [  SectorBits-1:0] o_lc_req_data,
    output logic [ SectorBytes-1:0] o_lc_req_mask,
    output logic [  LineIdBits-1:0] o_lc_req_id,
    input  logic                    i_lc_resp_valid,
    input  logic [  LineIdBits-1:0] i_lc_resp_id,
    input  logic [  SectorBits-1:0] i_lc_resp_data,
    input  logic                    i_lc_resp_error,

    // Sticky post-retirement / Case-C bus error
    output logic                    o_fatal,
    output logic [PhysAddrBits-1:0] o_fatal_addr
);

  initial begin
    if (VLEN != 128 && VLEN != 256 && VLEN != 512)
      $fatal(1, "vec_vmu: VLEN must be 128, 256 or 512");
  end

  typedef enum logic [1:0] {
    VMU_IDLE   = 2'd0,
    VMU_ACTIVE = 2'd1,
    VMU_FATAL  = 2'd2
  } issue_state_e;

  typedef enum logic [0:0] {
    WB_IDLE,
    WB_BEAT
  } wb_state_e;

  issue_state_e issue_state_q;
  wb_state_e wb_state_q;

  // Latched parameters of the command being issued
  logic [VmtPpnBits-1:0] ppn0_q, ppn1_q;
  logic [11:0] page_offset_q;
  logic [12:0] first_vrf_byte_q, last_vrf_byte_q;
  logic [1:0] eew_log2_q;
  (* max_fanout = 64 *) logic [VLEN-1:0] active_mask_q;
  logic is_store_q;
  logic stride2_q, odd_word_q;
  logic [4:0] vd_vs3_q;
  logic iss_ctx_q;

  // Instruction contexts: live from acceptance until completion, then one
  // cycle in the done state. Free contexts are neither; with FAST_TURN a
  // context in the done state is free as well.
  logic [NumCtx-1:0] ctx_live_q, ctx_done_q, ctx_issuing_q;
  logic [NumCtx-1:0] ctx_store_q, ctx_captured_q, ctx_free_vmt_q;
  logic [NumCtx-1:0] ctx_sector_q, ctx_error_q, ctx_cancel_q, ctx_cancel_now;
  logic [NumCtx-1:0][VmtIdxW-1:0] ctx_vmt_idx_q;
  logic [NumCtx-1:0][4:0] ctx_vd_q;
  logic [NumCtx-1:0][31:0] ctx_mask_q;
  // The group payload is stable while its context is occupied. Separate
  // report flags expose a load's group until completion, or with FAST_TURN
  // until its last VRF write, and a store's until every byte is captured;
  // free contexts may sample a new payload.
  logic [NumCtx-1:0] ctx_load_report_q, ctx_store_report_q;
  logic [NumCtx-1:0][31:0] ctx_load_mask_q, ctx_store_mask_q;
  logic [NumCtx-1:0][SegW-1:0] ctx_seg0_q, ctx_seg1_q;

  // Forwarding needs the second context.
  localparam bit Fwd = FORWARD && CONCURRENT;

  // Posted-store record: one captured retired store waiting for its
  // acknowledgements. Identities and queued requests it owns carry buf_rec_q
  // and pay_rec_q instead of their former context.
  logic rec_valid_q, rec_done_q, rec_busy_q;
  logic [SegW-1:0] rec_seg0_q, rec_seg1_q;
  logic [VmtIdxW-1:0] rec_vmt_idx_q;

  // Forwarding wait: each load identity's absolute register range and the
  // absolute VRF byte of its 32-byte sector window, the writeback beat's
  // register, per-sector precomputed cover/window bits carried from stage M
  // through stage L into stage G, and registered verdicts for stage L's
  // first word (streaming hand-off) and stage G's current read.
  logic [4:0] buf_abs_lo_q[NumSlots], buf_abs_hi_q[NumSlots];
  logic [4:0] wb_abs_reg_q;
  logic signed [15:0] buf_abs_base_q[NumSlots];
  logic g_fwd_ready_q, l_fwd_ready_q;

  // Sector stepping & slot allocation
  logic [8:0] cur_sec_q, end_sec_q;
  logic [SlotBits-1:0] alloc_ptr_q, alloc_ptr_next_q;

  // Issue pipeline stages:
  //   A (cur_sec_q, a_valid_q): coordinates, PA and adjacent mask blocks
  //   M (m_*_q): byte alignment, bounds and forwarding windows
  //   L (l_*_q): empty skip, load allocation, or store hand-off to G
  //   G (g_*_q, st_*_q): streaming store gather (up to 1 VRF read/cycle)
  logic a_valid_q, m_valid_q, l_valid_q, g_valid_q;
  logic m_last_q, l_last_q, g_last_q;

  // Stage M registers (A -> M)
  logic signed [14:0] m_vrf_base_q;
  logic [2*SectorBytes-1:0] m_mask_pair_q;
  (* dont_touch = "true" *) logic [3:0][14:0] m_vrf_base_rep_q;
  logic signed [15:0] m_abs_base_q;
  logic [2:0] m_reg_lo_q, m_reg_hi_q;
  logic [PhysAddrBits-1:0] m_pa_q;

  // Stage L registers (M -> L)
  logic signed [14:0] l_vrf_base_q;
  logic signed [15:0] l_abs_base_q;
  logic [2:0] l_reg_lo_q, l_reg_hi_q;
  logic [4:0] l_abs_lo_q, l_abs_hi_q, l_abs_lo_p1_q, l_abs_lo_p2_q;
  logic [PhysAddrBits-1:0] l_pa_q;
  logic [SectorBytes-1:0] l_byte_mask_q;
  logic l_empty_q;
  logic [NumSlots-1:0] l_meet_q, l_cover0_q, l_cover1_q, l_cover2_q;

  // Per-identity sector buffers (slots 0..5 -> hart IDs 2..7), each with the
  // context that owns its request
  logic [NumSlots-1:0] buf_valid_q, buf_ready_q, buf_ctx_q, buf_store_q, buf_rec_q;
  logic [NumSlots-1:0] buf_sector_q, buf_stride2_q, buf_odd_word_q;
  logic [4:0] buf_vd_q[NumSlots];
  logic [SectorBits-1:0] saved_data_q[NumSlots];
  logic [SectorBytes-1:0] buf_mask_q[NumSlots];
  logic signed [14:0] buf_vrf_base_q[NumSlots];
  logic [2:0] buf_reg_lo_q[NumSlots], buf_reg_hi_q[NumSlots];
  logic [PhysAddrBits-1:0] buf_pa_q[NumSlots];
  // The slot flags at every index value. An index from NumSlots up, which no
  // slot or response uses, reads as occupied with all other flags cleared.
  // Read from the flags themselves it is x, and native Yosys and slang
  // resolve the branches that test it differently.
  logic [2**SlotBits-1:0] buf_valid_any, buf_store_any;
  logic [2**SlotBits-1:0] buf_sector_any, buf_ctx_any, buf_stride2_any, buf_odd_word_any;
  always_comb begin
    buf_valid_any = '1;
    buf_store_any = '0;
    buf_sector_any = '0;
    buf_ctx_any = '0;
    buf_stride2_any = '0;
    buf_odd_word_any = '0;
    buf_valid_any[NumSlots-1:0] = buf_valid_q;
    buf_store_any[NumSlots-1:0] = buf_store_q;
    buf_sector_any[NumSlots-1:0] = buf_sector_q;
    buf_ctx_any[NumSlots-1:0] = buf_ctx_q;
    buf_stride2_any[NumSlots-1:0] = buf_stride2_q;
    buf_odd_word_any[NumSlots-1:0] = buf_odd_word_q;
  end

  // Stage G: streaming store-gather & request staging registers
  logic g_rd_valid_q, g_cap_valid_q, g_last_cap_q;
  logic [2:0] g_rd_reg_q, g_cap_reg_q, g_reg_hi_q;
  logic [4:0] g_rd_abs_q, g_rd_abs_p1_q;
  logic [NumSlots-1:0] g_meet_q, g_cover_cur_q, g_cover_next_q, g_cover_next2_q;
  (* max_fanout = 32 *) logic signed [14:0] st_vrf_base_q;
  logic [SectorBytes-1:0] st_sec_mask_q;
  logic [PhysAddrBits-1:0] st_sec_pa_q;
  logic [SectorBits-1:0] st_sec_data_q;

  // Two-entry request queue, drained in fill order
  logic [1:0] pay_valid_q, pay_write_q, pay_ctx_q, pay_rec_q;
  logic pay_wr_q, pay_rd_q;
  logic [1:0][SlotBits-1:0] pay_slot_q;
  logic [1:0][PhysAddrBits-1:0] pay_addr_q;
  logic [1:0][SectorBytes-1:0] pay_mask_q;
  logic [SectorBits-1:0] pay_data_q[2];

  // Load VRF writeback staging & output registers
  logic [SlotBits-1:0] wb_slot_q;
  logic wb_ctx_q, xw_ctx_q;
  logic [4:0] wb_vd_q;
  logic [2:0] wb_reg_cur_q, wb_reg_hi_q;
  (* max_fanout = 32 *) logic signed [14:0] wb_vrf_base_q;
  logic [SectorBytes-1:0] wb_mask_q;
  logic [SectorBits-1:0] wb_data_q;

  logic xw_en_q;
  logic [4:0] xw_addr_q;
  logic [VLEN-1:0] xw_data_q;
  logic [VlenBytes-1:0] xw_be_q;

  logic fatal_q;
  logic [PhysAddrBits-1:0] fatal_addr_q;

  // --------------------------------------------------------------------------
  // Command start & current sector coordinate computation
  // --------------------------------------------------------------------------
  logic [12:0] cmd_first_vrf_byte, cmd_last_vrf_byte;
  logic [13:0] cmd_p0_start, cmd_p0_end;
  logic [4:0] cmd_first_reg, cmd_last_reg;
  logic [31:0] cmd_reg_mask, cmd_decoded_mask;

  assign cmd_first_vrf_byte = {3'b000, i_first_elem[9:0]} << i_eew_log2;
  assign cmd_last_vrf_byte  = ({3'b000, i_last_elem[9:0]} << i_eew_log2) +
                              (13'd1 << i_eew_log2) - 13'd1;
  assign cmd_p0_start = {2'b00, i_page_offset};
  assign cmd_p0_end = cmd_p0_start + (i_stride2 ?
      ((14'(i_last_elem - i_first_elem) << 3) + 14'd3) :
      14'(cmd_last_vrf_byte - cmd_first_vrf_byte));
  // The registers between the command's first and last VRF bytes
  assign cmd_first_reg = i_vd_vs3 + 5'(cmd_first_vrf_byte >> Log2VlenBytes);
  assign cmd_last_reg = i_vd_vs3 + 5'(cmd_last_vrf_byte >> Log2VlenBytes);
  always_comb begin
    cmd_decoded_mask = 32'd0;
    for (int r = 0; r < 32; r++) begin
      cmd_decoded_mask[r] = (5'(r) - cmd_first_reg) <= {2'b00, 3'(cmd_last_reg - cmd_first_reg)};
    end
  end

  // The integrated unit captures this mask with the other descriptor fields.
  // Standalone users can retain the local byte-span decoder.
  assign cmd_reg_mask = PREDECODED_MASK ? i_reg_mask : cmd_decoded_mask;

  // Only a retired contiguous load of 16 or 32 bytes that fits one
  // sector can start in L. Its register window starts at byte zero.
  // The sector starts there too, or 16 bytes below for the upper half.
  // Decide from geometry alone. Even a fully masked sector reaches L.
  logic short_load, short_half, short_full, short_two_regs;
  logic [31:0] short_active, short_mask;
  logic short_empty;
  logic signed [14:0] short_base;
  logic signed [15:0] short_abs;
  assign short_half = i_last_elem == (16'd15 >> i_eew_log2);
  assign short_full = i_last_elem == (16'd31 >> i_eew_log2);
  assign short_load = !i_is_store && i_free_vmt_on_done && !i_run_sector && !i_stride2 &&
      i_first_elem == 0 && i_page_offset[3:0] == 0 &&
      (short_half || (short_full && !i_page_offset[4]));
  for (genvar b = 0; b < 32; b++) begin : gen_short_load
    always_comb begin
      unique case (i_eew_log2)
        2'd0: short_active[b] = i_active_mask[b];
        2'd1: short_active[b] = i_active_mask[b>>1];
        2'd2: short_active[b] = i_active_mask[b>>2];
        2'd3: short_active[b] = i_active_mask[b>>3];
      endcase
    end
  end
  assign short_mask = i_page_offset[4] ? {short_active[15:0], 16'b0} :
      short_half ? {16'b0, short_active[15:0]} : short_active;
  // The final element number is 1, 3, 7, 15 or 31. Reduce the
  // selected prefix directly, in parallel with byte replication.
  assign short_empty = !(|i_active_mask[1:0] ||
      (i_last_elem[1] && |i_active_mask[3:2]) ||
      (i_last_elem[2] && |i_active_mask[7:4]) ||
      (i_last_elem[3] && |i_active_mask[15:8]) ||
      (i_last_elem[4] && |i_active_mask[31:16]));
  assign short_two_regs = (VLEN == 128) && short_full;
  assign short_base = i_page_offset[4] ? -15'sd16 : 15'sd0;
  assign short_abs = $signed(
      {11'd0, i_vd_vs3} << Log2VlenBytes
  ) + $signed(
      {short_base[14], short_base}
  );

  logic signed [14:0] prep_vrf_base_d, prep_vrf_end_d;
  logic [12:0] prep_vrf_lo_d, prep_vrf_hi_d;
  logic [2:0] prep_reg_lo_d, prep_reg_hi_d;
  logic [PhysAddrBits-1:0] prep_pa_d;
  logic [SectorBytes-1:0] prep_byte_mask_d;

  // Register bytes follow the bytes the sectors supply: 32 each, or 16
  // compacted ones in the stride-8 layout. sector_pos and first_pos count
  // them from the start of page 0 to the current sector and to the command's
  // first byte. Without STRIDE_SPAN a stride-8 command has one sector, and
  // counting 32 for it gives the same register byte.
  logic cmd_sample;
  logic [14:0] sector_pos;
  logic [11:0] first_pos;
  if (STRIDE_SPAN) begin : gen_stride_span
    logic [11:0] first_pos_q;
    always_ff @(posedge i_clk) begin
      if (cmd_sample) begin
        first_pos_q <= i_stride2 ?
            {1'b0, i_page_offset[11:5], i_page_offset[4:3], i_page_offset[1:0]} : i_page_offset;
      end
    end
    assign first_pos  = first_pos_q;
    assign sector_pos = stride2_q ? {2'b00, cur_sec_q, 4'b0000} : {1'b0, cur_sec_q, 5'b00000};
  end else begin : gen_no_stride_span
    assign first_pos  = page_offset_q;
    assign sector_pos = {1'b0, cur_sec_q, 5'b00000};
  end

  assign prep_vrf_base_d = $signed(
      sector_pos
  ) - $signed(
      {3'b000, first_pos}
  ) + $signed(
      {2'b00, first_vrf_byte_q}
  );
  assign prep_vrf_end_d = prep_vrf_base_d + (stride2_q ? 15'sd15 : 15'sd31);
  // The window's first byte in the whole register file, for the forwarding
  // window test: the group's first register's byte plus the window's byte in
  // the group.
  logic signed [15:0] prep_abs_base_d;
  assign prep_abs_base_d = $signed(
      {prep_vrf_base_d[14], prep_vrf_base_d}
  ) + $signed(
      {11'd0, vd_vs3_q} << Log2VlenBytes
  );
  assign prep_vrf_lo_d = (prep_vrf_base_d < $signed(
      {2'b00, first_vrf_byte_q}
  )) ? first_vrf_byte_q : prep_vrf_base_d[12:0];
  assign prep_vrf_hi_d = (prep_vrf_end_d > $signed(
      {2'b00, last_vrf_byte_q}
  )) ? last_vrf_byte_q : prep_vrf_end_d[12:0];
  assign prep_reg_lo_d = prep_vrf_lo_d[Log2VlenBytes+:3];
  assign prep_reg_hi_d = prep_vrf_hi_d[Log2VlenBytes+:3];
  assign prep_pa_d = {(cur_sec_q[7] ? ppn1_q : ppn0_q), cur_sec_q[6:0], 5'b00000};

  // Each sector starts in one aligned block of 32 register bytes and
  // can extend into the next. Select both in A with the same block
  // decode. The byte address wraps at ten bits before division by EEW,
  // then the element index wraps at VLEN. Both limits are powers of two.
  logic [3:0][2*SectorBytes-1:0] prep_masks;
  for (genvar lg = 0; lg < 4; lg++) begin : gen_mask_size
    localparam int unsigned Elements = SectorBytes >> lg;
    localparam int unsigned Blocks = VLEN / Elements < 32 ? VLEN / Elements : 32;
    localparam int unsigned IndexBits = $clog2(Blocks);
    logic [2*Elements-1:0] pair;
    always_comb begin
      pair = '0;
      for (int h = 0; h < int'(Blocks); h++) begin
        logic select_block;
        select_block = (eew_log2_q == 2'(lg)) && (prep_vrf_base_d[5+:IndexBits] == IndexBits'(h));
        pair |= {2*Elements{select_block}} & {
          active_mask_q[((h+1)%int'(Blocks))*Elements+:Elements],
          active_mask_q[h*Elements+:Elements]
        };
      end
    end
    for (genvar b = 0; b < 2 * SectorBytes; b++) begin : gen_expand
      assign prep_masks[lg][b] = pair[b>>lg];
    end
  end
  logic [2*SectorBytes-1:0] prep_mask_pair_d;
  assign prep_mask_pair_d = prep_masks[0] | prep_masks[1] | prep_masks[2] | prep_masks[3];

  // M aligns the selected bytes before applying the span bounds.
  logic [SectorBytes-1:0] mask_bytes;
  assign mask_bytes = m_mask_pair_q[{1'b0, m_vrf_base_q[4:0]}+:SectorBytes];

  always_comb begin
    for (int j = 0; j < SectorBytes; j++) begin
      logic signed [14:0] b_vrf;
      logic [4:0] lo;
      logic signed [9:0] high;
      logic in_bounds;
      b_vrf = $signed(m_vrf_base_rep_q[j/8]) + $signed({10'd0, 5'(j)});
      // Keep the signed sector comparison parallel to the byte comparison.
      // Only bytes in the first or last sector depend on the low five bits.
      lo = b_vrf[4:0];
      high = b_vrf[14:5];
      in_bounds = (high > $signed({2'b00, first_vrf_byte_q[12:5]}) ||
                   (high == $signed({2'b00, first_vrf_byte_q[12:5]}) && lo >= first_vrf_byte_q[4:0])
          ) && (high < $signed({2'b00, last_vrf_byte_q[12:5]}) ||
                (high == $signed({2'b00, last_vrf_byte_q[12:5]}) && lo <= last_vrf_byte_q[4:0]));
      prep_byte_mask_d[j] = in_bounds && (!stride2_q || (j < 16)) && mask_bytes[j];
    end
  end

  // Store-beat byte accumulation from VRF read port (capturing g_cap_reg_q)
  logic [SectorBits-1:0] st_sec_data_next;
  always_comb begin
    st_sec_data_next = st_sec_data_q;
    for (int j = 0; j < SectorBytes; j++) begin
      logic signed [14:0] b_vrf;
      logic [2:0] b_reg;
      logic [Log2VlenBytes-1:0] b_off;
      b_vrf = st_vrf_base_q + $signed({10'd0, 5'(j)});
      b_reg = b_vrf[Log2VlenBytes+:3];
      b_off = b_vrf[Log2VlenBytes-1:0];
      if ((b_vrf >= 15'sd0) && (b_reg == g_cap_reg_q) && st_sec_mask_q[j]) begin
        st_sec_data_next[8*j+:8] = i_xr_data[8*b_off+:8];
      end
    end
  end

  // A checked command runs alone and fits in the existing slots. Keep
  // both halves of a split field there until all responses have arrived.
  // Spans can exceed the slot count and keep streaming writeback.
  logic response_sector_q, run_pending, run_error_upper_q;
  assign run_pending = response_sector_q && ((|ctx_issuing_q) || (|(buf_valid_q & ~buf_ready_q)));
  logic [NumCtx-1:0] discard_load;
  assign discard_load = ctx_cancel_now | ctx_error_q;

  // Load-writeback slot selection & beat alignment. A context's data wait
  // while the caller holds it or an older load may still write its registers.
  logic [NumCtx-1:0] wb_after_load, wb_block;
  assign wb_block = discard_load | i_wb_hold | wb_after_load;
  logic wb_pick_valid;
  logic [SlotBits-1:0] wb_pick_slot;
  always_comb begin
    wb_pick_valid = 1'b0;
    wb_pick_slot  = '0;
    for (int s = 0; s < NumSlots; s++) begin
      if (!wb_pick_valid && buf_valid_q[s] && buf_ready_q[s] &&
          !run_pending && !wb_block[buf_ctx_q[s]]) begin
        wb_pick_valid = 1'b1;
        wb_pick_slot  = SlotBits'(s);
      end
    end
  end

  // Rotate the returned sector once into register order. At VLEN 128
  // the register can start halfway through a sector. Wider registers
  // repeat the same rotation for each 32-byte block.
  localparam int unsigned WbCopies = 1 + (VlenBytes + SectorBytes - 1) / SectorBytes;
  logic [VLEN-1:0] wb_beat_data, wb_aligned_data;
  logic [VlenBytes-1:0] wb_beat_be, wb_aligned_be;
  logic [14:0] wb_reg_base;
  logic [ 4:0] wb_shift;
  assign wb_reg_base = 15'(wb_reg_cur_q) << Log2VlenBytes;
  assign wb_shift = wb_reg_base[4:0] - wb_vrf_base_q[4:0];
  assign wb_aligned_data = VLEN'({WbCopies{wb_data_q}} >> {wb_shift, 3'b000});
  assign wb_aligned_be = VlenBytes'({WbCopies{wb_mask_q}} >> wb_shift);

  always_comb begin
    for (int m = 0; m < VlenBytes; m++) begin
      logic [14:0] pos;
      logic hit;
      pos = wb_reg_base | 15'(m);
      // Bytes below the starting offset belong to the next block.
      // For one block share the increment on the incoming base. For
      // wider registers decode each block's predecessor in parallel.
      // The ten-bit comparison treats block -1 as the predecessor of zero.
      hit = (pos[4:0] < wb_vrf_base_q[4:0]) ?
          (VlenBytes > SectorBytes ?
              (pos[14:5] - 10'd1 == wb_vrf_base_q[14:5]) :
              (pos[14:5] == wb_vrf_base_q[14:5] + 10'd1)) :
          (pos[14:5] == wb_vrf_base_q[14:5]);
      wb_beat_be[m] = hit && wb_aligned_be[m];
      wb_beat_data[8*m+:8] = hit ? wb_aligned_data[8*m+:8] : 8'd0;
    end
  end

  // Response decoding
  logic [LineIdBits-1:0] resp_id_rel;
  logic [SlotBits-1:0] resp_slot;
  logic resp_error_now;
  // Checked sectors run alone. Every outstanding identity therefore has
  // the last accepted command's class, even while a different command waits.
  assign resp_id_rel    = i_lc_resp_id - LineIdBits'(LineIdBase);
  assign resp_slot      = resp_id_rel[SlotBits-1:0];
  assign resp_error_now = i_lc_resp_valid && i_lc_resp_error && !response_sector_q;

  // An ordinary load reply may enter an idle writeback stage on
  // arrival. First serve any previously buffered, unblocked load. A
  // checked sector must still wait for every reply, including errors.
  // The original slot retains the data and its forwarding obligation
  // through the final beat even when writeback starts immediately.
  logic wb_reply;
  logic [SlotBits-1:0] wb_start_slot;
  assign wb_reply = i_lc_resp_valid && !i_lc_resp_error && !response_sector_q &&
      !buf_store_any[resp_slot] && !wb_block[buf_ctx_any[resp_slot]];
  assign wb_start_slot = wb_pick_valid ? wb_pick_slot : resp_slot;

  // Consume every reply on arrival. Its slot already reserves storage.
  // Resolve cancellation, error, ownership and writeback priority now, but
  // cross into the slot RAM through a single registered sector. Record the
  // stride selection with the data, before that identity can be reused.
  logic return_store_q, return_stride_q, return_odd_q;
  logic [SlotBits-1:0] return_slot_q;
  logic [SectorBits-1:0] return_data_q, returned_data;
  always_ff @(posedge i_clk) begin
    return_slot_q   <= resp_slot;
    return_stride_q <= buf_stride2_any[resp_slot];
    return_odd_q    <= buf_odd_word_any[resp_slot];
    return_data_q   <= i_lc_resp_data;
    if (return_store_q) saved_data_q[return_slot_q] <= returned_data;
  end

  // Four fixed word selectors compact the response's stride-8 sector.
  always_comb begin
    returned_data = return_data_q;
    if (return_stride_q) begin
      returned_data = '0;
      for (int w = 0; w < 4; w++) begin
        returned_data[32*w+:32] = return_odd_q ?
            return_data_q[64*w+32+:32] : return_data_q[64*w+:32];
      end
    end
  end

  // The selected slot reads its new value even before the RAM write.
  // An idle writeback can also start directly from the arriving reply.
  logic [SectorBits-1:0] buffered_data, wb_saved_q;
  logic wb_return_q;
  assign buffered_data = return_store_q && return_slot_q == wb_pick_slot ?
      returned_data : saved_data_q[wb_pick_slot];
  assign wb_data_q = wb_return_q ? returned_data : wb_saved_q;

  // Keep a free selection through stalls and store gather. Pick its replacement
  // in parallel with allocation, excluding the slot consumed on this edge.
  // The preferred successor is registered too. When it is busy, a priority
  // pick supplies any other free ID without changing the queue's issue order.
  logic [NumSlots-1:0] other_free;
  logic [SlotBits-1:0] alloc_pick;
  logic next_available;
  always_comb begin
    other_free = ~buf_valid_q & ~(NumSlots'(1) << alloc_ptr_q);
    next_available = ANY_FREE ? (|other_free) : !buf_valid_any[alloc_ptr_next_q];
    alloc_pick = alloc_ptr_next_q;
    if (ANY_FREE && buf_valid_any[alloc_ptr_next_q]) begin
      for (int s = NumSlots - 1; s >= 0; s--) begin
        if (other_free[s]) alloc_pick = SlotBits'(s);
      end
    end
  end

  // --------------------------------------------------------------------------
  // Issue pipeline advance & hand-off control
  // --------------------------------------------------------------------------
  logic g_last_cap, l_empty, l_skip, l_load_alloc, l_handoff_slot_ok, l_handoff;
  logic l_adv, l_can_accept, m_adv, m_can_accept, a_adv;
  logic g_rd_fire, l_stream_rd_fire;

  assign g_last_cap = g_last_cap_q;
  assign l_empty = l_empty_q;
  // An empty last sector clears the command only once stage G has emptied.
  assign l_skip = l_valid_q && l_empty && (!l_last_q || !g_valid_q);
  assign l_load_alloc = l_valid_q && !is_store_q && !l_empty &&
      !buf_valid_any[alloc_ptr_q] && !pay_valid_q[pay_wr_q];
  assign l_handoff_slot_ok = g_valid_q
      ? (g_last_cap && next_available && !pay_valid_q[!pay_wr_q])
      : (!buf_valid_any[alloc_ptr_q] && !pay_valid_q[pay_wr_q]);
  assign l_handoff = l_valid_q && is_store_q && !l_empty && l_handoff_slot_ok;
  assign l_adv = l_skip || l_load_alloc || l_handoff;
  assign l_can_accept = !l_valid_q || l_adv;
  assign m_adv = m_valid_q && l_can_accept;
  assign m_can_accept = !m_valid_q || l_can_accept;
  assign a_adv = a_valid_q && m_can_accept;

  // VRF read fires: stage G reads its current register, or stage L streams
  // the next sector's word 0 on stage G's last-capture edge. The two are
  // mutually exclusive because g_last_cap implies !g_rd_valid_q.
  assign g_rd_fire = (issue_state_q == VMU_ACTIVE) && g_rd_valid_q && i_xr_grant && g_fwd_ready_q;
  assign l_stream_rd_fire = (issue_state_q == VMU_ACTIVE) && l_handoff && g_last_cap &&
      i_xr_grant && l_fwd_ready_q;

  // --------------------------------------------------------------------------
  // Context completion and acceptance
  // --------------------------------------------------------------------------
  // A context has drained once the issue datapath has left it and no
  // identity, writeback beat or registered VRF write belongs to it.
  logic [NumCtx-1:0] ctx_slot_busy, ctx_wb_busy, ctx_drained, ctx_enter_done, ctx_free;
  logic [NumCtx-1:0] ctx_last_write, ctx_can_retire;
  always_comb begin
    for (int c = 0; c < NumCtx; c++) begin
      ctx_cancel_now[c] = ctx_sector_q[c] && (ctx_cancel_q[c] || i_cancel_run);
      ctx_slot_busy[c]  = 1'b0;
      for (int s = 0; s < NumSlots; s++) begin
        if (buf_valid_q[s] && !buf_rec_q[s] && (buf_ctx_q[s] == 1'(c))) ctx_slot_busy[c] = 1'b1;
      end
      ctx_wb_busy[c] = ((wb_state_q == WB_BEAT) && (wb_ctx_q == 1'(c))) ||
                       (xw_en_q && (xw_ctx_q == 1'(c)));
      ctx_drained[c] = ctx_live_q[c] && !ctx_issuing_q[c] && !ctx_slot_busy[c] && !ctx_wb_busy[c];
      // The payload of a context in the done state is read in that cycle and
      // replaced only at its end.
      ctx_free[c] = !ctx_live_q[c] && (FAST_TURN || !ctx_done_q[c]);
      // A live load with no sector left has at most its last VRF write in the
      // write register, which lands on this edge. A sector keeps its identity
      // through its writeback beats, so the beat term is only a safeguard.
      ctx_last_write[c] = FAST_TURN && ctx_live_q[c] && !ctx_store_q[c] && !ctx_issuing_q[c] &&
          !ctx_slot_busy[c] && !((wb_state_q == WB_BEAT) && (wb_ctx_q == 1'(c)));
      // The last registered write lands on this edge. Retired loads
      // can report completion in the following cycle. Keep the VMT
      // index until the end of that cycle even if the slot is reused.
      ctx_can_retire[c] = ctx_live_q[c] && !ctx_issuing_q[c] && !ctx_slot_busy[c] &&
          !((wb_state_q == WB_BEAT) && (wb_ctx_q == 1'(c))) &&
          (!(xw_en_q && (xw_ctx_q == 1'(c))) ||
           (FAST_TURN && !ctx_store_q[c] && ctx_free_vmt_q[c] && !ctx_sector_q[c]));
    end
  end
  // One completion per cycle. Context 0 goes first.
  assign ctx_enter_done[0] = ctx_can_retire[0];
  assign ctx_enter_done[1] = ctx_can_retire[1] && !ctx_can_retire[0];

  // The edge on which a live load gives up its registers.
  logic [NumCtx-1:0] ctx_load_release;
  assign ctx_load_release = FAST_TURN ? ctx_last_write : ctx_enter_done;

  // The reported masks after this edge for the contexts already live: a
  // load that releases its registers drops its load mask, and a store that
  // completes or whose last sector is queued on this edge drops its store
  // mask. A fatal stop changes neither.
  logic fatal_now, capture_last;
  assign fatal_now = i_fatal_stop || resp_error_now || fatal_q;
  assign capture_last = !fatal_now && (issue_state_q == VMU_ACTIVE) &&
      (ctx_cancel_now[iss_ctx_q] || (l_skip && l_last_q) || (g_last_cap && g_last_q));

  // The record completes once it owns no identity, after any context that
  // completes on the same edge (one completion per cycle).
  logic rec_slot_busy, rec_enter_done, rec_free;
  assign rec_slot_busy = |(buf_valid_q & buf_rec_q);
  assign rec_enter_done = rec_valid_q && !rec_slot_busy && !(|ctx_can_retire);
  assign rec_free = Fwd && !rec_busy_q;

  // A captured retired store that still owns an identity moves into a free
  // record. On the capture edge that identity is the last sector's
  // (g_last_cap allocates it on this edge) or an earlier one (an all-inactive
  // last sector skipped in stage L). A deferred move uses registered state
  // and has priority over a fresh capture. If both contexts qualify for a
  // deferred move, context 0 has priority over context 1 regardless of age.
  logic move_cap, move_any;
  logic [NumCtx-1:0] move_def;
  logic move_ctx;
  assign move_cap = rec_free && capture_last && ctx_store_q[iss_ctx_q] &&
      ctx_free_vmt_q[iss_ctx_q] && (g_last_cap || ctx_slot_busy[iss_ctx_q]);
  for (genvar c = 0; c < NumCtx; c++) begin : gen_move_def
    assign move_def[c] = rec_free && !fatal_now && ctx_live_q[c] && ctx_store_q[c] &&
        ctx_free_vmt_q[c] && ctx_captured_q[c] && !ctx_issuing_q[c] && ctx_slot_busy[c];
  end
  assign move_any = move_cap || (|move_def);
  assign move_ctx = move_def[0] ? 1'b0 : move_def[1] ? 1'b1 : iss_ctx_q;

  // Forwarding verdicts for stage G (current and look-ahead register) and
  // stage L (word 0 and word 1, for hand-off and streaming): pending after
  // this edge while a load identity covering it stays valid (its last
  // writeback beat is not on this edge) or the writeback beat is on it. A
  // store identity's register fields are stale and never count.
  logic [NumSlots-1:0] slot_load_alive;
  logic wb_last_beat, g_wb_meet, l_wb_meet;
  logic g_pending_cur, g_pending_next, l_pending0, l_pending1;
  assign wb_last_beat = (wb_state_q == WB_BEAT) && (wb_reg_cur_q == wb_reg_hi_q);
  always_comb begin
    for (int s = 0; s < NumSlots; s++) begin
      slot_load_alive[s] = buf_valid_q[s] && !buf_store_q[s] &&
          !(wb_last_beat && (wb_slot_q == SlotBits'(s)));
    end
  end
  assign g_wb_meet = (wb_state_q == WB_BEAT) && g_meet_q[wb_slot_q];
  assign l_wb_meet = (wb_state_q == WB_BEAT) && l_meet_q[wb_slot_q];
  assign g_pending_cur = Fwd && ((|(slot_load_alive & g_cover_cur_q)) ||
      (g_wb_meet && (wb_abs_reg_q == g_rd_abs_q)));
  assign g_pending_next = Fwd && ((|(slot_load_alive & g_cover_next_q)) ||
      (g_wb_meet && (wb_abs_reg_q == g_rd_abs_p1_q)));
  assign l_pending0 = Fwd && ((|(slot_load_alive & l_cover0_q)) ||
      (l_wb_meet && (wb_abs_reg_q == l_abs_lo_q)));
  assign l_pending1 = Fwd && ((|(slot_load_alive & l_cover1_q)) ||
      (l_wb_meet && (wb_abs_reg_q == l_abs_lo_p1_q)));
  always_comb begin
    o_load_mask_kept  = 32'd0;
    o_store_mask_kept = 32'd0;
    for (int c = 0; c < NumCtx; c++) begin
      if (fatal_now || ctx_done_q[c] || !ctx_load_release[c])
        o_load_mask_kept = o_load_mask_kept | ctx_load_mask_q[c];
      if ((fatal_now || ctx_done_q[c] || !ctx_enter_done[c]) &&
          !(capture_last && (iss_ctx_q == 1'(c))))
        o_store_mask_kept = o_store_mask_kept | ctx_store_mask_q[c];
    end
  end

  for (genvar c = 0; c < NumCtx; c++) begin : gen_ctx_ownership
    assign o_ctx_mask[32*c+:32] = ctx_mask_q[c];
    assign o_ctx_load_kept[c] = ctx_load_report_q[c] &&
        (fatal_now || ctx_done_q[c] || !ctx_load_release[c]);
    assign o_ctx_store_kept[c] = ctx_store_report_q[c] &&
        (fatal_now || ctx_done_q[c] || !ctx_enter_done[c]) &&
        !(capture_last && (iss_ctx_q == 1'(c)));
  end

  // Segments as riscv_pkg::vmt_seg_t bits: {valid, ppn, s_lo, s_hi}
  function automatic logic seg_overlap(input logic [SegW-1:0] a, input logic [SegW-1:0] b);
    seg_overlap = a[SegW-1] && b[SegW-1] && (a[SegW-2:14] == b[SegW-2:14]) &&
                  (a[13:7] <= b[6:0]) && (b[13:7] <= a[6:0]);
  endfunction

  // Ordering check of the presented command against the live contexts,
  // registered and used a cycle after the command first appears: the
  // command changes only at an acceptance, and otherwise the live set only
  // shrinks, which cannot make a clear verdict wrong.
  // With forwarding, a retired store's registers may meet those of a live
  // retired load (the store waits per register before reading); they still
  // may not meet a live serial load's. The record is a live store. The
  // exemption reads a registered copy of the store's kind, taken while the
  // same command was presented the cycle before, so the descriptor's kind and
  // span bits gain no load; a new command is checked without it for a cycle.
  // With EARLY_LOAD a retired load has the same exemption.
  logic cmd_conflict, cmd_seen_q, cmd_clear_q, cmd_fwd_q;
  logic [31:0] serial_load_mask;
  always_comb begin
    serial_load_mask = 32'd0;
    for (int c = 0; c < NumCtx; c++) begin
      if (!ctx_free_vmt_q[c]) serial_load_mask = serial_load_mask | ctx_load_mask_q[c];
    end
    cmd_conflict = |(cmd_reg_mask & ((Fwd && cmd_fwd_q) ? serial_load_mask : o_load_mask));
    for (int c = 0; c < NumCtx; c++) begin
      logic meet0, meet1;
      meet0 = seg_overlap(i_seg0, ctx_seg0_q[c]) || seg_overlap(i_seg0, ctx_seg1_q[c]);
      meet1 = seg_overlap(i_seg1, ctx_seg0_q[c]) || seg_overlap(i_seg1, ctx_seg1_q[c]);
      if (ctx_live_q[c] && (ctx_store_q[c] || i_is_store) && (meet0 || meet1)) cmd_conflict = 1'b1;
    end
    if (Fwd && rec_valid_q && (seg_overlap(
            i_seg0, rec_seg0_q
        ) || seg_overlap(
            i_seg0, rec_seg1_q
        ) || seg_overlap(
            i_seg1, rec_seg0_q
        ) || seg_overlap(
            i_seg1, rec_seg1_q
        )))
      cmd_conflict = 1'b1;
  end

  logic alloc_ctx, cmd_accept, unit_empty, overlap_ok;
  assign alloc_ctx  = !ctx_free[0];
  assign unit_empty = !(|ctx_live_q) && !(|ctx_done_q) && !rec_busy_q;
  logic sector_busy;
  assign sector_busy = |(ctx_sector_q & ctx_live_q);
  assign overlap_ok = CONCURRENT && i_free_vmt_on_done && (|ctx_free) && cmd_seen_q &&
                      cmd_clear_q && !sector_busy;
  assign o_ready = (issue_state_q == VMU_IDLE) && (unit_empty || overlap_ok);
  assign cmd_accept = i_cmd_valid && o_ready && !(i_run_sector && i_cancel_run);
  assign o_accept_ctx = alloc_ctx;

  // A command accepted beside a load was already presented one cycle
  // earlier. Only the other context can still own a destination. With
  // FAST_TURN the context being replaced may have written that same
  // register on the previous edge. Its old mask must not make the new
  // load wait for a disjoint load in the other context.
  if (EARLY_LOAD) begin : gen_load_order
    logic [NumCtx-1:0] after_load_q;
    for (genvar c = 0; c < NumCtx; c++) begin : gen_after_load
      logic meets_peer_q;
      always_ff @(posedge i_clk) begin
        meets_peer_q <= |(cmd_reg_mask & ctx_load_mask_q[1-c]);
        if (i_rst) after_load_q[c] <= 1'b0;
        else
          after_load_q[c] <= o_ctx_load_kept[1-c] && ((cmd_accept && (alloc_ctx == 1'(c))) ?
                                                      meets_peer_q : after_load_q[c]);
      end
    end
    assign wb_after_load = after_load_q;
  end else begin : gen_no_load_order
    assign wb_after_load = '0;
  end

  // Payloads have no effect until the corresponding state becomes live.
  // Sample the command while idle and the context fields while free, so
  // acceptance controls only ownership. The accepting edge captures the
  // same descriptor as the ownership flags, including an immediate launch.
  // A checked run retains its coordinates until the next acceptance.
  assign cmd_sample = (issue_state_q == VMU_IDLE) && (!response_sector_q || cmd_accept);
  always_ff @(posedge i_clk) begin
    if (cmd_sample) begin
      ppn0_q <= i_ppn0;
      ppn1_q <= i_ppn1;
      page_offset_q    <= i_stride2 ?
          {i_page_offset[11:5], 1'b0, i_page_offset[4:3], i_page_offset[1:0]} : i_page_offset;
      stride2_q <= i_stride2;
      odd_word_q <= i_page_offset[2];
      first_vrf_byte_q <= cmd_first_vrf_byte;
      last_vrf_byte_q <= cmd_last_vrf_byte;
      eew_log2_q <= i_eew_log2;
      active_mask_q <= i_active_mask;
      is_store_q <= i_is_store;
      vd_vs3_q <= i_vd_vs3;
    end
    for (int c = 0; c < NumCtx; c++) begin
      if (ctx_free[c]) begin
        ctx_store_q[c]    <= i_is_store;
        ctx_free_vmt_q[c] <= i_free_vmt_on_done;
        ctx_vmt_idx_q[c]  <= i_vmt_idx;
        ctx_vd_q[c]       <= i_vd_vs3;
        ctx_mask_q[c]     <= cmd_reg_mask;
        ctx_seg0_q[c]     <= i_seg0;
        ctx_seg1_q[c]     <= i_seg1;
      end
    end
  end
  for (genvar c = 0; c < NumCtx; c++) begin : gen_context_report
    assign ctx_load_mask_q[c]  = ctx_mask_q[c] & {32{ctx_load_report_q[c]}};
    assign ctx_store_mask_q[c] = ctx_mask_q[c] & {32{ctx_store_report_q[c]}};
  end

  // Clear the gather payload at every hand-off so masked-off bytes carry no
  // stale data from an earlier sector. An empty queue entry samples its
  // payload before becoming valid; a valid entry stays untouched until the
  // line client takes the request.
  always_ff @(posedge i_clk) begin
    if (l_handoff) st_sec_data_q <= '0;
    else if (g_valid_q && g_cap_valid_q) st_sec_data_q <= st_sec_data_next;
    if (!pay_valid_q[pay_wr_q]) begin
      pay_addr_q[pay_wr_q] <= is_store_q ? st_sec_pa_q : l_pa_q;
      pay_mask_q[pay_wr_q] <= is_store_q ? st_sec_mask_q : '0;
      pay_data_q[pay_wr_q] <= is_store_q ? st_sec_data_next : '0;
    end
  end

  // Each identity's window test against the sector in stage M. Two 32-byte
  // windows share a byte when their first bytes are less than 32 apart; when
  // both also meet the register an identity's cover bit names, they share a
  // byte of that register.
  logic [NumSlots-1:0] slot_meet;
  logic [4:0] m_abs_lo, m_abs_hi, m_abs_r1, m_abs_r2;
  assign m_abs_lo = vd_vs3_q + 5'(m_reg_lo_q);
  assign m_abs_hi = vd_vs3_q + 5'(m_reg_hi_q);
  assign m_abs_r1 = m_abs_lo + 5'd1;
  assign m_abs_r2 = m_abs_lo + 5'd2;
  always_comb begin
    for (int s = 0; s < NumSlots; s++) begin
      logic signed [16:0] apart;
      apart = 17'(buf_abs_base_q[s]) - 17'(m_abs_base_q);
      slot_meet[s] = (apart > -17'sd32) && (apart < 17'sd32);
    end
  end

  // --------------------------------------------------------------------------
  // Unified sequential state machine
  // --------------------------------------------------------------------------
  always_ff @(posedge i_clk) begin
    if (i_rst) begin
      issue_state_q      <= VMU_IDLE;
      wb_state_q         <= WB_IDLE;
      alloc_ptr_q        <= '0;
      alloc_ptr_next_q   <= SlotBits'(1);
      a_valid_q          <= 1'b0;
      m_valid_q          <= 1'b0;
      l_valid_q          <= 1'b0;
      g_valid_q          <= 1'b0;
      g_rd_valid_q       <= 1'b0;
      g_cap_valid_q      <= 1'b0;
      g_last_cap_q       <= 1'b0;
      buf_valid_q        <= '0;
      buf_ready_q        <= '0;
      return_store_q     <= 1'b0;
      xw_en_q            <= 1'b0;
      fatal_q            <= 1'b0;
      fatal_addr_q       <= '0;
      ctx_live_q         <= '0;
      ctx_load_report_q  <= '0;
      ctx_store_report_q <= '0;
      ctx_done_q         <= '0;
      ctx_issuing_q      <= '0;
      pay_valid_q        <= '0;
      pay_wr_q           <= 1'b0;
      pay_rd_q           <= 1'b0;
      cmd_seen_q         <= 1'b0;
      cmd_clear_q        <= 1'b0;
      cmd_fwd_q          <= 1'b0;
      rec_valid_q        <= 1'b0;
      rec_done_q         <= 1'b0;
      rec_busy_q         <= 1'b0;
      buf_rec_q          <= '0;
      pay_rec_q          <= '0;
      ctx_sector_q       <= '0;
      ctx_error_q        <= '0;
      ctx_cancel_q       <= '0;
      response_sector_q  <= 1'b0;
    end else begin
      cmd_seen_q <= i_cmd_valid && !cmd_accept;
      cmd_clear_q <= !cmd_conflict;
      cmd_fwd_q <= i_cmd_valid && !cmd_accept && (EARLY_LOAD || i_is_store) && i_free_vmt_on_done;
      xw_en_q <= 1'b0;
      return_store_q <= 1'b0;

      if (i_fatal_stop || resp_error_now || fatal_q) begin
        issue_state_q <= VMU_FATAL;
        wb_state_q    <= WB_IDLE;
        a_valid_q     <= 1'b0;
        m_valid_q     <= 1'b0;
        l_valid_q     <= 1'b0;
        g_valid_q     <= 1'b0;
        g_rd_valid_q  <= 1'b0;
        g_cap_valid_q <= 1'b0;
        g_last_cap_q  <= 1'b0;
        if (resp_error_now && !fatal_q) begin
          fatal_q      <= 1'b1;
          fatal_addr_q <= buf_pa_q[resp_slot];
        end
        if (i_lc_resp_valid) begin
          buf_valid_q[resp_slot] <= 1'b0;
          buf_ready_q[resp_slot] <= 1'b0;
        end
      end else begin
        ctx_cancel_q <= ctx_cancel_now;
        // 1. Arm a slot write only for a load whose data must be retained.
        if (i_lc_resp_valid) begin
          if (buf_sector_any[resp_slot] && i_lc_resp_error) begin
            ctx_error_q[buf_ctx_any[resp_slot]] <= 1'b1;
            // A checked field spans at most two adjacent sectors. Bit 5
            // toggles even across pages. A second error always selects
            // the lower part, regardless of response order.
            run_error_upper_q <= !ctx_error_q[buf_ctx_any[resp_slot]] &&
                (buf_pa_q[resp_slot][5] != page_offset_q[5]);
          end
          if (buf_store_any[resp_slot] || discard_load[buf_ctx_any[resp_slot]] ||
              (buf_sector_any[resp_slot] && i_lc_resp_error)) begin
            buf_valid_q[resp_slot] <= 1'b0;
            buf_ready_q[resp_slot] <= 1'b0;
          end else begin
            return_store_q         <= 1'b1;
            buf_ready_q[resp_slot] <= 1'b1;
          end
        end
        for (int s = 0; s < NumSlots; s++) begin
          if (buf_valid_q[s] && buf_ready_q[s] && discard_load[buf_ctx_q[s]]) begin
            buf_valid_q[s] <= 1'b0;
            buf_ready_q[s] <= 1'b0;
          end
        end

        // 2. Load VRF writeback FSM, routed by the slot's context
        unique case (wb_state_q)
          WB_IDLE: begin
            wb_reg_cur_q <= buf_reg_lo_q[wb_start_slot];
            if (wb_pick_valid || wb_reply) wb_state_q <= WB_BEAT;
          end
          WB_BEAT: begin
            xw_en_q   <= (|wb_beat_be) && !ctx_cancel_now[wb_ctx_q];
            xw_ctx_q  <= wb_ctx_q;
            xw_addr_q <= wb_vd_q + {2'b00, wb_reg_cur_q};
            xw_data_q <= wb_beat_data;
            xw_be_q   <= wb_beat_be;
            if ((wb_reg_cur_q == wb_reg_hi_q) || ctx_cancel_now[wb_ctx_q]) begin
              buf_valid_q[wb_slot_q] <= 1'b0;
              buf_ready_q[wb_slot_q] <= 1'b0;
              wb_state_q             <= WB_IDLE;
            end else begin
              wb_reg_cur_q <= wb_reg_cur_q + 3'd1;
            end
          end
          default: wb_state_q <= WB_IDLE;
        endcase

        // 3. The line client takes the oldest queued request
        if (pay_valid_q[pay_rd_q] && (i_lc_req_ready || ctx_cancel_now[pay_ctx_q[pay_rd_q]])) begin
          pay_valid_q[pay_rd_q] <= 1'b0;
          pay_rd_q              <= !pay_rd_q;
          if (ctx_cancel_now[pay_ctx_q[pay_rd_q]]) begin
            buf_valid_q[pay_slot_q[pay_rd_q]] <= 1'b0;
            buf_ready_q[pay_slot_q[pay_rd_q]] <= 1'b0;
          end
        end

        // 4. Context completion: one cycle in the done state, then free.
        // With FAST_TURN the done cycle may take the next command. A
        // load releases its registers even when it loses arbitration.
        for (int c = 0; c < NumCtx; c++) begin
          if (ctx_done_q[c]) begin
            ctx_done_q[c] <= 1'b0;
          end else if (ctx_enter_done[c]) begin
            ctx_live_q[c] <= 1'b0;
            ctx_load_report_q[c] <= 1'b0;
            ctx_store_report_q[c] <= 1'b0;
            ctx_done_q[c] <= 1'b1;
          end
          if (ctx_last_write[c]) ctx_load_report_q[c] <= 1'b0;
        end
        // The record's completion, after the contexts'. rec_busy_q is
        // rec_valid_q || rec_done_q, kept as one flop for the idle tests.
        if (rec_done_q) begin
          rec_done_q <= 1'b0;
        end else if (rec_enter_done) begin
          rec_valid_q <= 1'b0;
          rec_done_q  <= 1'b1;
        end
        rec_busy_q <= move_any || (rec_busy_q && !rec_done_q);

        // 5. Pipelined sector issue (A -> M -> L -> G). A cancelled
        // run drops every unallocated stage. Accepted requests drain.
        if ((issue_state_q == VMU_ACTIVE) && ctx_cancel_now[iss_ctx_q]) begin
          ctx_issuing_q[iss_ctx_q] <= 1'b0;
          ctx_captured_q[iss_ctx_q] <= 1'b1;
          ctx_store_report_q[iss_ctx_q] <= 1'b0;
          g_valid_q <= 1'b0;
          g_rd_valid_q <= 1'b0;
          g_cap_valid_q <= 1'b0;
          g_last_cap_q <= 1'b0;
          issue_state_q <= VMU_IDLE;
          a_valid_q <= 1'b0;
          m_valid_q <= 1'b0;
          l_valid_q <= 1'b0;
        end else if (issue_state_q == VMU_IDLE) begin
          if (cmd_accept) begin
            response_sector_q             <= i_run_sector;
            ctx_sector_q[alloc_ctx]       <= i_run_sector;
            ctx_error_q[alloc_ctx]        <= 1'b0;
            ctx_cancel_q[alloc_ctx]       <= 1'b0;
            iss_ctx_q                     <= alloc_ctx;
            ctx_live_q[alloc_ctx]         <= 1'b1;
            ctx_issuing_q[alloc_ctx]      <= 1'b1;
            ctx_captured_q[alloc_ctx]     <= 1'b0;
            ctx_load_report_q[alloc_ctx]  <= !i_is_store;
            ctx_store_report_q[alloc_ctx] <= i_is_store;
            cur_sec_q                     <= cmd_p0_start[13:5];
            end_sec_q                     <= cmd_p0_end[13:5];
            a_valid_q                     <= !short_load;
            issue_state_q                 <= VMU_ACTIVE;
            if (short_load) begin
              l_valid_q <= 1'b1;
              l_last_q <= 1'b1;
              l_vrf_base_q <= short_base;
              l_abs_base_q <= short_abs;
              l_reg_lo_q <= '0;
              l_reg_hi_q <= 3'(short_two_regs);
              l_abs_lo_q <= i_vd_vs3;
              l_abs_hi_q <= i_vd_vs3 + 5'(short_two_regs);
              l_pa_q <= {i_ppn0, i_page_offset[11:5], 5'b00000};
              l_byte_mask_q <= short_mask;
              l_empty_q <= short_empty;
              // The remaining L fields feed only store gather.
            end
          end
        end else if (issue_state_q == VMU_ACTIVE) begin
          // A full pool can leave the pointer on an occupied ID. Retry the
          // pick as soon as another ID is free, even with stage L stalled.
          if (l_load_alloc || g_last_cap ||
              (ANY_FREE && buf_valid_any[alloc_ptr_q] && next_available)) begin
            alloc_ptr_q <= alloc_pick;
            alloc_ptr_next_q <= (alloc_pick == SlotBits'(NumSlots - 1)) ?
                '0 : alloc_pick + SlotBits'(1);
          end

          // Stage G: streaming store gather & final allocation
          if (g_last_cap) begin
            buf_valid_q[alloc_ptr_q]   <= 1'b1;
            buf_ready_q[alloc_ptr_q]   <= 1'b0;
            buf_ctx_q[alloc_ptr_q]     <= iss_ctx_q;
            buf_store_q[alloc_ptr_q]   <= 1'b1;
            buf_sector_q[alloc_ptr_q]  <= ctx_sector_q[iss_ctx_q];
            buf_stride2_q[alloc_ptr_q] <= 1'b0;
            buf_rec_q[alloc_ptr_q]     <= move_cap && !(|move_def);
            buf_pa_q[alloc_ptr_q]      <= st_sec_pa_q;
            pay_valid_q[pay_wr_q]      <= 1'b1;
            pay_write_q[pay_wr_q]      <= 1'b1;
            pay_ctx_q[pay_wr_q]        <= iss_ctx_q;
            pay_rec_q[pay_wr_q]        <= move_cap && !(|move_def);
            pay_slot_q[pay_wr_q]       <= alloc_ptr_q;
            pay_wr_q                   <= !pay_wr_q;
            if (g_last_q) begin
              ctx_issuing_q[iss_ctx_q]      <= 1'b0;
              ctx_captured_q[iss_ctx_q]     <= 1'b1;
              ctx_store_report_q[iss_ctx_q] <= 1'b0;
              issue_state_q                 <= VMU_IDLE;
            end
          end

          g_last_cap_q <= 1'b0;
          if (l_handoff) begin
            g_valid_q     <= 1'b1;
            g_last_q      <= l_last_q;
            g_reg_hi_q    <= l_reg_hi_q;
            st_vrf_base_q <= l_vrf_base_q;
            st_sec_mask_q <= l_byte_mask_q;
            st_sec_pa_q   <= l_pa_q;
            g_meet_q      <= l_meet_q;
            if (l_stream_rd_fire) begin
              g_cap_valid_q   <= 1'b1;
              g_last_cap_q    <= (l_reg_lo_q == l_reg_hi_q);
              g_cap_reg_q     <= l_reg_lo_q;
              g_rd_valid_q    <= (l_reg_lo_q != l_reg_hi_q);
              g_rd_reg_q      <= l_reg_lo_q + 3'd1;
              g_rd_abs_q      <= l_abs_lo_p1_q;
              g_rd_abs_p1_q   <= l_abs_lo_p2_q;
              g_cover_cur_q   <= l_cover1_q;
              g_cover_next_q  <= l_cover2_q;
              g_cover_next2_q <= '0;
            end else begin
              g_cap_valid_q   <= 1'b0;
              g_rd_valid_q    <= 1'b1;
              g_rd_reg_q      <= l_reg_lo_q;
              g_rd_abs_q      <= l_abs_lo_q;
              g_rd_abs_p1_q   <= l_abs_lo_p1_q;
              g_cover_cur_q   <= l_cover0_q;
              g_cover_next_q  <= l_cover1_q;
              g_cover_next2_q <= l_cover2_q;
            end
          end else if (g_last_cap) begin
            g_valid_q     <= 1'b0;
            g_rd_valid_q  <= 1'b0;
            g_cap_valid_q <= 1'b0;
          end else if (g_valid_q) begin
            if (g_rd_fire) begin
              g_cap_valid_q   <= 1'b1;
              g_last_cap_q    <= (g_rd_reg_q == g_reg_hi_q);
              g_cap_reg_q     <= g_rd_reg_q;
              g_rd_valid_q    <= (g_rd_reg_q != g_reg_hi_q);
              g_rd_reg_q      <= g_rd_reg_q + 3'd1;
              g_rd_abs_q      <= g_rd_abs_p1_q;
              g_rd_abs_p1_q   <= g_rd_abs_p1_q + 5'd1;
              g_cover_cur_q   <= g_cover_next_q;
              g_cover_next_q  <= g_cover_next2_q;
              g_cover_next2_q <= '0;
            end else begin
              g_cap_valid_q <= 1'b0;
            end
          end

          // Stage L: empty skip, load allocation, or hand-off (above)
          if (l_skip && l_last_q) begin
            ctx_issuing_q[iss_ctx_q]      <= 1'b0;
            ctx_captured_q[iss_ctx_q]     <= 1'b1;
            ctx_store_report_q[iss_ctx_q] <= 1'b0;
            issue_state_q                 <= VMU_IDLE;
          end else if (l_load_alloc) begin
            buf_valid_q[alloc_ptr_q]    <= 1'b1;
            buf_ready_q[alloc_ptr_q]    <= 1'b0;
            buf_ctx_q[alloc_ptr_q]      <= iss_ctx_q;
            buf_store_q[alloc_ptr_q]    <= 1'b0;
            buf_sector_q[alloc_ptr_q]   <= ctx_sector_q[iss_ctx_q];
            buf_stride2_q[alloc_ptr_q]  <= stride2_q;
            buf_odd_word_q[alloc_ptr_q] <= odd_word_q;
            buf_vd_q[alloc_ptr_q]       <= vd_vs3_q;
            buf_mask_q[alloc_ptr_q]     <= l_byte_mask_q;
            buf_vrf_base_q[alloc_ptr_q] <= l_vrf_base_q;
            buf_reg_lo_q[alloc_ptr_q]   <= l_reg_lo_q;
            buf_reg_hi_q[alloc_ptr_q]   <= l_reg_hi_q;
            buf_abs_lo_q[alloc_ptr_q]   <= l_abs_lo_q;
            buf_abs_hi_q[alloc_ptr_q]   <= l_abs_hi_q;
            buf_abs_base_q[alloc_ptr_q] <= l_abs_base_q;
            buf_rec_q[alloc_ptr_q]      <= 1'b0;
            buf_pa_q[alloc_ptr_q]       <= l_pa_q;
            pay_valid_q[pay_wr_q]       <= 1'b1;
            pay_write_q[pay_wr_q]       <= 1'b0;
            pay_ctx_q[pay_wr_q]         <= iss_ctx_q;
            pay_rec_q[pay_wr_q]         <= 1'b0;
            pay_slot_q[pay_wr_q]        <= alloc_ptr_q;
            pay_wr_q                    <= !pay_wr_q;
            if (l_last_q) begin
              ctx_issuing_q[iss_ctx_q] <= 1'b0;
              issue_state_q            <= VMU_IDLE;
            end
          end

          // Stage M -> Stage L
          if (m_adv) begin
            l_valid_q     <= 1'b1;
            l_last_q      <= m_last_q;
            l_vrf_base_q  <= m_vrf_base_q;
            l_abs_base_q  <= m_abs_base_q;
            l_reg_lo_q    <= m_reg_lo_q;
            l_reg_hi_q    <= m_reg_hi_q;
            l_abs_lo_q    <= m_abs_lo;
            l_abs_hi_q    <= m_abs_hi;
            l_abs_lo_p1_q <= m_abs_r1;
            l_abs_lo_p2_q <= m_abs_r2;
            l_pa_q        <= m_pa_q;
            l_byte_mask_q <= prep_byte_mask_d;
            l_empty_q     <= (prep_byte_mask_d == '0);
            l_meet_q      <= slot_meet;
            for (int s = 0; s < NumSlots; s++) begin
              l_cover0_q[s] <= (buf_abs_lo_q[s] <= m_abs_lo) && (m_abs_lo <= buf_abs_hi_q[s]) &&
                  slot_meet[s];
              l_cover1_q[s] <= (buf_abs_lo_q[s] <= m_abs_r1) && (m_abs_r1 <= buf_abs_hi_q[s]) &&
                  slot_meet[s];
              l_cover2_q[s] <= (buf_abs_lo_q[s] <= m_abs_r2) && (m_abs_r2 <= buf_abs_hi_q[s]) &&
                  slot_meet[s];
            end
          end else if (l_adv) begin
            l_valid_q <= 1'b0;
          end

          // Stage A -> Stage M
          if (a_adv) begin
            m_valid_q     <= 1'b1;
            m_last_q      <= (cur_sec_q == end_sec_q);
            m_vrf_base_q  <= prep_vrf_base_d;
            m_mask_pair_q <= prep_mask_pair_d;
            m_abs_base_q  <= prep_abs_base_d;
            for (int r = 0; r < 4; r++) begin
              m_vrf_base_rep_q[r] <= prep_vrf_base_d;
            end
            m_reg_lo_q <= prep_reg_lo_d;
            m_reg_hi_q <= prep_reg_hi_d;
            m_pa_q     <= prep_pa_d;
            if (cur_sec_q == end_sec_q) a_valid_q <= 1'b0;
            cur_sec_q <= cur_sec_q + 9'd1;
          end else if (m_adv) begin
            m_valid_q <= 1'b0;
          end
        end

        // 6. Move a captured retired store into the record: its context is
        // free from the next cycle without completing, and the identities and
        // queued requests it still owns now belong to the record.
        if (move_any) begin
          rec_valid_q          <= 1'b1;
          rec_seg0_q           <= ctx_seg0_q[move_ctx];
          rec_seg1_q           <= ctx_seg1_q[move_ctx];
          rec_vmt_idx_q        <= ctx_vmt_idx_q[move_ctx];
          ctx_live_q[move_ctx] <= 1'b0;
          for (int s = 0; s < NumSlots; s++) begin
            if (buf_valid_q[s] && buf_store_q[s] && !buf_rec_q[s] && (buf_ctx_q[s] == move_ctx))
              buf_rec_q[s] <= 1'b1;
          end
          for (int e = 0; e < 2; e++) begin
            if (pay_valid_q[e] && !pay_rec_q[e] && (pay_ctx_q[e] == move_ctx)) pay_rec_q[e] <= 1'b1;
          end
        end
      end
    end
  end

  // Registered forwarding verdicts and writeback beat register. A newly
  // loaded stage L store starts with l_fwd_ready_q clear (when Fwd is set)
  // and picks up its verdict on the following cycle, so a streaming hand-off
  // read never sees a prior sector's verdict.
  always_ff @(posedge i_clk) begin
    if (i_rst) begin
      g_fwd_ready_q <= !Fwd;
      l_fwd_ready_q <= !Fwd;
    end else begin
      if (l_handoff) g_fwd_ready_q <= l_stream_rd_fire ? !l_pending1 : !l_pending0;
      else if (g_rd_fire) g_fwd_ready_q <= !g_pending_next;
      else g_fwd_ready_q <= !g_pending_cur;

      if (m_adv) l_fwd_ready_q <= !Fwd;
      else l_fwd_ready_q <= !l_pending0;
    end
    // Only WB_BEAT consumes this payload. Sample it whenever idle so
    // only the state transition depends on reply and hold timing.
    wb_return_q <= wb_state_q == WB_IDLE && !wb_pick_valid;
    if (wb_state_q == WB_IDLE) wb_saved_q <= buffered_data;
    else if (wb_return_q) wb_saved_q <= returned_data;
    if (wb_state_q == WB_IDLE) begin
      wb_slot_q     <= wb_start_slot;
      wb_ctx_q      <= buf_ctx_q[wb_start_slot];
      wb_vd_q       <= buf_vd_q[wb_start_slot];
      wb_reg_hi_q   <= buf_reg_hi_q[wb_start_slot];
      wb_vrf_base_q <= buf_vrf_base_q[wb_start_slot];
      wb_mask_q     <= buf_mask_q[wb_start_slot];
      wb_abs_reg_q  <= buf_abs_lo_q[wb_start_slot];
    end else if ((wb_state_q == WB_BEAT) && !wb_last_beat) begin
      wb_abs_reg_q <= wb_abs_reg_q + 5'd1;
    end
  end

  // --------------------------------------------------------------------------
  // Outputs
  // --------------------------------------------------------------------------
  logic done_ctx;
  assign done_ctx = ctx_done_q[1];
  assign o_idle = (issue_state_q == VMU_IDLE) && !(|ctx_live_q) && !(|ctx_done_q) && !rec_busy_q;
  assign o_idle_next = (issue_state_q == VMU_IDLE) && !(|ctx_live_q) && !rec_valid_q &&
                       !i_fatal_stop && !resp_error_now;
  assign o_done = !i_fatal_stop && !resp_error_now && (issue_state_q != VMU_FATAL) &&
                  ((|ctx_done_q) || rec_done_q);
  assign o_vmt_done_valid = o_done && (rec_done_q || ctx_free_vmt_q[done_ctx]);
  assign o_vmt_done_idx = rec_done_q ? rec_vmt_idx_q : ctx_vmt_idx_q[done_ctx];
  assign o_run_error = o_done && !rec_done_q && ctx_error_q[done_ctx] && !ctx_cancel_now[done_ctx];
  assign o_run_error_upper = run_error_upper_q;

  always_comb begin
    o_load_mask  = 32'd0;
    o_store_mask = 32'd0;
    o_store_busy = 1'b0;
    for (int c = 0; c < NumCtx; c++) begin
      o_load_mask  = o_load_mask | ctx_load_mask_q[c];
      o_store_mask = o_store_mask | ctx_store_mask_q[c];
      if (ctx_live_q[c] && ctx_store_q[c]) o_store_busy = 1'b1;
    end
    if (rec_valid_q) o_store_busy = 1'b1;
  end

  // Stage G requests for its current register and stage L requests for word 0
  // of a sector handed off on this edge; with forwarding, stage G is gated by
  // !g_pending_cur and stage L by !l_pending0. An active read retains the port
  // grant for the next cycle, so streamed reads need no separate request.
  if (Fwd) begin : gen_fwd_req
    assign o_xr_req = (issue_state_q == VMU_ACTIVE) &&
        ((g_rd_valid_q && !g_pending_cur) || (l_handoff && !l_pending0));
  end else begin : gen_req
    assign o_xr_req = (issue_state_q == VMU_ACTIVE) && (g_rd_valid_q || l_handoff);
  end
  assign o_xr_en = g_rd_fire || l_stream_rd_fire;
  assign o_xr_addr = g_rd_valid_q ? g_rd_abs_q : l_abs_lo_q;

  // An arriving reply can supply a writeback candidate just like
  // a buffered result. Keep counting stalls on held loads, and
  // exclude store acknowledgements that share the slot array.
  assign o_pmu_wait = (|ctx_live_q) && !wb_pick_valid && !wb_reply &&
      (|(buf_valid_q & ~buf_ready_q & ~buf_store_q));
  assign o_xw_en = xw_en_q && !i_fatal_stop && !resp_error_now && !fatal_q &&
                   !ctx_cancel_now[xw_ctx_q];
  assign o_xw_addr = xw_addr_q;
  assign o_xw_data = xw_data_q;
  assign o_xw_be = xw_be_q;

  assign o_lc_req_valid = !i_fatal_stop && !resp_error_now && !fatal_q && pay_valid_q[pay_rd_q] &&
                          !ctx_cancel_now[pay_ctx_q[pay_rd_q]];
  assign o_lc_req_write = pay_write_q[pay_rd_q];
  assign o_lc_req_addr = pay_addr_q[pay_rd_q];
  assign o_lc_req_data = pay_data_q[pay_rd_q];
  assign o_lc_req_mask = pay_mask_q[pay_rd_q];
  assign o_lc_req_id = LineIdBits'(LineIdBase) + LineIdBits'(pay_slot_q[pay_rd_q]);

  assign o_fatal = fatal_q;
  assign o_fatal_addr = fatal_addr_q;

`ifndef SYNTHESIS
`ifndef FORMAL
  logic vmu_reset_seen_q = 1'b0;
  // The presented command's fields, compared with the cycle before.
  localparam int unsigned HoldW = 2 * SegW + 2 * VmtPpnBits + VmtIdxW + 87;
  logic [HoldW-1:0] cmd_hold, cmd_hold_q;
  assign cmd_hold = {
    (PREDECODED_MASK ? i_reg_mask : 32'd0),
    i_run_sector,
    i_stride2,
    i_is_store,
    i_vd_vs3,
    i_seg0,
    i_seg1,
    i_free_vmt_on_done,
    i_vmt_idx,
    i_ppn0,
    i_ppn1,
    i_page_offset,
    i_first_elem,
    i_last_elem,
    i_eew_log2
  };
  always @(posedge i_clk) cmd_hold_q <= cmd_hold;
  // The reported masks as the context flags define them, and as the kept
  // masks and the accepted command predicted them a cycle earlier. A command
  // accepted on the edge of a fatal response or external stop is dropped (the
  // unit enters VMU_FATAL), so it adds nothing to the prediction. With
  // FAST_TURN a drained load no longer has to report its registers.
  logic [31:0] ref_load_mask, ref_store_mask, next_load_mask_q, next_store_mask_q;
  logic [31:0] due_load_mask;
  always @(posedge i_clk) begin
    next_load_mask_q <= o_load_mask_kept |
        ((cmd_accept && !fatal_now && !i_is_store) ? cmd_reg_mask : 32'd0);
    next_store_mask_q <= o_store_mask_kept |
        ((cmd_accept && !fatal_now && i_is_store) ? cmd_reg_mask : 32'd0);
  end
  always_comb begin
    ref_load_mask  = 32'd0;
    due_load_mask  = 32'd0;
    ref_store_mask = 32'd0;
    for (int c = 0; c < NumCtx; c++) begin
      if (ctx_live_q[c] && !ctx_store_q[c]) begin
        ref_load_mask = ref_load_mask | ctx_mask_q[c];
        if (!FAST_TURN || !ctx_drained[c]) due_load_mask = due_load_mask | ctx_mask_q[c];
      end
      if (ctx_live_q[c] && ctx_store_q[c] && !ctx_captured_q[c])
        ref_store_mask = ref_store_mask | ctx_mask_q[c];
    end
  end
  riscv_pkg::vmt_seg_t req_seg0, req_seg1;
  logic pa_in_seg0, pa_in_seg1;
  // A request the record owns is checked against the record's segments:
  // its former context may already hold another command.
  assign req_seg0 = pay_rec_q[pay_rd_q] ? rec_seg0_q : ctx_seg0_q[pay_ctx_q[pay_rd_q]];
  assign req_seg1 = pay_rec_q[pay_rd_q] ? rec_seg1_q : ctx_seg1_q[pay_ctx_q[pay_rd_q]];
  assign pa_in_seg0 = req_seg0.valid &&
                      (o_lc_req_addr[12+:VmtPpnBits] == req_seg0.ppn) &&
                      (o_lc_req_addr[11:5] >= req_seg0.s_lo) &&
                      (o_lc_req_addr[11:5] <= req_seg0.s_hi);
  assign pa_in_seg1 = req_seg1.valid &&
                      (o_lc_req_addr[12+:VmtPpnBits] == req_seg1.ppn) &&
                      (o_lc_req_addr[11:5] >= req_seg1.s_lo) &&
                      (o_lc_req_addr[11:5] <= req_seg1.s_hi);

  always @(posedge i_clk) begin
    if (i_rst) vmu_reset_seen_q <= 1'b1;
    if (vmu_reset_seen_q && !i_rst) begin
      // The descriptor supports one contiguous row; its row stride is zero.
      assert (!i_cmd_valid || ((i_row_count == 16'd1) && (i_row_stride == 64'd0)));
      assert (!cmd_accept || !i_stride2 ||
              ((STRIDE_SPAN || i_run_sector) && !i_is_store && (i_eew_log2 == 2'd2)));
      assert (!cmd_accept || !i_run_sector ||
              (!i_free_vmt_on_done && unit_empty &&
               ((!i_stride2 && i_first_elem == i_last_elem) ||
                (!i_is_store && cmd_p0_start[13:5] == cmd_p0_end[13:5]))));
      // A presented command holds still until the unit takes it: the
      // registered ordering check is made from the command a cycle earlier.
      assert (!(cmd_seen_q && i_cmd_valid) || (cmd_hold == cmd_hold_q));
      assert (!PREDECODED_MASK || !i_cmd_valid || (i_reg_mask == cmd_decoded_mask));
      // The reported masks follow the context flags exactly, and
      // the kept masks predict them.
      assert (((o_load_mask & ~ref_load_mask) == 32'd0) &&
              ((due_load_mask & ~o_load_mask) == 32'd0) && (o_store_mask == ref_store_mask));
      if (!$past(i_rst)) begin
        assert ((o_load_mask == next_load_mask_q) && (o_store_mask == next_store_mask_q));
      end
      // Every response delivered to vec_vmu must target an outstanding slot in IDs 2..7.
      assert (!i_lc_resp_valid ||
              ((i_lc_resp_id >= LineIdBits'(LineIdBase)) &&
               (i_lc_resp_id < LineIdBits'(LineIdBase + NumSlots)) &&
               buf_valid_q[resp_slot] && !buf_ready_q[resp_slot]));
      // Store requests always have a non-zero byte mask; read requests have zero mask.
      assert (!o_lc_req_valid || (o_lc_req_write ? (o_lc_req_mask != '0) : (o_lc_req_mask == '0)));
      // Every sector request falls within the VMT range registered for its command.
      assert (!o_lc_req_valid || pa_in_seg0 || pa_in_seg1);
      // Identities belong to live contexts of their own request kind or, for
      // a moved store, to the record; completions are one at a time.
      for (int s = 0; s < NumSlots; s++) begin
        assert (!buf_valid_q[s] ||
                (buf_rec_q[s] ? (rec_valid_q && buf_store_q[s]) :
                 (ctx_live_q[buf_ctx_q[s]] && (buf_store_q[s] == ctx_store_q[buf_ctx_q[s]]))) &&
                (!buf_valid_q[s] || (buf_sector_q[s] == response_sector_q)));
      end
      // A held load writes nothing.
      assert (!xw_en_q || !(i_wb_hold[xw_ctx_q] || wb_after_load[xw_ctx_q]));
      // A different context can write while the winning command completes.
      assert (!(xw_en_q && ctx_done_q[xw_ctx_q]));
      assert ($onehot0({ctx_done_q, rec_done_q}));
      assert (!(rec_done_q && rec_valid_q));
      assert (rec_busy_q == (rec_valid_q || rec_done_q));
      assert (Fwd || (!rec_valid_q && !rec_done_q));
      assert ((ctx_live_q & ctx_done_q) == '0);
      assert ((issue_state_q == VMU_IDLE) || (issue_state_q == VMU_FATAL) ||
              (ctx_live_q[iss_ctx_q] && ctx_issuing_q[iss_ctx_q]));
      assert ((ctx_issuing_q & ~ctx_live_q) == '0);
      assert (!((issue_state_q == VMU_IDLE) || (issue_state_q == VMU_FATAL)) ||
              (!a_valid_q && !m_valid_q && !l_valid_q && !g_valid_q));
      assert (g_valid_q == (g_rd_valid_q || g_cap_valid_q));
      assert (!(g_last_cap && g_rd_valid_q));
      assert (g_last_cap_q == (g_valid_q && g_cap_valid_q && (g_cap_reg_q == g_reg_hi_q)));
      // Check each live mask against the element address, including
      // sectors held in M and those that start below register byte zero.
      if (m_valid_q) begin
        for (int b = 0; b < SectorBytes; b++) begin
          logic signed [14:0] pos;
          logic [9:0] elem;
          logic keep;
          pos = m_vrf_base_q + 15'(b);
          elem = pos[9:0] >> eew_log2_q;
          keep = pos >= $signed({2'b00, first_vrf_byte_q}) &&
              pos <= $signed({2'b00, last_vrf_byte_q}) && (!stride2_q || b < 16);
          assert (prep_byte_mask_d[b] === (keep && active_mask_q[elem[$clog2(VLEN)-1:0]]));
        end
      end
      // Compare the rotation with independent offsets into the sector.
      if (wb_state_q == WB_BEAT) begin
        for (int b = 0; b < VlenBytes; b++) begin
          logic signed [14:0] offset;
          offset = (15'(wb_reg_cur_q) << Log2VlenBytes) + 15'(b) - wb_vrf_base_q;
          if (offset >= 15'sd0 && offset < 15'sd32) begin
            assert (wb_beat_be[b] === wb_mask_q[offset[4:0]]);
            assert (wb_beat_data[8*b+:8] === wb_data_q[8*offset[4:0]+:8]);
          end else begin
            assert (!wb_beat_be[b] && wb_beat_data[8*b+:8] == 0);
          end
        end
      end
      assert (!l_valid_q || (l_empty_q == (l_byte_mask_q == '0)));
      assert (!(l_load_alloc || g_last_cap) || !buf_valid_any[alloc_ptr_q]);
      assert (!next_available || (alloc_pick != alloc_ptr_q && !buf_valid_any[alloc_pick]));
      assert (!g_valid_q || (!buf_valid_q[alloc_ptr_q] && !pay_valid_q[pay_wr_q]));
      assert (alloc_ptr_next_q ==
              ((alloc_ptr_q == SlotBits'(NumSlots - 1)) ? '0 : (alloc_ptr_q + 3'd1)));
    end
  end
`endif
`endif


`ifdef VEC_VMU_CTX_COMPLETION
  // The last write lands before its own context reports completion.
  always_ff @(posedge i_clk) begin
    if (!i_rst) begin
      p_write_before_done : assert (!(xw_en_q && ctx_done_q[xw_ctx_q]));
      p_one_completion : assert ($onehot0({ctx_done_q, rec_done_q}));
    end
  end
`endif

`ifdef VEC_VMU_CTX_COVER
  always_ff @(posedge i_clk) begin
    if (!i_rst) begin
      // A store in one context may finish alongside a load in the other.
      c_done_collision : cover (ctx_can_retire == 2'b11);
      c_queue_full : cover (pay_valid_q == 2'b11);
    end
  end
`endif

`ifdef VEC_VMU_PROOF
  logic f_past_valid = 1'b0;
  logic [5:0] f_pending = '0;
  logic [4:0] f_issued = '0;
  logic f_started = 1'b0;
  logic [3:0] f_since_accept = '0;
  logic [8:0] f_m_sec_q = '0, f_l_sec_q = '0;
  // Stage stalls when holding a valid sector that cannot advance.
  logic f_alloc_stall, f_m_stall, f_a_stall;
  assign f_alloc_stall = l_valid_q && !l_adv;
  assign f_m_stall = m_valid_q && !m_adv;
  assign f_a_stall = a_valid_q && !a_adv;
`ifdef VEC_VMU_COVER_PROOF
  // A concrete fair schedule makes the reachability checks inexpensive:
  // return responses promptly or after filling all six slots. Safety
  // checks do not use this schedule and allow arbitrary response order.
  // anyconst-free-input-ok: selects prompt vs delayed responses for cover reachability
  (* anyconst *) logic f_delay_responses;
  logic [6:0] f_cycle = '0;
  logic [2:0] f_reply_id = 3'd2;
  always_ff @(posedge i_clk) begin
    if (i_rst) begin
      f_cycle <= '0;
      f_reply_id <= 3'd2;
    end else begin
      if (f_cycle != 127) f_cycle <= f_cycle + 1'b1;
      if (i_lc_resp_valid) f_reply_id <= f_reply_id == 7 ? 3'd2 : f_reply_id + 1'b1;
    end
    assume (i_lc_req_ready);
    assume (i_lc_resp_id == f_reply_id);
    assume (i_lc_resp_valid == ((!f_delay_responses || f_cycle >= 32) && f_pending[f_reply_id-2]));
  end
`endif
  always_ff @(posedge i_clk) begin
    f_past_valid <= 1'b1;
    if (!f_past_valid)
      assume (i_rst);
      else assume (!i_rst);
    assume (!i_fatal_stop && !i_lc_resp_error);
    assume (i_cmd_valid == (f_past_valid && !f_started));
    assume (i_ppn0 == 20'h83000 && i_ppn1 == 20'h83100);
`ifdef VEC_VMU_MISALIGNED
    assume (i_page_offset == 12'd1 && i_first_elem == 0 && i_last_elem == 192);
`else
    assume (i_page_offset == 12'd0 && i_first_elem == 0 && i_last_elem == 192);
`endif
    assume (i_eew_log2 == 0 && i_active_mask == '1 && !i_is_store);
    assume (i_vd_vs3 == 8 && i_vmt_idx == 0 && i_free_vmt_on_done);
    assume (i_row_stride == 0 && i_row_count == 1);
    if (i_lc_resp_valid) begin
      assume (i_lc_resp_id >= 2 && i_lc_resp_id < 8);
      assume (f_pending[i_lc_resp_id-2]);
    end
    if (i_rst) begin
      f_pending <= '0;
      f_issued <= '0;
      f_started <= 1'b0;
      f_since_accept <= '0;
      f_m_sec_q <= '0;
      f_l_sec_q <= '0;
    end else begin
      if (i_cmd_valid) f_started <= 1'b1;
      if (f_started && (f_since_accept != 4'd15)) f_since_accept <= f_since_accept + 4'd1;
      if (a_adv) f_m_sec_q <= cur_sec_q;
      if (cmd_accept && short_load) f_l_sec_q <= cmd_p0_start[13:5];
      else if (m_adv) f_l_sec_q <= f_m_sec_q;
      if (i_lc_resp_valid) f_pending[i_lc_resp_id-2] <= 1'b0;
      if (o_lc_req_valid && i_lc_req_ready) begin
        p_identity_range : assert (o_lc_req_id >= 2 && o_lc_req_id < 8);
        p_identity : assert (!f_pending[o_lc_req_id-2]);
        p_sector_order :
        assert (o_lc_req_addr == PhysAddrBits'(32'h83000000) + (PhysAddrBits'(f_issued) << 5));
        p_sector_count : assert (f_issued < 7);
        f_pending[o_lc_req_id-2] <= 1'b1;
        f_issued <= f_issued + 1'b1;
      end
      p_alloc_free :
      assert (!l_load_alloc || (alloc_ptr_q < SlotBits'(NumSlots) &&
              !buf_valid_any[alloc_ptr_q] && !f_pending[alloc_ptr_q]));
      p_pick_free :
      assert (!next_available || (alloc_pick < SlotBits'(NumSlots) &&
              alloc_pick != alloc_ptr_q && !buf_valid_any[alloc_pick]));
      if (f_past_valid && !$past(
              i_rst
          ) && $past(
              l_valid_q && !l_empty && !(&buf_valid_q) && !l_load_alloc
          )) begin
        p_free_after_stall : assert (!buf_valid_any[alloc_ptr_q]);
      end
      // This 193-byte load starts in A. Its first request is visible
      // four cycles after the accepting edge.
      if (f_started && (f_since_accept == 4'd3)) begin
        p_first_req_latency : assert (o_lc_req_valid);
      end
      // Stage order and empty-when-ready invariants.
      p_stage_order :
      assert ((!a_valid_q || !m_valid_q || (cur_sec_q == f_m_sec_q + 9'd1)) &&
              (!m_valid_q || !l_valid_q || (f_m_sec_q == f_l_sec_q + 9'd1)) &&
              (!o_ready || (!a_valid_q && !m_valid_q && !l_valid_q && !g_valid_q)));
      if (o_done) begin
        p_all_sectors : assert (f_issued == 7 && f_pending == 0);
        p_done_not_idle : assert (!o_idle && !i_cmd_valid);
      end
      if (f_past_valid && !$past(i_rst)) begin
        if ($past(o_done)) begin
          p_done_enters_idle : assert (o_idle);
        end
        if ($past(f_alloc_stall)) begin
          p_prepare_stable :
          assert ($stable(
              {l_last_q, l_vrf_base_q, l_reg_lo_q, l_reg_hi_q, l_pa_q, l_byte_mask_q, l_empty_q}
          ));
        end
        if ($past(f_m_stall)) begin
          p_m_stable :
          assert ($stable(
              {
                m_last_q,
                m_vrf_base_q,
                m_vrf_base_rep_q,
                m_mask_pair_q,
                m_reg_lo_q,
                m_reg_hi_q,
                m_pa_q
              }
          ));
        end
        if ($past(f_a_stall)) begin
          p_a_stable : assert ($stable({cur_sec_q, end_sec_q}));
        end
        if ($past(o_lc_req_valid && !i_lc_req_ready)) begin
          p_request_stable :
          assert (o_lc_req_valid && $stable(
              {o_lc_req_addr, o_lc_req_id, o_lc_req_mask, o_lc_req_data}
          ));
        end
      end
      c_full_slot : cover (l_valid_q && !l_empty && buf_valid_q[alloc_ptr_q]);
      c_complete : cover (o_done);
      c_done_enters_idle : cover (f_past_valid && !$past(i_rst) && $past(o_done) && o_idle);
      c_req_stall_reached :
      cover (f_past_valid && !$past(i_rst) && $past(o_lc_req_valid && !i_lc_req_ready));
      c_consec_loads :
      cover (f_past_valid && !$past(
          i_rst
      ) && o_lc_req_valid && i_lc_req_ready && $past(
          o_lc_req_valid && i_lc_req_ready
      ));
      c_six_live : cover (f_pending == 6'b111111);
      c_skip_busy :
      cover (f_issued == 6 && f_pending[0] && o_lc_req_valid && i_lc_req_ready && o_lc_req_id != 2);
    end
  end
`endif

`ifdef VEC_SECTOR_PROOF
  // Prove the contents of every ready slot, including the pending write.
  logic [SectorBits-1:0] buf_data_q[NumSlots];
  for (genvar s = 0; s < NumSlots; s++) begin : gen_slot_view
    assign buf_data_q[s] = return_store_q && return_slot_q == SlotBits'(s) ?
        returned_data : saved_data_q[s];
  end
  `include "vec_sector_memory.svh"
  `include "vec_sector_mask.svh"
`endif

endmodule : vec_vmu
