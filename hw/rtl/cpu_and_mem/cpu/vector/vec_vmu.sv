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
    - Any line-client response error (load or store, retired or Case-C partial
      Page-0) raises a sticky hart fatal error with no VRF write.

  Each accepted command owns one of two instruction contexts until it
  completes. One issue datapath forms, gathers and queues the sectors of one
  command at a time, in instruction order, into a two-entry request queue:
  a store sector's 32-byte payload is copied into its entry when its last
  VRF beat is captured, and the entry is free again once the line client
  takes the request. Every identity records its context with the request
  kind, physical sector, byte mask and VRF routing of its request, and a
  response is routed by that record alone. A context completes (o_done, with its VMT
  index when the command frees one) on the edge after its last response
  and, for a load, after its last VRF write; at most one context completes
  per cycle.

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
  acknowledgement. CONCURRENT = 0 keeps one command in the unit at a time,
  for comparison.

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
*/
module vec_vmu #(
    parameter int unsigned VLEN = 256,
    parameter bit CONCURRENT = 1'b1,
    parameter bit FORWARD = 1'b1,
    parameter bit PREDECODED_MASK = 1'b0,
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
    input logic [          63:0] i_row_stride,
    input logic [          15:0] i_row_count,
    input logic [      VLEN-1:0] i_active_mask,
    input logic                  i_is_store,
    input logic [           4:0] i_vd_vs3,
    // The descriptor's registered group mask when PREDECODED_MASK is set.
    input logic [          31:0] i_reg_mask = 32'd0,
    input logic [   VmtIdxW-1:0] i_vmt_idx,
    input logic                  i_free_vmt_on_done,
    // The command's VMT segments: every sector it may touch
    input logic [      SegW-1:0] i_seg0,
    input logic [      SegW-1:0] i_seg1,

    // Status & VMT completion
    output logic                 o_ready,
    output logic                 o_idle,
    // Idle after this edge unless a command is accepted on it
    output logic                 o_idle_next,
    output logic                 o_done,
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

  typedef enum logic [3:0] {
    VMU_IDLE,
    VMU_SEC_BASE,
    VMU_SEC_MASK,
    VMU_SEC_ALLOC,
    VMU_ST_ADDR,
    VMU_ST_CAP,
    VMU_FATAL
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
  logic [4:0] vd_vs3_q;
  logic iss_ctx_q;

  // Instruction contexts: live from acceptance until completion, then one
  // cycle in the done state. Free contexts are neither.
  logic [NumCtx-1:0] ctx_live_q, ctx_done_q, ctx_issuing_q;
  logic [NumCtx-1:0] ctx_store_q, ctx_captured_q, ctx_free_vmt_q;
  logic [NumCtx-1:0][VmtIdxW-1:0] ctx_vmt_idx_q;
  logic [NumCtx-1:0][4:0] ctx_vd_q;
  logic [NumCtx-1:0][31:0] ctx_mask_q;
  // The group payload is stable while its context is occupied. Separate
  // report flags expose a load's group until completion and a store's until
  // every byte is captured; free contexts may sample a new payload.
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
  // register, the register the store's next read uses (st_next_abs_reg_q,
  // with each identity's cover bit for it), whether each identity's window
  // meets the store sector's, and the registered verdict that also gates the
  // read.
  logic [4:0] buf_abs_lo_q[NumSlots], buf_abs_hi_q[NumSlots];
  logic [4:0] prep_abs_hi_q, wb_abs_reg_q, st_next_abs_reg_q;
  logic signed [15:0] buf_abs_base_q  [NumSlots];
  logic signed [15:0] prep_abs_base_q;
  logic [NumSlots-1:0] cover_q, meet_q;
  logic fwd_ready_q;

  // Sector stepping & slot allocation
  logic [8:0] cur_sec_q, end_sec_q;
  logic [SlotBits-1:0] alloc_ptr_q;

  // Pipelined sector-preparation registers
  logic signed [14:0] prep_vrf_base_q;
  (* dont_touch = "true" *) logic [3:0][14:0] prep_vrf_base_rep_q;
  logic [2:0] prep_reg_lo_q, prep_reg_hi_q;
  logic [PhysAddrBits-1:0] prep_pa_q;
  logic [SectorBytes-1:0] prep_byte_mask_q;
  logic [3:0] prep_byte_any_grp_q;

  // Per-identity sector buffers (slots 0..5 -> hart IDs 2..7), each with the
  // context that owns its request
  logic [NumSlots-1:0] buf_valid_q, buf_ready_q, buf_ctx_q, buf_store_q, buf_rec_q;
  logic [4:0] buf_vd_q[NumSlots];
  logic [SectorBits-1:0] buf_data_q[NumSlots];
  logic [SectorBytes-1:0] buf_mask_q[NumSlots];
  logic signed [14:0] buf_vrf_base_q[NumSlots];
  logic [2:0] buf_reg_lo_q[NumSlots], buf_reg_hi_q[NumSlots];
  logic [PhysAddrBits-1:0] buf_pa_q[NumSlots];

  // Store-gather & request staging registers
  logic [2:0] st_reg_cur_q, st_reg_hi_q;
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
  assign cmd_p0_end = cmd_p0_start + 14'(cmd_last_vrf_byte - cmd_first_vrf_byte);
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

  logic signed [14:0] prep_vrf_base_d, prep_vrf_end_d;
  logic [12:0] prep_vrf_lo_d, prep_vrf_hi_d;
  logic [2:0] prep_reg_lo_d, prep_reg_hi_d;
  logic [PhysAddrBits-1:0] prep_pa_d;
  logic [ SectorBytes-1:0] prep_byte_mask_d;

  assign prep_vrf_base_d = $signed(
      {1'b0, cur_sec_q, 5'b00000}
  ) - $signed(
      {3'b000, page_offset_q}
  ) + $signed(
      {2'b00, first_vrf_byte_q}
  );
  assign prep_vrf_end_d = prep_vrf_base_d + 15'sd31;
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

  always_comb begin
    for (int j = 0; j < SectorBytes; j++) begin
      logic signed [14:0] b_vrf;
      logic in_bounds;
      logic [9:0] elem_idx;
      b_vrf = $signed(prep_vrf_base_rep_q[j/8]) + $signed({10'd0, 5'(j)});
      in_bounds = (b_vrf >= $signed({2'b00, first_vrf_byte_q})) &&
          (b_vrf <= $signed({2'b00, last_vrf_byte_q}));
      elem_idx = b_vrf[9:0] >> eew_log2_q;
      prep_byte_mask_d[j] = in_bounds && active_mask_q[elem_idx[$clog2(VLEN)-1:0]];
    end
  end

  // Store-beat byte accumulation from VRF read port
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
      if ((b_vrf >= 15'sd0) && (b_reg == st_reg_cur_q) && st_sec_mask_q[j]) begin
        st_sec_data_next[8*j+:8] = i_xr_data[8*b_off+:8];
      end
    end
  end

  // Load-writeback slot selection & beat alignment
  logic wb_pick_valid;
  logic [SlotBits-1:0] wb_pick_slot;
  always_comb begin
    wb_pick_valid = 1'b0;
    wb_pick_slot  = '0;
    for (int s = 0; s < NumSlots; s++) begin
      if (!wb_pick_valid && buf_valid_q[s] && buf_ready_q[s]) begin
        wb_pick_valid = 1'b1;
        wb_pick_slot  = SlotBits'(s);
      end
    end
  end

  logic [VLEN-1:0] wb_beat_data;
  logic [VlenBytes-1:0] wb_beat_be;
  always_comb begin
    for (int m = 0; m < VlenBytes; m++) begin
      logic [9:0] g_byte;
      logic signed [14:0] s_off;
      g_byte = ({7'd0, wb_reg_cur_q} << Log2VlenBytes) | 10'(m);
      s_off  = $signed({5'd0, g_byte}) - wb_vrf_base_q;
      if ((s_off >= 15'sd0) && (s_off < 15'sd32)) begin
        wb_beat_be[m]        = wb_mask_q[s_off[4:0]];
        wb_beat_data[8*m+:8] = wb_data_q[8*s_off[4:0]+:8];
      end else begin
        wb_beat_be[m]        = 1'b0;
        wb_beat_data[8*m+:8] = 8'h00;
      end
    end
  end

  // Response decoding
  logic [LineIdBits-1:0] resp_id_rel;
  logic [SlotBits-1:0] resp_slot;
  logic resp_error_now;

  assign resp_id_rel    = i_lc_resp_id - LineIdBits'(LineIdBase);
  assign resp_slot      = resp_id_rel[SlotBits-1:0];
  assign resp_error_now = i_lc_resp_valid && i_lc_resp_error;

  logic [SlotBits-1:0] alloc_ptr_next;
  assign alloc_ptr_next = (alloc_ptr_q == SlotBits'(NumSlots - 1)) ? '0 : (alloc_ptr_q + 3'd1);

  // --------------------------------------------------------------------------
  // Context completion and acceptance
  // --------------------------------------------------------------------------
  // A context has drained once the issue datapath has left it and no
  // identity, writeback beat or registered VRF write belongs to it.
  logic [NumCtx-1:0] ctx_slot_busy, ctx_wb_busy, ctx_drained, ctx_enter_done, ctx_free;
  always_comb begin
    for (int c = 0; c < NumCtx; c++) begin
      ctx_slot_busy[c] = 1'b0;
      for (int s = 0; s < NumSlots; s++) begin
        if (buf_valid_q[s] && !buf_rec_q[s] && (buf_ctx_q[s] == 1'(c))) ctx_slot_busy[c] = 1'b1;
      end
      ctx_wb_busy[c] = ((wb_state_q == WB_BEAT) && (wb_ctx_q == 1'(c))) ||
                       (xw_en_q && (xw_ctx_q == 1'(c)));
      ctx_drained[c] = ctx_live_q[c] && !ctx_issuing_q[c] && !ctx_slot_busy[c] && !ctx_wb_busy[c];
      ctx_free[c] = !ctx_live_q[c] && !ctx_done_q[c];
    end
  end
  // One completion per cycle; context 0 goes first when both drain together.
  assign ctx_enter_done[0] = ctx_drained[0];
  assign ctx_enter_done[1] = ctx_drained[1] && !ctx_drained[0];

  // The reported masks after this edge for the contexts already live: a
  // completing context drops both, and a store whose last sector is queued
  // on this edge drops its store mask. A fatal stop changes neither.
  logic fatal_now, capture_last;
  assign fatal_now = i_fatal_stop || resp_error_now || fatal_q;
  assign capture_last = !fatal_now && (cur_sec_q == end_sec_q) &&
      (((issue_state_q == VMU_SEC_ALLOC) && (prep_byte_any_grp_q == 4'b0000)) ||
       ((issue_state_q == VMU_ST_CAP) && (st_reg_cur_q == st_reg_hi_q)));

  // The record completes once it owns no identity, after any context that
  // completes on the same edge (one completion per cycle).
  logic rec_slot_busy, rec_enter_done, rec_free;
  assign rec_slot_busy = |(buf_valid_q & buf_rec_q);
  assign rec_enter_done = rec_valid_q && !rec_slot_busy && !(|ctx_drained);
  assign rec_free = Fwd && !rec_busy_q;

  // A captured retired store that still owns an identity moves into a free
  // record. On the capture edge that identity is the last sector's
  // (VMU_ST_CAP allocates it on this edge) or an earlier one (an all-inactive
  // last sector in VMU_SEC_ALLOC); a deferred move, for a store that captured
  // while the record was busy, uses registered state only. An older waiting
  // store moves first.
  logic move_cap, move_any;
  logic [NumCtx-1:0] move_def;
  logic move_ctx;
  assign move_cap = rec_free && capture_last && ctx_store_q[iss_ctx_q] &&
      ctx_free_vmt_q[iss_ctx_q] &&
      ((issue_state_q == VMU_ST_CAP) || ctx_slot_busy[iss_ctx_q]);
  for (genvar c = 0; c < NumCtx; c++) begin : gen_move_def
    assign move_def[c] = rec_free && !fatal_now && ctx_live_q[c] && ctx_store_q[c] &&
        ctx_free_vmt_q[c] && ctx_captured_q[c] && !ctx_issuing_q[c] && ctx_slot_busy[c];
  end
  assign move_any = move_cap || (|move_def);
  assign move_ctx = move_def[0] ? 1'b0 : move_def[1] ? 1'b1 : iss_ctx_q;

  // Forwarding verdict for the register the store's next read uses: pending
  // after this edge while a load identity covering it stays valid (its last
  // writeback beat is not on this edge) or the writeback beat is on it. An
  // identity covers the read when its registers include it and its window
  // meets the store sector's, so it writes a byte the beat may capture. A
  // store identity's register fields are stale and never count.
  logic [NumSlots-1:0] slot_pending;
  logic wb_last_beat, pending_next;
  assign wb_last_beat = (wb_state_q == WB_BEAT) && (wb_reg_cur_q == wb_reg_hi_q);
  always_comb begin
    for (int s = 0; s < NumSlots; s++) begin
      slot_pending[s] = buf_valid_q[s] && !buf_store_q[s] && cover_q[s] &&
          !(wb_last_beat && (wb_slot_q == SlotBits'(s)));
    end
  end
  assign pending_next = Fwd && ((|slot_pending) ||
      ((wb_state_q == WB_BEAT) && (wb_abs_reg_q == st_next_abs_reg_q) && meet_q[wb_slot_q]));
  always_comb begin
    o_load_mask_kept  = 32'd0;
    o_store_mask_kept = 32'd0;
    for (int c = 0; c < NumCtx; c++) begin
      if (fatal_now || ctx_done_q[c] || !ctx_enter_done[c]) begin
        o_load_mask_kept = o_load_mask_kept | ctx_load_mask_q[c];
        if (!(capture_last && (iss_ctx_q == 1'(c))))
          o_store_mask_kept = o_store_mask_kept | ctx_store_mask_q[c];
      end
    end
  end

  for (genvar c = 0; c < NumCtx; c++) begin : gen_ctx_ownership
    assign o_ctx_mask[32*c+:32] = ctx_mask_q[c];
    assign o_ctx_load_kept[c] = ctx_load_report_q[c] &&
        (fatal_now || ctx_done_q[c] || !ctx_enter_done[c]);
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
  assign alloc_ctx = !ctx_free[0];
  assign unit_empty = !(|ctx_live_q) && !(|ctx_done_q) && !rec_busy_q;
  assign overlap_ok = CONCURRENT && i_free_vmt_on_done && (|ctx_free) && cmd_seen_q && cmd_clear_q;
  assign o_ready = (issue_state_q == VMU_IDLE) && (unit_empty || overlap_ok);
  assign cmd_accept = i_cmd_valid && o_ready;

  // Payloads have no effect until the corresponding state becomes live.
  // Sample the command while idle and the context fields while free, so
  // acceptance controls only ownership. The accepting edge captures the
  // same descriptor as the ownership flags, including an immediate launch.
  always_ff @(posedge i_clk) begin
    if (issue_state_q == VMU_IDLE) begin
      ppn0_q           <= i_ppn0;
      ppn1_q           <= i_ppn1;
      page_offset_q    <= i_page_offset;
      first_vrf_byte_q <= cmd_first_vrf_byte;
      last_vrf_byte_q  <= cmd_last_vrf_byte;
      eew_log2_q       <= i_eew_log2;
      active_mask_q    <= i_active_mask;
      is_store_q       <= i_is_store;
      vd_vs3_q         <= i_vd_vs3;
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

  // Clear the gather payload throughout allocation, including a stalled
  // allocation. Only the issue FSM exposes a completed sector. Likewise,
  // an empty queue entry can sample its payload before it becomes valid;
  // a valid entry stays untouched until the client takes the request.
  always_ff @(posedge i_clk) begin
    if (issue_state_q == VMU_SEC_ALLOC) st_sec_data_q <= '0;
    else if (issue_state_q == VMU_ST_CAP) st_sec_data_q <= st_sec_data_next;
    if (!pay_valid_q[pay_wr_q]) begin
      pay_addr_q[pay_wr_q] <= is_store_q ? st_sec_pa_q : prep_pa_q;
      pay_mask_q[pay_wr_q] <= is_store_q ? st_sec_mask_q : '0;
      pay_data_q[pay_wr_q] <= is_store_q ? st_sec_data_next : '0;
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
      buf_valid_q        <= '0;
      buf_ready_q        <= '0;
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
    end else begin
      cmd_seen_q <= i_cmd_valid && !cmd_accept;
      cmd_clear_q <= !cmd_conflict;
      cmd_fwd_q <= i_cmd_valid && !cmd_accept && i_is_store && i_free_vmt_on_done;
      xw_en_q <= 1'b0;

      if (i_fatal_stop || resp_error_now || fatal_q) begin
        issue_state_q <= VMU_FATAL;
        wb_state_q    <= WB_IDLE;
        if (resp_error_now && !fatal_q) begin
          fatal_q      <= 1'b1;
          fatal_addr_q <= buf_pa_q[resp_slot];
        end
        if (i_lc_resp_valid) begin
          buf_valid_q[resp_slot] <= 1'b0;
          buf_ready_q[resp_slot] <= 1'b0;
        end
      end else begin
        // 1. Line-client responses, by the identity's own request kind. The
        // data array takes one write at the response's slot, so it maps to
        // distributed RAM instead of a register per bit with a decoded enable.
        if (i_lc_resp_valid) begin
          if (buf_store_q[resp_slot]) begin
            buf_valid_q[resp_slot] <= 1'b0;
            buf_ready_q[resp_slot] <= 1'b0;
          end else begin
            buf_data_q[resp_slot]  <= i_lc_resp_data;
            buf_ready_q[resp_slot] <= 1'b1;
          end
        end

        // 2. Load VRF writeback FSM, routed by the slot's context
        unique case (wb_state_q)
          WB_IDLE: begin
            if (wb_pick_valid) begin
              wb_slot_q     <= wb_pick_slot;
              wb_ctx_q      <= buf_ctx_q[wb_pick_slot];
              wb_vd_q       <= buf_vd_q[wb_pick_slot];
              wb_reg_cur_q  <= buf_reg_lo_q[wb_pick_slot];
              wb_reg_hi_q   <= buf_reg_hi_q[wb_pick_slot];
              wb_vrf_base_q <= buf_vrf_base_q[wb_pick_slot];
              wb_mask_q     <= buf_mask_q[wb_pick_slot];
              wb_data_q     <= buf_data_q[wb_pick_slot];
              wb_state_q    <= WB_BEAT;
            end
          end
          WB_BEAT: begin
            xw_en_q   <= |wb_beat_be;
            xw_ctx_q  <= wb_ctx_q;
            xw_addr_q <= wb_vd_q + {2'b00, wb_reg_cur_q};
            xw_data_q <= wb_beat_data;
            xw_be_q   <= wb_beat_be;
            if (wb_reg_cur_q == wb_reg_hi_q) begin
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
        if (pay_valid_q[pay_rd_q] && i_lc_req_ready) begin
          pay_valid_q[pay_rd_q] <= 1'b0;
          pay_rd_q              <= !pay_rd_q;
        end

        // 4. Context completion: one cycle in the done state, then free
        for (int c = 0; c < NumCtx; c++) begin
          if (ctx_done_q[c]) begin
            ctx_done_q[c] <= 1'b0;
          end else if (ctx_enter_done[c]) begin
            ctx_live_q[c] <= 1'b0;
            ctx_load_report_q[c] <= 1'b0;
            ctx_store_report_q[c] <= 1'b0;
            ctx_done_q[c] <= 1'b1;
          end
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

        // 5. Sector issue FSM
        unique case (issue_state_q)
          VMU_IDLE: begin
            if (cmd_accept) begin
              iss_ctx_q                     <= alloc_ctx;
              ctx_live_q[alloc_ctx]         <= 1'b1;
              ctx_issuing_q[alloc_ctx]      <= 1'b1;
              ctx_captured_q[alloc_ctx]     <= 1'b0;
              ctx_load_report_q[alloc_ctx]  <= !i_is_store;
              ctx_store_report_q[alloc_ctx] <= i_is_store;
              cur_sec_q                     <= cmd_p0_start[13:5];
              end_sec_q                     <= cmd_p0_end[13:5];
              issue_state_q                 <= VMU_SEC_BASE;
            end
          end

          VMU_SEC_BASE: begin
            prep_vrf_base_q <= prep_vrf_base_d;
            prep_abs_base_q <= prep_abs_base_d;
            for (int r = 0; r < 4; r++) begin
              prep_vrf_base_rep_q[r] <= prep_vrf_base_d;
            end
            prep_reg_lo_q <= prep_reg_lo_d;
            prep_reg_hi_q <= prep_reg_hi_d;
            prep_pa_q     <= prep_pa_d;
            issue_state_q <= VMU_SEC_MASK;
          end

          VMU_SEC_MASK: begin
            prep_byte_mask_q <= prep_byte_mask_d;
            for (int g = 0; g < 4; g++) begin
              prep_byte_any_grp_q[g] <= |prep_byte_mask_d[8*g+:8];
            end
            issue_state_q <= VMU_SEC_ALLOC;
          end

          VMU_SEC_ALLOC: begin
            if (prep_byte_any_grp_q == 4'b0000) begin
              // Skip sectors whose elements are all masked off.
              if (cur_sec_q == end_sec_q) begin
                ctx_issuing_q[iss_ctx_q]      <= 1'b0;
                ctx_captured_q[iss_ctx_q]     <= 1'b1;
                ctx_store_report_q[iss_ctx_q] <= 1'b0;
                issue_state_q                 <= VMU_IDLE;
              end else begin
                cur_sec_q     <= cur_sec_q + 9'd1;
                issue_state_q <= VMU_SEC_BASE;
              end
            end else if (!buf_valid_q[alloc_ptr_q] && !pay_valid_q[pay_wr_q]) begin
              if (!is_store_q) begin
                buf_valid_q[alloc_ptr_q]    <= 1'b1;
                buf_ready_q[alloc_ptr_q]    <= 1'b0;
                buf_ctx_q[alloc_ptr_q]      <= iss_ctx_q;
                buf_store_q[alloc_ptr_q]    <= 1'b0;
                buf_vd_q[alloc_ptr_q]       <= vd_vs3_q;
                buf_mask_q[alloc_ptr_q]     <= prep_byte_mask_q;
                buf_vrf_base_q[alloc_ptr_q] <= prep_vrf_base_q;
                buf_reg_lo_q[alloc_ptr_q]   <= prep_reg_lo_q;
                buf_reg_hi_q[alloc_ptr_q]   <= prep_reg_hi_q;
                buf_abs_lo_q[alloc_ptr_q]   <= st_next_abs_reg_q;
                buf_abs_hi_q[alloc_ptr_q]   <= prep_abs_hi_q;
                buf_abs_base_q[alloc_ptr_q] <= prep_abs_base_q;
                buf_rec_q[alloc_ptr_q]      <= 1'b0;
                buf_pa_q[alloc_ptr_q]       <= prep_pa_q;
                pay_valid_q[pay_wr_q]       <= 1'b1;
                pay_write_q[pay_wr_q]       <= 1'b0;
                pay_ctx_q[pay_wr_q]         <= iss_ctx_q;
                pay_rec_q[pay_wr_q]         <= 1'b0;
                pay_slot_q[pay_wr_q]        <= alloc_ptr_q;
                pay_wr_q                    <= !pay_wr_q;
                alloc_ptr_q                 <= alloc_ptr_next;
                if (cur_sec_q == end_sec_q) begin
                  ctx_issuing_q[iss_ctx_q] <= 1'b0;
                  issue_state_q            <= VMU_IDLE;
                end else begin
                  cur_sec_q     <= cur_sec_q + 9'd1;
                  issue_state_q <= VMU_SEC_BASE;
                end
              end else begin
                st_reg_cur_q  <= prep_reg_lo_q;
                st_reg_hi_q   <= prep_reg_hi_q;
                st_vrf_base_q <= prep_vrf_base_q;
                st_sec_mask_q <= prep_byte_mask_q;
                st_sec_pa_q   <= prep_pa_q;
                issue_state_q <= VMU_ST_ADDR;
              end
            end
          end

          VMU_ST_ADDR: begin
            // o_xr_addr presents vd_vs3_q + st_reg_cur_q on this edge, once
            // no load write of that register is pending.
            if (i_xr_grant && fwd_ready_q) issue_state_q <= VMU_ST_CAP;
          end

          VMU_ST_CAP: begin
            if (st_reg_cur_q == st_reg_hi_q) begin
              // Slot alloc_ptr_q and queue entry pay_wr_q remained free
              // because only VMU_SEC_ALLOC/VMU_ST_CAP fill them.
              buf_valid_q[alloc_ptr_q] <= 1'b1;
              buf_ready_q[alloc_ptr_q] <= 1'b0;
              buf_ctx_q[alloc_ptr_q]   <= iss_ctx_q;
              buf_store_q[alloc_ptr_q] <= 1'b1;
              buf_rec_q[alloc_ptr_q]   <= move_cap && !(|move_def);
              buf_pa_q[alloc_ptr_q]    <= st_sec_pa_q;
              pay_valid_q[pay_wr_q]    <= 1'b1;
              pay_write_q[pay_wr_q]    <= 1'b1;
              pay_ctx_q[pay_wr_q]      <= iss_ctx_q;
              pay_rec_q[pay_wr_q]      <= move_cap && !(|move_def);
              pay_slot_q[pay_wr_q]     <= alloc_ptr_q;
              pay_wr_q                 <= !pay_wr_q;
              alloc_ptr_q              <= alloc_ptr_next;
              if (cur_sec_q == end_sec_q) begin
                // The queue entry holds the last sector's bytes until the
                // line client takes a copy: every source byte is captured.
                ctx_issuing_q[iss_ctx_q]      <= 1'b0;
                ctx_captured_q[iss_ctx_q]     <= 1'b1;
                ctx_store_report_q[iss_ctx_q] <= 1'b0;
                issue_state_q                 <= VMU_IDLE;
              end else begin
                cur_sec_q     <= cur_sec_q + 9'd1;
                issue_state_q <= VMU_SEC_BASE;
              end
            end else begin
              st_reg_cur_q  <= st_reg_cur_q + 3'd1;
              issue_state_q <= VMU_ST_ADDR;
            end
          end

          default: ;  // VMU_FATAL holds until reset
        endcase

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

  // Each identity's window test against the sector in preparation. Two
  // 32-byte windows share a byte when their first bytes are less than 32
  // apart; when both also meet the register an identity's cover bit names,
  // they share a byte of that register.
  logic [NumSlots-1:0] slot_meet;
  always_comb begin
    for (int s = 0; s < NumSlots; s++) begin
      logic signed [16:0] apart;
      apart = 17'(buf_abs_base_q[s]) - 17'(prep_abs_base_q);
      slot_meet[s] = (apart > -17'sd32) && (apart < 17'sd32);
    end
  end

  // The forwarding verdict, registered for the read enable, and the registers
  // it compares: the store's next read register and each identity's cover bit
  // for it (from the preparation fields, and advanced past each read), each
  // identity's window test, held for the sector's reads, and the writeback
  // beat's register.
  always_ff @(posedge i_clk) begin
    if (i_rst) fwd_ready_q <= !Fwd;
    else fwd_ready_q <= !pending_next;
    if (issue_state_q == VMU_SEC_MASK) begin
      st_next_abs_reg_q <= vd_vs3_q + 5'(prep_reg_lo_q);
      prep_abs_hi_q     <= vd_vs3_q + 5'(prep_reg_hi_q);
      meet_q            <= slot_meet;
      for (int s = 0; s < NumSlots; s++) begin
        cover_q[s] <= (buf_abs_lo_q[s] <= (vd_vs3_q + 5'(prep_reg_lo_q))) &&
            ((vd_vs3_q + 5'(prep_reg_lo_q)) <= buf_abs_hi_q[s]) && slot_meet[s];
      end
    end else if ((issue_state_q == VMU_ST_ADDR) && i_xr_grant && fwd_ready_q) begin
      st_next_abs_reg_q <= st_next_abs_reg_q + 5'd1;
      for (int s = 0; s < NumSlots; s++) begin
        cover_q[s] <= (buf_abs_lo_q[s] <= (st_next_abs_reg_q + 5'd1)) &&
            ((st_next_abs_reg_q + 5'd1) <= buf_abs_hi_q[s]) && meet_q[s];
      end
    end
    if ((wb_state_q == WB_IDLE) && wb_pick_valid) wb_abs_reg_q <= buf_abs_lo_q[wb_pick_slot];
    else if ((wb_state_q == WB_BEAT) && !wb_last_beat) wb_abs_reg_q <= wb_abs_reg_q + 5'd1;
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

  // A request is made a state early, for the read in VMU_ST_ADDR; with
  // forwarding only when the register it names has no pending load write
  // after this edge, and not on a sector's last beat.
  logic xr_req_alloc;
  assign xr_req_alloc = (issue_state_q == VMU_SEC_ALLOC) && is_store_q && (|prep_byte_any_grp_q) &&
      !buf_valid_q[alloc_ptr_q] && !pay_valid_q[pay_wr_q];
  if (Fwd) begin : gen_fwd_req
    assign o_xr_req = !pending_next && ((issue_state_q == VMU_ST_ADDR) ||
        ((issue_state_q == VMU_ST_CAP) && (st_reg_cur_q != st_reg_hi_q)) || xr_req_alloc);
  end else begin : gen_req
    assign o_xr_req = (issue_state_q == VMU_ST_ADDR) || (issue_state_q == VMU_ST_CAP) ||
        xr_req_alloc;
  end
  assign o_xr_en = (issue_state_q == VMU_ST_ADDR) && i_xr_grant && fwd_ready_q;
  assign o_xr_addr = vd_vs3_q + {2'b00, st_reg_cur_q};

  assign o_xw_en = xw_en_q && !i_fatal_stop && !resp_error_now && !fatal_q;
  assign o_xw_addr = xw_addr_q;
  assign o_xw_data = xw_data_q;
  assign o_xw_be = xw_be_q;

  assign o_lc_req_valid = !i_fatal_stop && !resp_error_now && !fatal_q && pay_valid_q[pay_rd_q];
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
  localparam int unsigned HoldW = 2 * SegW + 2 * VmtPpnBits + VmtIdxW + 85;
  logic [HoldW-1:0] cmd_hold, cmd_hold_q;
  assign cmd_hold = {
    (PREDECODED_MASK ? i_reg_mask : 32'd0),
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
  // accepted on the edge of a response error or fatal stop is dropped (the
  // unit enters VMU_FATAL), so it adds nothing to the prediction.
  logic [31:0] ref_load_mask, ref_store_mask, next_load_mask_q, next_store_mask_q;
  always @(posedge i_clk) begin
    next_load_mask_q <= o_load_mask_kept |
        ((cmd_accept && !fatal_now && !i_is_store) ? cmd_reg_mask : 32'd0);
    next_store_mask_q <= o_store_mask_kept |
        ((cmd_accept && !fatal_now && i_is_store) ? cmd_reg_mask : 32'd0);
  end
  always_comb begin
    ref_load_mask  = 32'd0;
    ref_store_mask = 32'd0;
    for (int c = 0; c < NumCtx; c++) begin
      if (ctx_live_q[c] && !ctx_store_q[c]) ref_load_mask = ref_load_mask | ctx_mask_q[c];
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
      // A presented command holds still until the unit takes it: the
      // registered ordering check is made from the command a cycle earlier.
      assert (!(cmd_seen_q && i_cmd_valid) || (cmd_hold == cmd_hold_q));
      assert (!PREDECODED_MASK || !i_cmd_valid || (i_reg_mask == cmd_decoded_mask));
      // The reported masks follow the context flags exactly, and
      // the kept masks predict them.
      assert ((o_load_mask == ref_load_mask) && (o_store_mask == ref_store_mask));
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
                 (ctx_live_q[buf_ctx_q[s]] && (buf_store_q[s] == ctx_store_q[buf_ctx_q[s]]))));
      end
      assert ($onehot0(ctx_done_q));
      assert (!(rec_done_q && ((|ctx_done_q) || rec_valid_q)));
      assert (rec_busy_q == (rec_valid_q || rec_done_q));
      assert (Fwd || (!rec_valid_q && !rec_done_q));
      assert ((ctx_live_q & ctx_done_q) == '0);
      assert ((issue_state_q == VMU_IDLE) || (issue_state_q == VMU_FATAL) ||
              (ctx_live_q[iss_ctx_q] && ctx_issuing_q[iss_ctx_q]));
      assert ((ctx_issuing_q & ~ctx_live_q) == '0);
    end
  end
`endif
`endif


`ifdef VEC_VMU_CTX_COVER
  always_ff @(posedge i_clk) begin
    if (!i_rst) begin
      // Reachable once a posted store drains beside a load.
      c_done_collision : cover (ctx_drained == 2'b11);
      c_queue_full : cover (pay_valid_q == 2'b11);
    end
  end
`endif

`ifdef VEC_VMU_PROOF
  logic f_past_valid = 1'b0;
  logic [5:0] f_pending = '0;
  logic [4:0] f_issued = '0;
  logic f_started = 1'b0;
  // The selected slot or request-queue entry is full: preparation waits.
  logic f_alloc_stall;
  assign f_alloc_stall = (issue_state_q == VMU_SEC_ALLOC) &&
                         (buf_valid_q[alloc_ptr_q] || pay_valid_q[pay_wr_q]);
`ifdef VEC_VMU_COVER_PROOF
  // A concrete fair schedule makes the reachability checks inexpensive:
  // return responses promptly or after filling all six slots. Safety
  // checks do not use this schedule and allow arbitrary response order.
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
    assume (i_page_offset == 12'd1 && i_first_elem == 0 && i_last_elem == 192);
    assume (i_eew_log2 == 0 && i_active_mask == '1 && !i_is_store);
    assume (i_vd_vs3 == 8 && i_vmt_idx == 0 && i_free_vmt_on_done);
    assume (i_row_stride == 0 && i_row_count == 1);
    if (i_lc_resp_valid) begin
      assume (i_lc_resp_id >= 2 && i_lc_resp_id < 8);
      assume (f_pending[i_lc_resp_id-2]);
    end
    if (i_rst) begin
      f_pending <= '0;
      f_issued  <= '0;
      f_started <= 1'b0;
    end else begin
      if (i_cmd_valid) f_started <= 1'b1;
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
              {
                prep_vrf_base_q,
                prep_vrf_base_rep_q,
                prep_reg_lo_q,
                prep_reg_hi_q,
                prep_pa_q,
                prep_byte_mask_q,
                prep_byte_any_grp_q
              }
          ));
        end
        if ($past(o_lc_req_valid && !i_lc_req_ready)) begin
          p_request_stable :
          assert (o_lc_req_valid && $stable(
              {o_lc_req_addr, o_lc_req_id, o_lc_req_mask, o_lc_req_data}
          ));
        end
      end
      c_full_slot : cover (issue_state_q == VMU_SEC_ALLOC && buf_valid_q[alloc_ptr_q]);
      c_complete : cover (o_done);
      c_done_enters_idle : cover (f_past_valid && !$past(i_rst) && $past(o_done) && o_idle);
      c_req_stall_reached :
      cover (f_past_valid && !$past(i_rst) && $past(o_lc_req_valid && !i_lc_req_ready));
    end
  end
`endif

endmodule : vec_vmu
