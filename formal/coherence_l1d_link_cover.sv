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
module coherence_l1d_link_cover #(
    parameter int COVER_PROFILE = -1,
    parameter int LINK_STAGES   = 3
) (
    input i_clk,
    input [3:0] i_case
);

  wire [3:0] selected_case = COVER_PROFILE < 0 ? i_case : 4'(COVER_PROFILE);
  localparam int AddrWidth = 32, AddrBits = 32;
  `FROST_COHERENCE_TYPES(32)
  logic past_q = 0;
  wire  rst = !past_q;
  always_ff @(posedge i_clk) past_q <= 1;
  wire hart_active = dut.hart_active;
  wire atomic_q = dut.hart.atomic_q;
  wire atomic_local_q = dut.hart.atomic_local_q;
  wire atomic_sc_q = dut.hart.atomic_sc_q;
  wire atomic_granted_q = dut.hart.atomic_granted_q;
  wire atomic_written_q = dut.hart.atomic_written_q;
  wire atomic_write_q = dut.hart.atomic_write_q;
  wire sc_committed_q = dut.hart.sc_committed_q;
  wire amo_waiting = dut.hart.amo_waiting;
  wire [31:0] atomic_addr_q = dut.hart.atomic_addr_q;
  wire [2:0] atomic_size_q = dut.hart.atomic_size_q;
  wire [1:0] atomic_tag_q = dut.hart.atomic_tag_q;
  wire o_store_ready = dut.hart.o_store_ready;
  wire o_sc_ready = dut.hart.o_sc_ready;
  wire o_pending_store = dut.hart.o_pending_store;
  wire o_atomic_live = dut.hart.o_atomic_live;
  logic store_credit_q;
  typedef enum logic [2:0] {
    DmaIdle,
    DmaDemand,
    DmaWaitG,
    DmaHoldC,
    DmaSendC,
    DmaWaitU
  } dma_phase_t;
  wire  [2:0] dma_phase_q = dut.dma_phase_q;
  logic [3:0] prefix_step_q;
  logic prefix_full_q, prefix_done_q;
  wire prefix_store = !rst && prefix_step_q == 0 && store_credit_q;
  wire prefix_read = !rst && prefix_step_q > 0 && prefix_step_q < 8;
  always_ff @(posedge i_clk) begin
    if (rst) begin
      prefix_step_q <= selected_case == 4'd7 ? 0 : 8;
      prefix_full_q <= selected_case != 4'd7;
      prefix_done_q <= selected_case != 4'd7;
    end else begin
      if (prefix_store || prefix_read) prefix_step_q <= prefix_step_q + 1'b1;
      if (&dut.hart.live) prefix_full_q <= 1;
      if (prefix_full_q && !(|dut.hart.live) && !(|dut.hart.rd_valid_q) &&
          !(|dut.hart.wb_live) && !dut.hart.pending_q && dut.hart.phase_q==0)
        prefix_done_q <= 1;
    end
  end
  logic [AddrBits-1:0] c_cpu_addr, c_sc_addr, c_res_addr;
  logic c_store_req, c_atomic_write_req, c_sc_req, c_sc_commit_req, c_res_valid;
  logic [7:0] c_store_mask, c_atomic_write_mask;
  logic c_atomic_protected_extra;
  logic [2:0] c_sc_size, c_res_size;
  logic c_sc_result_ready, c_cut_admit_ready, c_cut_admit_clean, c_cut_inval_done;
  logic c_dma_req, c_dma_write, c_dma_g_ready, c_dma_c_valid, c_dma_u_ready;
  logic [AddrBits-1:5] c_dma_sector;
  logic c_mem_req_ready, c_mem_resp_valid, c_mem_resp_write;
  logic sc_fire, ordinary_store_ok, dma_g_hit;
  logic c_mem_resp_error;

  // Primary-input schedules use public handshakes and adjust DMA completion
  // release to the selected link depth. Additional profiles exercise AMO
  // serialization and grants received by all eight request endpoints.
  logic [3:0] cover_case_q;
  logic [3:0] cover_step_q;
  logic [5:0] cover_wait_q;
  wire cover_idle = store_credit_q && o_sc_ready && !o_pending_store && !o_atomic_live;
  wire [5:0] dma_overlap = 6'd10 + 6'(LINK_STAGES);
  wire [5:0] case1_rel = 6'(LINK_STAGES);
  wire [5:0] case3_rel = 6'd18 + 6'(5 * LINK_STAGES);

  always_ff @(posedge i_clk) begin
    if (rst) begin
      cover_case_q <= selected_case;
      cover_step_q <= 4'd0;
      cover_wait_q <= 6'd0;
    end else if (prefix_done_q) begin
      case (cover_case_q)
        3'd0: begin
          case (cover_step_q)
            4'd0: if (sc_fire) cover_step_q <= 4'd1;
            4'd1: if (cover_idle) cover_step_q <= 4'd2;
            4'd2: if (sc_fire) cover_step_q <= 4'd3;
            default: ;
          endcase
        end
        3'd1, 3'd2, 3'd3: begin
          case (cover_step_q)
            4'd0:
            if (ordinary_store_ok) begin
              cover_step_q <= 4'd1;
              cover_wait_q <= 6'd0;
            end
            4'd1: begin
              if (dma_phase_q == DmaHoldC && cover_idle) cover_step_q <= 4'd2;
              else if (cover_wait_q != 6'd63) cover_wait_q <= cover_wait_q + 6'd1;
            end
            4'd2: if (ordinary_store_ok) cover_step_q <= 4'd3;
            4'd3: if (ordinary_store_ok) cover_step_q <= 4'd4;
            4'd4:
            if (sc_fire) begin
              cover_step_q <= 4'd5;
              cover_wait_q <= 6'd0;
            end
            4'd5: if (cover_wait_q != 6'd63) cover_wait_q <= cover_wait_q + 6'd1;
            default: ;
          endcase
        end
        3'd4: begin
          case (cover_step_q)
            4'd0: if (hart_active) cover_step_q <= 4'd1;
            4'd1: if (dut.hart.o_read_valid) cover_step_q <= 4'd2;
            4'd2: if (ordinary_store_ok) cover_step_q <= 4'd3;
            default: ;
          endcase
        end
        3'd6: begin
          case (cover_step_q)
            4'd0: if (ordinary_store_ok) cover_step_q <= 4'd1;
            4'd1: if (cover_idle) cover_step_q <= 4'd2;
            4'd2: cover_step_q <= 4'd3;
            4'd3: if (atomic_q && atomic_granted_q && dut.l1d_p_valid) cover_step_q <= 4'd4;
            default: ;
          endcase
        end
        3'd5: begin
          case (cover_step_q)
            4'd0: if (dma_g_hit && dut.dma_g_ready && dut.home_g.error) cover_step_q <= 4'd1;
            4'd1: if (dma_phase_q == DmaIdle) cover_step_q <= 4'd2;
            4'd2: if (dma_g_hit && dut.dma_g_ready && !dut.home_g.error) cover_step_q <= 4'd3;
            4'd3: if (dma_phase_q == DmaIdle) cover_step_q <= 4'd4;
            4'd4: if (sc_fire) cover_step_q <= 4'd5;
            default: ;
          endcase
        end
        4'd7: begin
          case (cover_step_q)
            4'd0: if (ordinary_store_ok) cover_step_q <= 4'd1;
            4'd1: if (dma_phase_q == DmaDemand) cover_step_q <= 4'd2;
            4'd2: if (sc_fire) cover_step_q <= 4'd3;
            default: ;
          endcase
        end
        4'd8: begin
          case (cover_step_q)
            4'd0: if (hart_active) cover_step_q <= 4'd1;
            4'd1: if (dut.hart.o_read_valid) cover_step_q <= 4'd2;
            4'd2: if (!(|dut.hart.live) && cover_idle) cover_step_q <= 4'd3;
            4'd3: cover_step_q <= 4'd4;
            default: ;
          endcase
        end
        default: ;
      endcase
    end
  end

  always_comb begin
    c_cpu_addr = '0;
    c_sc_addr = '0;
    c_res_addr = '0;
    c_store_req = 1'b0;
    c_store_mask = 8'hff;
    c_atomic_write_req = 1'b1;
    c_atomic_write_mask = 8'hff;
    c_atomic_protected_extra = 1'b1;
    c_sc_req = 1'b0;
    c_sc_size = 3'd3;
    c_sc_commit_req = 1'b1;
    c_sc_result_ready = 1'b1;
    c_res_valid = 1'b0;
    c_res_size = 3'd3;
    c_cut_admit_ready = 1'b1;
    c_cut_admit_clean = 1'b0;
    c_cut_inval_done = 1'b1;
    c_dma_req = 1'b0;
    c_dma_write = 1'b0;
    c_dma_sector = '0;
    c_dma_g_ready = 1'b1;
    c_dma_c_valid = 1'b1;
    c_dma_u_ready = 1'b1;
    c_mem_req_ready = 1'b1;
    c_mem_resp_valid = 1'b1;
    c_mem_resp_write = 1'b0;
    c_mem_resp_error = 1'b0;

    case (cover_case_q)
      3'd0: begin
        case (cover_step_q)
          4'd0: begin
            c_sc_req = cover_idle;
            c_sc_addr = 8'h00;
            c_res_valid = 1'b1;
            c_res_addr = 8'h00;
          end
          4'd1: begin
            c_res_valid = 1'b1;
            c_res_addr  = 8'h00;
          end
          4'd2: begin
            c_sc_req = cover_idle;
            c_sc_addr = 8'h20;
            c_res_valid = 1'b0;
          end
          default: ;
        endcase
      end
      3'd1, 3'd2, 3'd3: begin
        case (cover_step_q)
          4'd0: begin
            c_store_req = cover_idle;
            c_cpu_addr  = 8'h40;
          end
          4'd1: begin
            c_dma_req = dma_phase_q == DmaIdle && cover_wait_q >= dma_overlap;
            c_dma_write = 1'b0;
            c_dma_sector = 3'd2;
            c_dma_c_valid = 1'b0;
          end
          4'd2: begin
            c_store_req = cover_idle;
            c_cpu_addr = 8'h40;
            c_dma_c_valid = 1'b0;
          end
          4'd3: begin
            c_store_req = store_credit_q && !o_pending_store;
            c_cpu_addr = 8'h00;
            c_dma_c_valid = 1'b0;
          end
          4'd4: begin
            c_dma_c_valid = 1'b0;
            c_sc_req = o_sc_ready;
            c_sc_addr = cover_case_q == 3'd3 ? 8'h20 : 8'h40;
            c_res_valid = 1'b1;
            c_res_addr = cover_case_q == 3'd3 ? 8'h20 : 8'h40;
          end
          default: begin
            c_res_valid = 1'b1;
            c_res_addr  = cover_case_q == 3'd3 ? 8'h20 : 8'h40;
            if (cover_case_q == 3'd1) c_dma_c_valid = cover_wait_q >= case1_rel;
            else if (cover_case_q == 3'd2) begin
              // The DMA result lets SC proceed, but Release unblocks ordinary W.
              // Hold Done until the hart accepts the SC probe to force absorption.
              c_dma_c_valid = dut.l1d_p_valid && dut.l1d_p_ready;
            end else c_dma_c_valid = cover_wait_q >= case3_rel;
          end
        endcase
      end
      3'd4: begin
        c_cpu_addr  = cover_step_q == 0 ? 32'h00 : 32'h80;
        c_store_req = cover_step_q == 2 && cover_idle;
      end
      3'd6: begin
        c_cpu_addr = 32'h40;
        c_atomic_write_req = cover_step_q >= 4;
        if (cover_step_q == 0) begin
          c_store_req = cover_idle;
          c_cpu_addr  = 32'h20;
        end
        if (cover_step_q == 3 && atomic_granted_q) begin
          c_dma_req = dma_phase_q == DmaIdle;
          c_dma_sector = 27'd1;
        end
      end
      3'd5: begin
        c_dma_req = (cover_step_q == 0 || cover_step_q == 2) && dma_phase_q == DmaIdle;
        c_dma_sector = cover_step_q == 0 ? 27'd0 : 27'd2;
        c_mem_resp_error = cover_step_q == 0;
        c_sc_req = cover_step_q == 4 && cover_idle;
        c_sc_addr = 32'h80;
        c_res_valid = 1'b1;
        c_res_addr = 32'h80;
      end
      4'd7: begin
        case (cover_step_q)
          4'd0: begin
            c_store_req = cover_idle;
            c_cpu_addr  = 8'h00;
          end
          4'd1: begin
            c_dma_req = cover_idle && dma_phase_q == DmaIdle;
            c_dma_write = 1'b0;
            c_dma_sector = 3'd4;
          end
          4'd2: begin
            c_sc_req = dma_phase_q == DmaIdle && cover_idle;
            c_sc_addr = 8'h80;
            c_res_valid = 1'b1;
            c_res_addr = 8'h80;
          end
          default: begin
            c_res_valid = 1'b1;
            c_res_addr  = 8'h80;
          end
        endcase
      end
      4'd8: begin
        c_cpu_addr = 32'h40;
        c_atomic_write_req = 1'b0;
      end
      default: ;
    endcase
  end
  wire [AddrWidth-1:0] full_cpu_addr = {{(AddrWidth - AddrBits) {1'b0}}, c_cpu_addr};
  wire [AddrWidth-1:0] full_sc_addr = {{(AddrWidth - AddrBits) {1'b0}}, c_sc_addr};
  wire [AddrWidth-1:0] full_res_addr = {{(AddrWidth - AddrBits) {1'b0}}, c_res_addr};

  wire sc_valid = hart_active && prefix_done_q && c_sc_req && !atomic_q && !amo_waiting;
  assign sc_fire = sc_valid && o_sc_ready;

  wire atomic_write_ok = hart_active && c_atomic_write_req && (|c_atomic_write_mask) &&
      atomic_q && atomic_granted_q && !atomic_written_q && !atomic_write_q &&
      (!atomic_sc_q || sc_committed_q);

  assign ordinary_store_ok = hart_active && !atomic_write_ok && !sc_fire &&
      prefix_done_q && c_store_req && store_credit_q && !atomic_q && !amo_waiting &&
          (|c_store_mask);

  wire [7:0] write_mask = atomic_write_ok ? c_atomic_write_mask :
      ordinary_store_ok ? c_store_mask : 8'h0;
  wire write_atomic = atomic_write_ok;
  wire write_sc = atomic_write_ok && atomic_sc_q;
  wire [1:0] write_tag = atomic_write_ok ? atomic_tag_q : 2'b0;
  wire [AddrWidth-1:0] cpu_address = atomic_write_ok ? atomic_addr_q : full_cpu_addr;

  wire sc_commit = hart_active && c_sc_commit_req && atomic_q && atomic_sc_q && atomic_granted_q;

  wire sc_hold_res = atomic_q && atomic_sc_q && atomic_granted_q && !atomic_written_q;
  wire res_valid = sc_hold_res ? 1'b1 : c_res_valid;
  wire [AddrWidth-1:0] res_addr = sc_hold_res ? atomic_addr_q : full_res_addr;
  wire [2:0] res_size = sc_hold_res ? atomic_size_q : c_res_size;

  wire atomic_protected = atomic_q ||
      (dut.hart.request_live && dut.hart.acquisition_q.opcode == coherence_pkg::Atomic) ||
      c_atomic_protected_extra;

  always_ff @(posedge i_clk) begin
    if (rst) store_credit_q <= 1'b0;
    else store_credit_q <= o_store_ready;
  end


  coherence_l1d_link_formal #(
      .LINK_STAGES(LINK_STAGES)
  ) dut (
      .i_clk(i_clk),
      .i_rst(rst),
      .i_read_valid(prefix_read || (cover_case_q == 4'd6 && cover_step_q == 2) ||
          (cover_case_q == 4'd8 && ((cover_step_q == 0 && hart_active) || cover_step_q == 3)) ||
          (cover_case_q == 4'd4 && cover_step_q == 0 && hart_active)),
      .i_read_id(prefix_read ? 3'(prefix_step_q - 1) : 3'd0),
      .i_read_kind(cover_case_q == 4'd6 ? 2'd2 :
          cover_case_q == 4'd8 ? (cover_step_q == 3 ? 2'd2 : 2'd0) :
          cover_case_q == 4'd4 ? 2'd1 : 2'd0),
      .i_read_size(3'd3),
      .i_read_tag(2'b0),
      .i_read_ready(1'b1),
      .i_address(prefix_store ? 32'h1000 : prefix_read ? (32'h1000 << prefix_step_q) : cpu_address),
      .i_write_mask(prefix_store ? 8'hff : write_mask),
      .i_write_data(64'h12345678),
      .i_write_atomic(write_atomic),
      .i_write_sc(write_sc),
      .i_write_zero(cover_case_q == 4 && ordinary_store_ok),
      .i_write_more(1'b0),
      .i_next_same(1'b0),
      .i_write_tag(write_tag),
      .i_atomic_protected(atomic_protected),
      .i_sc_valid(sc_valid),
      .i_sc_address(full_sc_addr),
      .i_sc_size(c_sc_size),
      .i_sc_tag(2'b0),
      .i_sc_commit(sc_commit),
      .i_sc_result_ready(c_sc_result_ready),
      .i_reservation_valid(res_valid),
      .i_reservation_addr(res_addr),
      .i_reservation_size(res_size),
      .i_maint_valid(1'b0),
      .i_maint_line(1'b0),
      .i_maint_address(32'b0),
      .i_cut_admit_ready(c_cut_admit_ready),
      .i_cut_admit_clean(c_cut_admit_clean),
      .i_cut_inval_done(c_cut_inval_done),
      .i_dma_req(prefix_done_q && c_dma_req),
      .i_dma_write(c_dma_write),
      .i_dma_mask(32'hffff_ffff),
      .i_dma_data(256'b0),
      .i_dma_sector(c_dma_sector),
      .i_dma_g_ready(c_dma_g_ready),
      .i_dma_c_valid(c_dma_c_valid),
      .i_dma_u_ready(c_dma_u_ready),
      .i_mem_req_ready(c_mem_req_ready),
      .i_mem_resp_go(prefix_full_q),
      .i_mem_resp_rot(5'b0),
      .i_mem_resp_error(c_mem_resp_error),
      .i_mem_resp_data(512'b0),
      .i_fatal_stop(1'b0)
  );
  assign dma_g_hit = dut.dma_g_hit;
  coh_wa_t ack;
  assign ack = dut.l1d_wa;
  coh_g_t received_grant;
  assign received_grant = dut.l1d_g;
  wire sc_live=dut.hart.live[0] && dut.hart.acquisition_q.opcode==coherence_pkg::StoreConditional;
  wire sc_grant = dut.l1d_g_valid && dut.hart.ep_g_ready[0] && !received_grant.error && sc_live;
  wire sc_grantm = sc_grant && received_grant.opcode == coherence_pkg::GrantM;
  logic same_seen_q, ordinary_seen_q, absorbed_seen_q;
  always_ff @(posedge i_clk) begin
    if (rst || !sc_live) begin
      same_seen_q <= 0;
      ordinary_seen_q <= 0;
      absorbed_seen_q <= 0;
    end else begin
      if ((dut.hart.wb_live[0] && dut.hart.wb_addr[0]==dut.hart.acquisition_q.addr) ||
          (dut.hart.wb_live[1] && dut.hart.wb_addr[1]==dut.hart.acquisition_q.addr))
        same_seen_q <= 1;
      if (dut.l1d_wa_valid && dut.l1d_wa_ready && ack.addr == dut.hart.acquisition_q.addr) begin
        if (ack.absorbed) absorbed_seen_q <= 1;
        else ordinary_seen_q <= 1;
      end
    end
    if (!rst) begin
      c_all_endpoints : cover (&dut.hart.live);
      c_sc_grantm : cover (sc_grantm && prefix_done_q);
      c_sc_grantfail :
      cover (sc_grant && received_grant.opcode == coherence_pkg::GrantFail && prefix_done_q);
      c_sc_same_wait : cover (sc_live && same_seen_q);
      c_sc_absorbed_grant : cover (sc_grantm && absorbed_seen_q);
      c_sc_ordinary_grant : cover (sc_grantm && ordinary_seen_q);
      c_sc_other_grant :
      cover(sc_grantm &&
        ((dut.hart.wb_live[0] && dut.hart.wb_addr[0]!=received_grant.addr) ||
         (dut.hart.wb_live[1] && dut.hart.wb_addr[1]!=received_grant.addr)));
      c_sc_read_identity :
      cover(dut.l1d_p_valid && dut.hart.probe_in.opcode==coherence_pkg::ProbeRead &&
        dut.hart.atomic_q && !dut.hart.atomic_local_q && dut.hart.atomic_sc_q &&
            dut.hart.sc_checked_q &&
        dut.hart.probe_in.addr==dut.hart.acquisition_q.addr);
    end
  end

  wire  [16:0] cover_events;
  logic [16:0] cover_seen_q;
  assign cover_events[0] = &dut.hart.live;  // c_all_endpoints
  assign cover_events[1] = sc_grantm && prefix_done_q;  // c_sc_grantm
  // c_sc_grantfail
  assign cover_events[2]=sc_grant && received_grant.opcode==coherence_pkg::GrantFail &&
      prefix_done_q;
  assign cover_events[3] = sc_live && same_seen_q;  // c_sc_same_wait
  assign cover_events[4] = sc_grantm && absorbed_seen_q;  // c_sc_absorbed_grant
  assign cover_events[5] = sc_grantm && ordinary_seen_q;  // c_sc_ordinary_grant
  assign cover_events[6]=sc_grantm &&
        ((dut.hart.wb_live[0] && dut.hart.wb_addr[0]!=received_grant.addr) ||
         (dut.hart.wb_live[1] && dut.hart.wb_addr[1]!=received_grant.addr)); // c_sc_other_grant
  assign cover_events[7]=dut.l1d_p_valid && dut.hart.probe_in.opcode==coherence_pkg::ProbeRead &&
        dut.hart.atomic_q && !dut.hart.atomic_local_q && dut.hart.atomic_sc_q &&
            dut.hart.sc_checked_q &&
        dut.hart.probe_in.addr==dut.hart.acquisition_q.addr; // c_sc_read_identity
  assign cover_events[8] = dut.l1d_p_valid && atomic_q && !atomic_local_q && atomic_granted_q;
  assign cover_events[9]=dut.l1d_g_valid && dut.hart.ep_g_ready[0] &&
      !received_grant.error && received_grant.opcode==coherence_pkg::GrantM &&
          dut.hart.acquisition_q.opcode==coherence_pkg::Atomic;
  assign cover_events[10]=dut.l1d_g_valid && dut.hart.ep_g_ready[0] &&
      !received_grant.error && dut.hart.acquisition_q.opcode==coherence_pkg::LoadReserved;
  assign cover_events[11]=dut.l1d_g_valid && dut.hart.ep_g_ready[0] &&
      !received_grant.error && dut.hart.acquisition_q.opcode==coherence_pkg::GetMZero &&
      received_grant.opcode==coherence_pkg::GrantMZero;
  assign cover_events[12] = dut.hart.active && dut.hart.phase_q == 6 && dut.hart.operation_q == 9;
  assign cover_events[13]=dut.dma_c_valid && dut.dma_c_ready &&
      dut.dma_c_q.status==coherence_pkg::Error;
  assign cover_events[14] = cover_seen_q[13] && dma_g_hit && dut.dma_g_ready && !dut.home_g.error;
  assign cover_events[15] = cover_seen_q[14] && sc_grantm;
  // Non-store grant whose lookup hits its sector (LookupWait && GrantOp).
  assign cover_events[16] = dut.hart.active && dut.hart.phase_q == 4'd2 &&
      dut.hart.array_valid && dut.hart.operation_q == 4'd2 &&
      !dut.hart.selected_grant_store && dut.hart.array_hit;
  logic [7:0] grants_seen_q;
  always_ff @(posedge i_clk)
    if (rst) grants_seen_q <= 0;
    else if (dut.l1d_g_valid && !received_grant.error)
      grants_seen_q <= grants_seen_q | dut.hart.ep_g_ready;
  always_ff @(posedge i_clk) if (!rst) c_all_grants : cover (&grants_seen_q);
  always_ff @(posedge i_clk)
    if (rst) cover_seen_q <= 0;
    else cover_seen_q <= cover_seen_q | cover_events;
  always_ff @(posedge i_clk) if (!rst) c_history_0 : cover (cover_seen_q[0]);
  always_ff @(posedge i_clk) if (!rst) c_history_1 : cover (cover_seen_q[1]);
  always_ff @(posedge i_clk) if (!rst) c_history_2 : cover (cover_seen_q[2]);
  always_ff @(posedge i_clk) if (!rst) c_history_3 : cover (cover_seen_q[3]);
  always_ff @(posedge i_clk) if (!rst) c_history_4 : cover (cover_seen_q[4]);
  always_ff @(posedge i_clk) if (!rst) c_history_5 : cover (cover_seen_q[5]);
  always_ff @(posedge i_clk) if (!rst) c_history_6 : cover (cover_seen_q[6]);
  always_ff @(posedge i_clk) if (!rst) c_history_7 : cover (cover_seen_q[7]);

  always_ff @(posedge i_clk) if (!rst) c_history_8 : cover (cover_seen_q[8]);
  always_ff @(posedge i_clk) if (!rst) c_history_9 : cover (cover_seen_q[9]);
  always_ff @(posedge i_clk) if (!rst) c_history_10 : cover (cover_seen_q[10]);
  always_ff @(posedge i_clk) if (!rst) c_history_11 : cover (cover_seen_q[11]);
  always_ff @(posedge i_clk) if (!rst) c_history_12 : cover (cover_seen_q[12]);
  always_ff @(posedge i_clk) if (!rst) c_history_13 : cover (cover_seen_q[13]);
  always_ff @(posedge i_clk) if (!rst) c_history_14 : cover (cover_seen_q[14]);
  always_ff @(posedge i_clk) if (!rst) c_history_15 : cover (cover_seen_q[15]);
  always_ff @(posedge i_clk) if (!rst) c_history_16 : cover (cover_seen_q[16]);
endmodule
