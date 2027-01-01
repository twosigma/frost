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
`include "coherence_types.svh"
// A resident request owns its image until the completion credit returns.
module coherence_home_engine #(
    parameter int unsigned ADDR_WIDTH = 32,
    parameter int unsigned LINE_BYTES = 64,
    parameter int unsigned WAYS = 4,
    // RVY: the engine carries a capability tag for each 16-byte granule of
    // its image (coherence_types.svh). It must equal coherence_pkg::Rvy.
    parameter bit RVY = coherence_pkg::Rvy,
    localparam int unsigned WayBits = WAYS > 1 ? $clog2(WAYS) : 1,
    localparam int unsigned Granules = LINE_BYTES / 16
) (
    input logic i_clk,
    input logic i_rst,
    input logic i_stop,
    input logic i_work_valid,
    input logic [ADDR_WIDTH+coherence_pkg::ChDBits-1:0] i_work,
    input logic [5:0] i_tid,
    input logic i_work_error,
    output logic o_idle,
    output logic o_lookup_pending,
    output logic o_lookup_valid,
    input logic i_lookup_ready,
    // The lookup's address: the work's on its dispatch cycle, then o_addr.
    output logic [ADDR_WIDTH-1:0] o_lookup_addr,
    output logic [ADDR_WIDTH-1:0] o_addr,
    output logic [5:0] o_tid,
    output logic [3:0] o_opcode,
    output logic o_maintenance,
    output logic o_non_alloc,
    input logic i_decision_valid,
    input logic i_decision_resident,
    input logic [WayBits-1:0] i_decision_way,
    input logic [1:0] i_decision_state,
    // The decision's parallel read of the line's set is in flight: a resident
    // decision that needs data takes it (o_take_spec) instead of a row read.
    input logic i_decision_spec,
    output logic o_take_spec,
    output logic o_read_valid,
    output logic o_read_offer,
    input logic i_read_ready,
    output logic [WayBits-1:0] o_way,
    input logic i_data_valid,
    input logic [8*LINE_BYTES-1:0] i_data,
    // RVY: the row's tags, with i_data.
    input logic [Granules-1:0] i_data_ctag = '0,
    output logic o_p_valid,
    input logic i_p_ready,
    output logic [ADDR_WIDTH+coherence_pkg::ChPBits-1:0] o_p,
    input logic i_r_valid,
    output logic o_r_ready,
    input logic [ADDR_WIDTH+coherence_pkg::ChRBits-1:0] i_r,
    output logic o_wa_valid,
    input logic i_wa_ready,
    output logic [ADDR_WIDTH+coherence_pkg::ChWaBits-1:0] o_wa,
    output logic o_update_valid,
    input logic i_update_ready,
    output logic [LINE_BYTES-1:0] o_update_mask,
    output logic [8*LINE_BYTES-1:0] o_update_data,
    // RVY: the image's tags. The array writes a granule's tag exactly when
    // o_update_mask writes a byte of it.
    output logic [Granules-1:0] o_update_ctag,
    input logic i_updated,
    output logic o_result_valid,
    input logic i_result_ready,
    output logic [ADDR_WIDTH+coherence_pkg::ChGBits-1:0] o_result,
    output logic [255:0] o_image,
    // RVY: the tags of o_image's sector.
    output logic [1:0] o_image_ctag,
`ifdef COHERENCE_HOME_CONTROL
    output logic o_tag_owner,
    output logic o_unpinned_owner,
    output logic o_pin_owner,
    output logic o_initial_error,
    output logic o_read_owner,
    output logic o_update_owner,
    // In Result with its result accepted: the engine's last busy cycle.
    output logic o_result_done,
`endif
`ifdef COH_MAINT_OWNED
    output logic [4:0] o_maint_state,
`endif
    output logic o_fatal
);
`ifndef SYNTHESIS
  // Registers power up arbitrary and the reset can reach this module a few
  // cycles after the first edge, so the simulation checks begin at the first
  // reset.
`ifdef FORMAL
  // Formal tasks start from a reset or from an induction state; the checks
  // apply in both.
  wire sim_reset_seen_q = 1'b1;
`else
  logic sim_reset_seen_q = 1'b0;
  always_ff @(posedge i_clk) if (i_rst) sim_reset_seen_q <= 1'b1;
`endif
`endif
  `FROST_COHERENCE_TYPES(ADDR_WIDTH)
  // Lookup lasts from work acceptance through the tag decision;
  // lookup_sent_q records that the tag port accepted the lookup.
  typedef enum logic [3:0] {
    Free,
    Lookup,
    Service,
    Update,
    UpdateWait,
    Result,
    Fatal
  } phase_t;
  typedef enum logic [2:0] {
    ProbeDone,
    ProbeOffer,
    ProbeWait,
    ProbeAck
  } probe_phase_t;
  // One-hot, so the home's decision reads the idle state as one flop.
  (* fsm_encoding = "one_hot" *) phase_t phase_q;
  // This copy of the Free state drives only the write byte enables.
`ifdef FROST_XILINX_PRIMS
  (* keep = "true" *)
`endif
  logic write_free_q;
  probe_phase_t probe_phase_q;
  coh_d_t request_q, work_in;
  coh_p_t probe_q;
  coh_r_t reply;
  coh_wa_t ack_q;
  logic [1:0] ack_put_q;
  coh_g_t result;
  logic [5:0] tid_q;
  logic [WayBits-1:0] way_q;
  logic [8*LINE_BYTES-1:0] image_q;
  logic [1:0] state_q;
  logic read_sent_q, read_done_q, dirty_q, failed_q, error_q, lookup_sent_q;
  // The service needs only its row: no probe, so no reply, no merge and no
  // update. Its data's arrival completes it, and the result is offered in
  // that cycle with the arriving sector (early_result).
  logic quick_q, early_result;
  // The result handshake registered. The engine leaves Result on the cycle
  // after its result is accepted, so the result ready (the home forms it in
  // the offer's own cycle from the offer and the engine's registered slot
  // match) loads this flop alone and never the phase or the write-data
  // enables. While it is set the engine offers nothing.
  logic result_taken_q;
  // A prefetch's decision found no resident line (or a blocked one): it
  // goes to Result with nothing to read or probe. Cleared as the engine
  // leaves Result.
  logic absent_q;
  wire  prefetch = request_q.opcode == coherence_pkg::Prefetch;
  logic probe_matches, upper, run, needs_probe, needs_data, snapshot_read;
  localparam int unsigned ProbeAddrGroups = (ADDR_WIDTH + 7) / 8;
  (* keep = "true" *) wire [ProbeAddrGroups-1:0] probe_addr_equal;
  logic reply_fire, reply_fatal, service_error, service_dirty, service_complete;
  logic data_complete, probe_complete, deciding;
  // Reset clears the service controls and the home's arbiters. The unreset
  // image holds through reset. Only a stop gates internal work and offers.
  assign run = !i_stop;
  assign reply = i_r;
  assign work_in = i_work;
  assign upper = LINE_BYTES == 64 && request_q.addr[5];
  assign snapshot_read = request_q.opcode == coherence_pkg::ReadOnceIF ||
      request_q.opcode == coherence_pkg::ReadOncePTW || request_q.opcode == coherence_pkg::DMARead;
  assign needs_probe = snapshot_read || request_q.opcode == coherence_pkg::Atomic ||
      request_q.opcode == coherence_pkg::StoreConditional ||
      request_q.opcode == coherence_pkg::DMAWrite;
  assign needs_data = request_q.opcode != coherence_pkg::DMAWrite &&
      request_q.opcode != coherence_pkg::Prefetch;
  assign o_idle = phase_q == Free;
  assign deciding = phase_q == Lookup && lookup_sent_q;
`ifdef COHERENCE_HOME_CONTROL
  assign o_tag_owner = deciding;
  // A prefetch never takes a way pin.
  assign o_unpinned_owner = phase_q == Lookup || (phase_q != Free && prefetch);
  assign o_pin_owner = !prefetch && (phase_q == Service || phase_q == Update ||
      phase_q == UpdateWait || phase_q == Fatal || (phase_q == Result && read_sent_q));
  always_ff @(posedge i_clk) begin
    if (i_rst) o_initial_error <= 1'b0;
    else if (run && i_work_valid) o_initial_error <= i_work_error;
    if (!i_rst && phase_q == Result && !read_sent_q) assert (o_initial_error);
    if (!i_rst && phase_q != Free && o_initial_error)
      assert (phase_q == Result && error_q && !read_sent_q);
    if (!i_rst && absent_q) assert (phase_q == Result && prefetch && !error_q);
    // A prefetch never parks, so its work never carries a wake error.
    if (!i_rst && run && i_work_valid)
      assert (!(i_work_error && work_in.opcode == coherence_pkg::Prefetch));
  end
  assign o_read_owner   = (phase_q == Service || phase_q == Fatal) && read_sent_q && !read_done_q;
  assign o_update_owner = phase_q == UpdateWait;
  assign o_result_done  = phase_q == Result && result_taken_q;
`endif
  // A dispatched request offers its lookup on its work's cycle. A selecting
  // arbiter holds the offer from its next cycle, when the engine is in
  // Lookup with the same address. o_lookup_pending exposes the already-in-Lookup
  // offer separately from dispatch_lookup so direct-launch gating does not pass
  // through i_work_valid.
  wire dispatch_lookup = phase_q == Free && i_work_valid && !i_work_error;
  assign o_lookup_pending = phase_q == Lookup && !lookup_sent_q;
  assign o_lookup_valid = run && (o_lookup_pending || dispatch_lookup);
  assign o_lookup_addr = phase_q == Free ? work_in.addr : request_q.addr;
  assign o_addr = request_q.addr;
  assign o_tid = tid_q;
  assign o_opcode = request_q.opcode;
  assign o_maintenance = request_q.maintenance;
  assign o_non_alloc = request_q.non_alloc;
  assign o_way = way_q;
  assign o_take_spec = deciding && i_decision_valid && i_decision_resident && needs_data &&
      i_decision_spec;
  assign o_read_offer = phase_q == Service && !read_sent_q;
  assign o_read_valid = run && o_read_offer;
  assign o_p_valid = run && phase_q == Service && probe_phase_q == ProbeOffer;
  assign o_p = probe_q;
  // Keep each byte comparison parallel to the other address groups.
  for (genvar chunk = 0; chunk < ProbeAddrGroups; chunk++) begin : gen_probe_addr_equal
    localparam int unsigned Bits  = ADDR_WIDTH - 8 * chunk < 8 ? ADDR_WIDTH - 8 * chunk : 8;
    // Compare at most three bits per group before combining the byte.
    localparam int unsigned Parts = (Bits + 2) / 3;
    (* keep = "true" *) wire [Parts-1:0] same;
    for (genvar part = 0; part < Parts; part++) begin : gen_part
      localparam int unsigned Low   = 8 * chunk + 3 * part;
      localparam int unsigned Width = Bits - 3 * part < 3 ? Bits - 3 * part : 3;
      assign same[part] = reply.addr[Low+:Width] == probe_q.addr[Low+:Width];
    end
    assign probe_addr_equal[chunk] = &same;
  end
  // Match the ID from the held probe in parallel with the opcode. The
  // probe holds the service ID from the tag decision through any ack.
  (* keep = "true" *) wire [1:0] probe_tid_equal;
  assign probe_tid_equal[0] = reply.tid[2:0] == probe_q.tid[2:0];
  assign probe_tid_equal[1] = reply.tid[5:3] == probe_q.tid[5:3];
  (* keep = "true" *) wire probe_identity_matches;
  assign probe_identity_matches = (&probe_tid_equal) &&
      reply.epoch == probe_q.epoch && reply.hart == 0 &&
      (probe_q.opcode == coherence_pkg::CheckSC ? reply.opcode == coherence_pkg::CheckAck :
       reply.opcode == coherence_pkg::ProbeAck || reply.opcode == coherence_pkg::ProbeData);
`ifdef FROST_XILINX_PRIMS
  if (ProbeAddrGroups <= 5) begin : gen_probe_match_bounded
    wire [4:0] address_groups = {{(5 - ProbeAddrGroups) {1'b1}}, probe_addr_equal};
    // Apply the late address groups after the independent packet identity.
    (* dont_touch = "true" *)
    LUT6 #(
        .INIT(64'h8000000000000000)
    ) u_probe_matches (
        .I0(probe_identity_matches),
        .I1(address_groups[0]),
        .I2(address_groups[1]),
        .I3(address_groups[2]),
        .I4(address_groups[3]),
        .I5(address_groups[4]),
        .O (probe_matches)
    );
  end else begin : gen_probe_match_wide
    assign probe_matches = probe_identity_matches && (&probe_addr_equal);
  end
`else
  assign probe_matches = probe_identity_matches && (&probe_addr_equal);
`endif
  assign o_r_ready  = run && phase_q == Service && probe_phase_q == ProbeWait && probe_matches;
  assign reply_fire = i_r_valid && o_r_ready;
  // Qualify the transfer while the address and ID compare. A private
  // select for each doubleword places the sector decision at its writes.
  wire image_offer = run && phase_q == Service && probe_phase_q == ProbeWait &&
      i_r_valid && reply.data_valid;
`ifdef FROST_XILINX_PRIMS
  (* keep = "true" *)
`endif
  wire [LINE_BYTES/8-1:0] image_reply;
  for (genvar word = 0; word < LINE_BYTES / 8; word++) begin : gen_image_reply
    wire sector_match = upper == (word >= 4);
`ifdef FROST_XILINX_PRIMS
    (* dont_touch = "true" *)
    LUT3 #(
        .INIT(8'h80)
    ) reply_select (
        .I0(image_offer),
        .I1(probe_matches),
        .I2(sector_match),
        .O (image_reply[word])
    );
`else
    assign image_reply[word] = image_offer && probe_matches && sector_match;
`endif
  end
  assign reply_fatal = reply_fire && reply.error &&
      (reply.data_valid || reply.absorbed || reply.state == coherence_pkg::Modified ||
       state_q == coherence_pkg::Modified || coherence_pkg::is_getm(
      request_q.opcode
  ));
  assign data_complete = read_done_q || i_data_valid;
  assign probe_complete = probe_phase_q == ProbeDone ||
      (probe_phase_q == ProbeAck && i_wa_ready) ||
      (reply_fire && (reply.error || (!reply.absorbed &&
       (probe_q.opcode != coherence_pkg::CheckSC || !reply.sc_valid))));
  assign service_error = error_q || (reply_fire && reply.error);
  assign service_dirty = dirty_q || (reply_fire && reply.data_valid);
  assign service_complete = phase_q == Service && data_complete && probe_complete && !reply_fatal;
  // A DMA write merges its bytes into its sector on its service's completing
  // edge (service_complete with DMAWrite and no error). A write-ack
  // handshake in ProbeAck (i_wa_ready), the completion's latest input, can
  // complete the service. Prepare a byte mask for that phase in parallel
  // with the mask for service without an ack. Gate only the ack mask
  // with i_wa_ready, at the final selection.
  logic dma_merge_ack, dma_merge_no_wa;
  (* keep = "true" *) logic [LINE_BYTES-1:0] merge_bytes_ack;
  logic [LINE_BYTES-1:0] merge_bytes_no_wa;
  logic [LINE_BYTES-1:0] merge_bytes;
  // Only ProbeWait accepts replies. Every fatal reply sets reply.error.
  // Check for a successful completion in parallel with the address and
  // transaction ID comparisons. ProbeDone and ProbeAck need no reply.
  wire dma_merge_ready = request_q.opcode == coherence_pkg::DMAWrite && !error_q &&
      phase_q == Service && data_complete;
  (* keep = "true" *) wire merge_on_reply;
  assign merge_on_reply = run && probe_phase_q == ProbeWait && i_r_valid && !reply.error &&
      !reply.absorbed && (probe_q.opcode != coherence_pkg::CheckSC || !reply.sc_valid);
  wire merge_without_ack = probe_phase_q == ProbeDone || (merge_on_reply && probe_matches);
  assign dma_merge_no_wa = dma_merge_ready && merge_without_ack;
  assign dma_merge_ack   = dma_merge_ready && probe_phase_q == ProbeAck;
  for (genvar line_byte = 0; line_byte < LINE_BYTES; line_byte++) begin : gen_merge_bytes
    // The request's byte enable for this byte of the line, in its sector.
    wire enable = request_q.mask[line_byte%32] &&
        (LINE_BYTES != 64 || ((line_byte >= 32) == upper));
    assign merge_bytes_ack[line_byte]   = dma_merge_ack && enable;
    assign merge_bytes_no_wa[line_byte] = dma_merge_no_wa && enable;
  end
  assign merge_bytes = merge_bytes_no_wa | ({LINE_BYTES{i_wa_ready}} & merge_bytes_ack);
  assign o_wa_valid  = run && phase_q == Service && probe_phase_q == ProbeAck;
  // Only a matching, absorbed reply can enter ProbeAck. Its address and
  // transaction ID match the held probe and its hart is zero. The probe
  // keeps those fields until the acknowledgement is accepted.
  // Only the put slot and epoch in ack_q need separate registers.
  always_comb begin
    ack_q = '0;
    {ack_q.put_id, ack_q.epoch} = ack_put_q;
    ack_q.addr = probe_q.addr;
    ack_q.absorbed = 1'b1;
    ack_q.tid = probe_q.tid;
  end
  assign o_wa = ack_q;
  assign o_update_valid = run && phase_q == Update;
  assign o_update_data = image_q;
  assign o_update_mask = LINE_BYTES'(dirty_q ? 32'hffff_ffff : request_q.mask) << (upper ? 32 : 0);
  assign early_result = phase_q == Service && quick_q && i_data_valid;
  assign o_result_valid = run && ((phase_q == Result && !result_taken_q) || early_result);
  assign o_result = result;
  assign o_image = image_q[(upper ? 256 : 0)+:256];
  assign o_fatal = phase_q == Fatal;
  always_comb begin
    result = '0;
    result.q = request_q.q;
    result.addr = request_q.addr;
    result.tid = tid_q;
    result.error = error_q;
    result.opcode = coherence_pkg::GrantData;
    // An engine offers in Service only with an early result, so the phase
    // alone selects the arriving sector, and the data valid reaches only
    // the offer.
    result.data = phase_q == Service ? i_data[(upper ? 256 : 0)+:256] : o_image;
    `FROST_COH_RVY_ONLY(result.ctag = phase_q == Service ?
                       i_data_ctag[(upper ? 2 : 0)+:2] : o_image_ctag;)
    case (request_q.opcode)
      coherence_pkg::GetS, coherence_pkg::LoadReserved: result.opcode = coherence_pkg::GrantS;
      coherence_pkg::GetM, coherence_pkg::Atomic: result.opcode = coherence_pkg::GrantM;
      // A GetMZero that reaches an engine found its line resident. With
      // 64-byte lines it holds both sectors, so its grant gives the requester
      // the upper sector as well.
      coherence_pkg::GetMZero:
      result.opcode = LINE_BYTES == 64 ? coherence_pkg::GrantMZero : coherence_pkg::GrantM;
      coherence_pkg::StoreConditional:
      result.opcode = failed_q ? coherence_pkg::GrantFail : coherence_pkg::GrantM;
      coherence_pkg::DMAWrite, coherence_pkg::Prefetch: begin
        result.opcode = coherence_pkg::GrantAck;
        result.data   = '0;
        `FROST_COH_RVY_ONLY(result.ctag = '0;)
      end
      default: begin
      end
    endcase
  end
  // Keep the next state of read_sent_q without a row-read acceptance in one
  // node so i_read_ready enters in one LUT.
  (* keep = "true" *) logic read_sent_hold;
  assign read_sent_hold =
      (run && deciding && i_decision_valid && i_decision_resident) ?
      (!needs_data || i_decision_spec) :
      (run && deciding && i_decision_valid && !i_decision_resident && prefetch) ? 1'b1 :
      (run && i_work_valid) ? 1'b0 : read_sent_q;
  always_ff @(posedge i_clk) begin
    if (i_rst) read_sent_q <= 1'b0;
    else read_sent_q <= read_sent_hold || (o_read_valid && i_read_ready);
  end
  // Dispatch targets a free engine. Only a servicing DMA write reads
  // the data, so the free engine can sample it alongside arbitration.
  // Its final free edge takes the same packet as the control fields.
  always_ff @(posedge i_clk) begin
    if (i_rst) write_free_q <= 1'b1;
    else if (run)
      write_free_q <= (write_free_q && !i_work_valid) ||
          (deciding && i_decision_valid && !i_decision_resident && !prefetch) ||
          (phase_q == Result && result_taken_q);
  end
  coh_d_t request_next;
  always_comb begin
    request_next = run && i_work_valid ? work_in : request_q;
    request_next.wdata = write_free_q ? work_in.wdata : request_q.wdata;
  end
  always_ff @(posedge i_clk) begin
    request_q <= i_rst ? '0 : request_next;
    request_q.wdata <= request_next.wdata;
  end
  always_ff @(posedge i_clk) begin
    if (i_rst) begin
      phase_q <= Free;
      probe_phase_q <= ProbeDone;
      probe_q <= '0;
      ack_put_q <= '0;
      tid_q <= '0;
      way_q <= '0;
      state_q <= '0;
      read_done_q <= 1'b0;
      dirty_q <= 1'b0;
      failed_q <= 1'b0;
      error_q <= 1'b0;
      lookup_sent_q <= 1'b0;
      absent_q <= 1'b0;
    end else if (run) begin
      if (i_work_valid) begin
        tid_q <= i_tid;
        error_q <= i_work_error;
        failed_q <= 1'b0;
        dirty_q <= 1'b0;
        read_done_q <= 1'b0;
        lookup_sent_q <= 1'b0;
        absent_q <= 1'b0;
        phase_q <= i_work_error ? Result : Lookup;
      end
      if (o_lookup_valid && i_lookup_ready) lookup_sent_q <= 1'b1;
      if (deciding && i_decision_valid) begin
        if (!i_decision_resident && prefetch) begin
          // A prefetch looks its line up once. Whether or not the decision
          // allocated a fill, it completes with GrantAck.
          read_done_q <= 1'b1;
          probe_phase_q <= ProbeDone;
          absent_q <= 1'b1;
          phase_q <= Result;
        end else if (!i_decision_resident) phase_q <= Free;
        else begin
          way_q <= i_decision_way;
          state_q <= i_decision_state;
          read_done_q <= !needs_data;
          probe_phase_q <= needs_probe ? ProbeOffer : ProbeDone;
          probe_q <= '0;
          probe_q.tid <= tid_q;
          probe_q.addr <= request_q.addr;
          probe_q.requester <= request_q.q.src;
          probe_q.check_q <= request_q.q;
          probe_q.offset <= request_q.offset;
          probe_q.size <= request_q.size;
          probe_q.opcode <= request_q.opcode == coherence_pkg::StoreConditional ?
              coherence_pkg::CheckSC : request_q.opcode == coherence_pkg::DMAWrite ?
              coherence_pkg::ProbeInvalidate : snapshot_read ?
              coherence_pkg::ProbeSnapshot : coherence_pkg::ProbeRead;
          probe_q.reason <= request_q.opcode == coherence_pkg::StoreConditional ?
              coherence_pkg::Check : request_q.opcode == coherence_pkg::DMAWrite ?
              coherence_pkg::Write : coherence_pkg::Read;
          phase_q <= Service;
        end
      end
      if (i_data_valid) begin
        read_done_q <= 1'b1;
        for (int sector = 0; sector < LINE_BYTES / 32; sector++)
        if (!dirty_q || (sector != int'(upper)))
          image_q[sector*256+:256] <= i_data[sector*256+:256];
      end
      if (o_p_valid && i_p_ready) probe_phase_q <= ProbeWait;
      // A dirty reply overrides a simultaneous row read. The completing
      // DMA write below has final priority on its masked bytes.
      for (int word = 0; word < LINE_BYTES / 8; word++)
      if (image_reply[word]) image_q[64*word+:64] <= reply.data[64*(word%4)+:64];
      if (i_r_valid && o_r_ready) begin
        if (reply.data_valid) dirty_q <= 1'b1;
        if (reply.error) begin
          if (reply.data_valid || reply.absorbed || reply.state == coherence_pkg::Modified ||
              state_q == coherence_pkg::Modified || coherence_pkg::is_getm(
                  request_q.opcode
              ))
            phase_q <= Fatal;
          else begin
            error_q <= 1'b1;
            probe_phase_q <= ProbeDone;
          end
        end else begin
          if (probe_q.opcode == coherence_pkg::CheckSC) begin
            failed_q <= !reply.sc_valid;
            probe_phase_q <= reply.sc_valid ? ProbeOffer : ProbeDone;
            probe_q.opcode <= coherence_pkg::ProbeRead;
            probe_q.reason <= coherence_pkg::Read;
          end else probe_phase_q <= ProbeDone;
          if (reply.absorbed) begin
            ack_put_q <= {reply.put_id, reply.put_epoch};
            probe_phase_q <= ProbeAck;
          end
        end
      end
      if (o_wa_valid && i_wa_ready) probe_phase_q <= ProbeDone;
      for (int line_byte = 0; line_byte < int'(LINE_BYTES); line_byte++)
      if (merge_bytes[line_byte]) image_q[8*line_byte+:8] <= request_q.wdata[8*(line_byte%32)+:8];
      if (service_complete)
        phase_q <= !service_error &&
            (service_dirty || request_q.opcode == coherence_pkg::DMAWrite) ? Update : Result;
      if (o_update_valid && i_update_ready) phase_q <= UpdateWait;
      if (phase_q == UpdateWait && i_updated) phase_q <= Result;
      // An early result accepted in its offer cycle enters Result through
      // service_complete above, and leaves it here a cycle later, as a
      // result accepted from Result does.
      if (phase_q == Result && result_taken_q) begin
        absent_q <= 1'b0;
        phase_q  <= Free;
      end
    end
  end
  always_ff @(posedge i_clk) begin
    if (i_rst) result_taken_q <= 1'b0;
    else if (run) result_taken_q <= o_result_valid && i_result_ready;
  end
  // RVY capability tags of the image, one per 16-byte granule, following
  // the bytes: a row read loads them under the same guard, a probe reply's
  // data replaces its sector's, and a DMAWrite takes the M4 rule (a wholly
  // written granule takes the request's write tag, any other written granule
  // takes 0, an unwritten granule keeps its tag).
  if (RVY) begin : gen_ctag
    logic [Granules-1:0] image_ctag_q, ctag_next;
    logic [1:0] request_wtag, dma_wtag, dma_merged, ctag_next_before_dma;
    assign request_wtag = `FROST_COH_CTAG_OF(request_q);
    if (!coherence_pkg::Rvy) begin : gen_rvy_mismatch
      initial $fatal(1, "coherence_home_engine: RVY needs FROST_RVY=1");
    end
    for (genvar g = 0; g < 2; g++) begin : gen_dma_wtag
      assign dma_wtag[g] = request_wtag[g] && &request_q.mask[16*g+:16];
    end
    cache_tag_merge #(
        .LINE_BYTES(32)
    ) dma_merge (
        .i_old(ctag_next_before_dma),
        .i_wtag(dma_wtag),
        .i_wstrb(request_q.mask),
        .o_touched(),
        .o_merged(dma_merged)
    );
    always_comb begin
      ctag_next = image_ctag_q;
      if (i_data_valid)
        for (int sector = 0; sector < LINE_BYTES / 32; sector++)
        if (!dirty_q || (sector != int'(upper))) ctag_next[2*sector+:2] = i_data_ctag[2*sector+:2];
      if (reply_fire && reply.data_valid) ctag_next[(upper ? 2 : 0)+:2] = `FROST_COH_CTAG_OF(reply);
      ctag_next_before_dma = ctag_next[(upper ? 2 : 0)+:2];
      if (service_complete && request_q.opcode == coherence_pkg::DMAWrite && !service_error)
        ctag_next[(upper ? 2 : 0)+:2] = dma_merged;
    end
    always_ff @(posedge i_clk) if (!i_rst && run) image_ctag_q <= ctag_next;
    assign o_update_ctag = image_ctag_q;
    assign o_image_ctag  = image_ctag_q[(upper ? 2 : 0)+:2];
`ifndef SYNTHESIS
    // M4: a DMAWrite leaves no tag set on a granule it does not wholly write
    // in that access, and a wholly written granule takes the write's tag.
    wire f_dma_merge = sim_reset_seen_q && !i_rst && run && service_complete &&
        request_q.opcode == coherence_pkg::DMAWrite && !service_error;
    // The two granules of the sector are written out by hand: Yosys names a
    // labelled assertion by its label alone, so a label inside a generate loop
    // would repeat in every iteration.
    wire [1:0] f_partial, f_whole;
    assign f_partial[0] = |request_q.mask[0+:16] && !(&request_q.mask[0+:16]);
    assign f_partial[1] = |request_q.mask[16+:16] && !(&request_q.mask[16+:16]);
    assign f_whole[0]   = &request_q.mask[0+:16];
    assign f_whole[1]   = &request_q.mask[16+:16];
    wire [1:0] f_sector_ctag = ctag_next[(upper ? 2 : 0)+:2];
    always_ff @(posedge i_clk) begin
`ifdef F_CTAG_MUTANT
      // The mutant task swaps in a merge that honours only a granule's
      // first strobe; this covers the violation it allows.
      if (f_dma_merge && f_partial[0]) c_dma_partial_tagged_g0 : cover (f_sector_ctag[0]);
      if (f_dma_merge && f_partial[1]) c_dma_partial_tagged_g1 : cover (f_sector_ctag[1]);
`else
      if (f_dma_merge && f_partial[0]) p_dma_partial_untagged_g0 : assert (!f_sector_ctag[0]);
      if (f_dma_merge && f_partial[1]) p_dma_partial_untagged_g1 : assert (!f_sector_ctag[1]);
      if (f_dma_merge && f_whole[0])
        p_dma_whole_takes_tag_g0 : assert (f_sector_ctag[0] == request_wtag[0]);
      if (f_dma_merge && f_whole[1])
        p_dma_whole_takes_tag_g1 : assert (f_sector_ctag[1] == request_wtag[1]);
      if (f_dma_merge && f_whole[0]) c_dma_whole_tagged_g0 : cover (f_sector_ctag[0]);
      if (f_dma_merge && f_whole[1]) c_dma_whole_tagged_g1 : cover (f_sector_ctag[1]);
`endif
    end
`endif
  end else begin : gen_no_ctag
    assign o_update_ctag = '0;
    assign o_image_ctag  = '0;
  end
  // A resident decision sets quick_q for a service without a probe; new work
  // clears it.
  always_ff @(posedge i_clk) begin
    if (i_rst) quick_q <= 1'b0;
    else if (run) begin
      if (i_work_valid) quick_q <= 1'b0;
      if (deciding && i_decision_valid && i_decision_resident)
        quick_q <= needs_data && !needs_probe;
    end
  end
`ifdef COH_MAINT_OWNED
  // A quick service has no probe, so it is clean and error-free (for the
  // ownership tasks, which read the engine with SYNTHESIS defined).
  always_ff @(posedge i_clk)
    if (!i_rst && quick_q)
      p_maint_owned_home_quick :
      assert (!needs_probe && needs_data && probe_phase_q == ProbeDone && !dirty_q && !error_q);
`endif
`ifndef SYNTHESIS
  always_ff @(posedge i_clk)
    if (sim_reset_seen_q && !i_rst) begin
`ifndef COHERENCE_HOME_CONTROL
      // Check this local invariant in simulation and the engine proof.
      assert (write_free_q == o_idle);
`endif
      assert (!read_done_q || read_sent_q);
      // A quick service has no probe, so it is clean and error-free.
      if (quick_q && phase_q == Service)
        assert (probe_phase_q == ProbeDone && !dirty_q && !error_q && needs_data &&
            request_q.opcode != coherence_pkg::DMAWrite);
      if (phase_q == Update || phase_q == UpdateWait)
        assert (read_done_q && probe_phase_q == ProbeDone);
      if (i_work_valid) assert (o_idle);
      if (i_decision_valid) assert (deciding);
      if (i_data_valid)
        assert ((phase_q == Service || phase_q == Fatal) && read_sent_q && !read_done_q);
      if (i_updated) assert (phase_q == UpdateWait);
      if (o_r_ready) assert (probe_matches);
`ifndef FORMAL
      for (int word = 0; word < LINE_BYTES / 8; word++)
      assert (image_reply[word] == (reply_fire && reply.data_valid && (upper == (word >= 4))));
`endif
      if (phase_q == Service) begin
        // The held probe keeps the service ID that replies are matched with.
        p_snapshot_request :
        assert (probe_q.tid == tid_q &&
            (probe_q.opcode == coherence_pkg::ProbeSnapshot) ==
            (request_q.opcode == coherence_pkg::ReadOnceIF ||
             request_q.opcode == coherence_pkg::ReadOncePTW ||
             request_q.opcode == coherence_pkg::DMARead));
      end
      if (phase_q == Lookup) assert (!read_sent_q && !read_done_q && !dirty_q && !error_q);
      if (phase_q == Update || phase_q == UpdateWait || phase_q == Result)
        if (!error_q) assert (read_done_q && probe_phase_q == ProbeDone);
      // A prefetch reads, probes and updates nothing: from its decision its
      // read and probe are done, and it never updates or turns fatal.
      if (prefetch && (phase_q == Service || phase_q == Result))
        assert (read_sent_q && read_done_q && !dirty_q && probe_phase_q == ProbeDone);
      if (prefetch) assert (phase_q != Update && phase_q != UpdateWait && phase_q != Fatal);
      if (absent_q) assert (phase_q == Result && prefetch);
      // An accepted result leaves its engine in Result for one cycle, offering
      // nothing.
      if (result_taken_q) assert (phase_q == Result && !o_result_valid);
    end
`endif
`ifdef FORMAL
`ifndef COHERENCE_HOME_CONTROL
  logic f_past_valid = 1'b0;
  (* anyconst *) logic [4:0] f_byte;
  logic [7:0] f_baseline_q, f_dirty_value_q;
  logic f_baseline_valid_q, f_dirty_valid_q, f_updated_q;
  wire [7:0] f_write_byte = request_q.wdata[8*f_byte+:8];
  wire f_write_mask = request_q.mask[f_byte];
  wire [7:0] f_image_byte = o_image[8*f_byte+:8];
  wire [7:0] f_data_byte = i_data[(upper ? 256 : 0)+8*f_byte+:8];
  wire [7:0] f_reply_byte = reply.data[8*f_byte+:8];
  always_ff @(posedge i_clk) begin
    f_past_valid <= 1'b1;
    if (!f_past_valid) assume (i_rst);
    if (i_work_valid) assume (o_idle && run);
    // The home never wakes a prefetch, so its work carries no error.
    if (i_work_valid && work_in.opcode == coherence_pkg::Prefetch) assume (!i_work_error);
    if (i_decision_valid) begin
      assume (deciding && run);
      assume (int'(i_decision_way) < WAYS);
    end
    if (i_data_valid)
      assume ((phase_q == Service || phase_q == Fatal) &&
          needs_data && read_sent_q && !read_done_q);
    if (i_updated) assume (phase_q == UpdateWait);
    if (i_r_valid && o_r_ready && probe_q.opcode == coherence_pkg::CheckSC)
      assume (!reply.data_valid && !reply.absorbed);
    if (f_past_valid && !$past(i_rst) && $past(i_stop)) assume (i_stop || i_rst);
    if (i_rst || i_work_valid) begin
      f_baseline_valid_q <= 1'b0;
      f_dirty_valid_q <= 1'b0;
      f_updated_q <= 1'b0;
    end else if (run) begin
      if (i_updated) f_updated_q <= 1'b1;
      if (o_result_valid && !error_q && f_dirty_valid_q) p_dirty_persisted : assert (f_updated_q);
      if (i_data_valid) begin
        f_baseline_q <= f_data_byte;
        f_baseline_valid_q <= 1'b1;
      end
      if (i_r_valid && o_r_ready && reply.data_valid) begin
        f_dirty_value_q <= f_reply_byte;
        f_dirty_valid_q <= 1'b1;
      end
      if (phase_q == Lookup) begin
        assert (!read_sent_q && !read_done_q && !dirty_q);
        assert (!f_baseline_valid_q && !f_dirty_valid_q);
      end
      if (phase_q == Service || phase_q == Fatal) begin
        assert (dirty_q == f_dirty_valid_q);
        if (needs_data && read_done_q) assert (f_baseline_valid_q);
        if (f_dirty_valid_q)
          assert (f_image_byte == f_dirty_value_q);
          else if (f_baseline_valid_q) assert (f_image_byte == f_baseline_q);
      end
      if (phase_q == Update || phase_q == UpdateWait || phase_q == Result) begin
        if (!error_q && needs_data) assert (f_baseline_valid_q);
        if (!error_q && request_q.opcode == coherence_pkg::DMAWrite && f_write_mask)
          assert (f_image_byte == f_write_byte);
          else if (!error_q && f_dirty_valid_q)
            assert (f_image_byte == f_dirty_value_q);
            else if (!error_q && f_baseline_valid_q) assert (f_image_byte == f_baseline_q);
      end
      if (phase_q == Update || phase_q == UpdateWait || phase_q == Result)
        if (!error_q) assert (read_done_q && probe_phase_q == ProbeDone);
      if (phase_q == Result) assert (probe_phase_q == ProbeDone || error_q);
      if (o_update_valid)
        assert (!error_q && (dirty_q || request_q.opcode == coherence_pkg::DMAWrite));
    end
    if (f_past_valid && !i_rst && !$past(i_rst) && run) begin
      if ($past(o_p_valid && !i_p_ready)) assert (o_p_valid && o_p == $past(o_p));
      if ($past(o_wa_valid && !i_wa_ready)) assert (o_wa_valid && o_wa == $past(o_wa));
      if ($past(o_result_valid && !i_result_ready))
        assert (o_result_valid && o_result == $past(o_result));
      if ($past(o_update_valid && !i_update_ready)) begin
        assert (o_update_valid);
        assert ({o_update_data, o_update_mask} == $past({o_update_data, o_update_mask}));
      end
      cover (i_r_valid && o_r_ready && reply.data_valid && i_data_valid);
      if (reply_fire && probe_q.opcode == coherence_pkg::ProbeSnapshot &&
          !reply.error && reply.state == coherence_pkg::Modified) begin
        c_snapshot_data_first : cover (reply.data_valid && !data_complete);
        c_snapshot_data_together : cover (reply.data_valid && i_data_valid);
        c_snapshot_data_last : cover (reply.data_valid && read_done_q);
        c_snapshot_current : cover (!reply.data_valid && !reply.absorbed);
      end
      c_snapshot_absorbed :
      cover (reply_fire && probe_q.opcode == coherence_pkg::ProbeSnapshot &&
          reply.absorbed && reply.data_valid && !reply.error);
      cover (o_result_valid && failed_q);
      cover (o_result_valid && i_result_ready && absent_q);
      cover (o_result_valid && f_dirty_valid_q && request_q.opcode == coherence_pkg::DMAWrite);
    end
  end
`endif
`endif
`ifdef COH_MAINT_OWNED
  always_ff @(posedge i_clk)
    if (!i_rst) begin
      p_maint_owned_home_phase : assert (phase_q <= Fatal && probe_phase_q <= ProbeAck);
      p_maint_owned_home_done : assert (!read_done_q || read_sent_q);
      if (phase_q == Lookup)
        p_maint_owned_home_lookup : assert (!read_sent_q && !read_done_q && !dirty_q && !error_q);
      if (phase_q == Update || phase_q == UpdateWait || phase_q == Result)
        if (!error_q)
          p_maint_owned_home_image_live : assert (read_done_q && probe_phase_q == ProbeDone);
      p_maint_owned_home_read_owner :
      assert ((!i_read_ready) == ((phase_q == Service ||
          phase_q == Fatal) &&
          read_sent_q &&
          !read_done_q));
      p_maint_owned_home_update_owner : assert ((!i_update_ready) == (phase_q == UpdateWait));
      if (i_decision_valid) p_maint_owned_home_decision : assert (deciding);
      if (phase_q != Free) begin
        p_maint_owned_home_type :
        assert (request_q.opcode == (request_q.q[8:7] == 2 ?
            coherence_pkg::DMARead :
            request_q.q[6:5] == 2 ?
            coherence_pkg::ReadOncePTW :
            request_q.q[6:5] == 1 ?
            coherence_pkg::ReadOnceIF :
            coherence_pkg::GetM));
        if (error_q)
          p_maint_owned_home_initial_error :
          assert (phase_q == Result && !read_sent_q && !read_done_q && !dirty_q);
        p_maint_owned_home_opcode :
        assert (request_q.opcode == coherence_pkg::GetM ||
            request_q.opcode == coherence_pkg::ReadOnceIF ||
            request_q.opcode == coherence_pkg::ReadOncePTW ||
            request_q.opcode == coherence_pkg::DMARead);
        if (request_q.opcode != coherence_pkg::ReadOncePTW)
          p_maint_owned_home_error : assert (!error_q);
      end
      if (read_done_q || dirty_q)
        p_maint_owned_image_shape :
        assert ((image_q & {LINE_BYTES/8{64'hfffffffffffff8df}}) == {LINE_BYTES/8{64'h200000cf}});
    end
`endif
`ifdef COH_MAINT_OWNED
  assign o_maint_state = {
    phase_q == Lookup,
    probe_phase_q == ProbeDone,
    dirty_q,
    read_done_q,
    phase_q == Service && probe_phase_q == ProbeWait
  };
  always_ff @(posedge i_clk)
    if (!i_rst && phase_q != Free && request_q.opcode == coherence_pkg::GetM)
      p_maint_ledger_getm_clean : assert (!dirty_q);
  always_ff @(posedge i_clk)
    if (!i_rst) begin
      if (phase_q == Service ||
          phase_q == Update ||
          phase_q == UpdateWait ||
          (phase_q == Result &&
          !error_q))
        p_maint_ledger_probe_address :
        assert (probe_q.addr == request_q.addr && probe_q.tid == tid_q);
      if (phase_q == Service && probe_phase_q == ProbeAck) begin
        p_maint_ledger_ack_dirty : assert (dirty_q);
        p_maint_ledger_ack_address :
        assert (ack_q.addr == request_q.addr && request_q.addr == 32'h80000000);
      end
      if (phase_q == Service && request_q.opcode == coherence_pkg::GetM)
        p_maint_ledger_no_probe : assert (probe_phase_q == ProbeDone);
      if (phase_q == Update || phase_q == UpdateWait)
        p_maint_ledger_update_dirty : assert (dirty_q);
    end
`endif
`ifdef COH_MAINT_OWNED
  always_ff @(posedge i_clk)
    if (!i_rst && phase_q == Service && (probe_phase_q == ProbeOffer || probe_phase_q == ProbeWait))
      p_maint_seq_probe_clean : assert (!dirty_q);
`endif
`ifdef COH_MAINT_OWNED
  always_ff @(posedge i_clk)
    if (!i_rst) begin
      if (dirty_q) p_maint_if_dirty_base : assert (request_q.addr == 32'h80000000);
      if (read_done_q && request_q.addr[5])
        p_maint_if_upper_image : assert (image_q == {LINE_BYTES / 8{64'h200004cf}});
    end
`endif
`ifdef COH_MAINT_OWNED
  always_ff @(posedge i_clk) if (!i_rst) p_maint_seq_home_nonfatal : assert (phase_q != Fatal);
`endif
`ifdef COH_MAINT_OWNED
  always_ff @(posedge i_clk)
    if (!i_rst && (read_done_q || dirty_q))
      p_maint_ppn_image :
      assert ((image_q & {LINE_BYTES/8{64'hfffffffffffffcdf}}) == {LINE_BYTES/8{request_q.addr[5] ?
          64'h200004cf : 64'h200000cf}});
`endif
endmodule
