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

// Classify the staged operation once, then look up its late decision. The
// copies' pending bits are deliberately independent to check each input pin.
module lq_capture_prepare_formal #(
    parameter bit L0 = 1'b1,
    parameter bit Forward = 1'b1
);
  (* anyseq *) logic [3:0] i_pending;
  (* anyseq *) logic i_phase2, i_no_older_store, i_is_lr, i_is_amo, i_is_mmio;
  (* anyseq *) logic i_is_cached, i_cacheable, i_at_head, i_admit, i_hold_valid;
  (* anyseq *) logic i_sq_empty, i_sq_committed_empty, i_sq_commit_pending;
  (* anyseq *) logic i_all_older_known, i_forward_match, i_can_forward;
  (* anyseq *) logic i_mem_busy, i_l0_allowed, i_cached_hold, i_flush_all, i_flush_en;
  (* anyseq *) logic i_address_fault, i_protected, i_cut_hold, i_sector_hold, i_older_amo;
  (* anyseq *) logic i_cdb_available, i_issue_cdb_fire, i_gate, i_found;
  (* anyseq *) logic hit, launch_hold, bypass, older_candidate;

  logic [3:0][1:0] o_take_code;
  logic [1:0] o_clear_code;
  logic o_fault_take, o_fault_clear;
  lq_capture_prepare #(
      .ENABLE_L0_FAST_PATH(L0),
      .ENABLE_SQ_FORWARD_FAST_PATH(Forward)
  ) dut (
      .*
  );

  localparam logic [1:0] Never = 0, HitOnly = 1, Unheld = 2, Always = 3;
  function automatic logic permits(input logic [1:0] code);
    case (code)
      Never:   permits = 1'b0;
      HitOnly: permits = hit && !launch_hold;
      Unheld:  permits = !launch_hold;
      Always:  permits = 1'b1;
      default: permits = 1'b0;
    endcase
  endfunction

  wire atomic_op = i_is_lr || i_is_amo;
  wire ordinary = !atomic_op && !i_is_mmio;
  wire allowed = atomic_op ?
      i_at_head && i_sq_committed_empty && i_hold_valid && !i_admit :
      i_at_head || !i_is_mmio;
  wire need_probe = !i_no_older_store && !i_sq_empty;
  wire store_hazard = need_probe && !(i_is_amo && i_at_head && i_sq_committed_empty) &&
      (!i_all_older_known || i_forward_match);
  wire memory_ok = allowed && !store_hazard && !i_flush_en && !i_flush_all;
  wire port_free = !i_cached_hold && !i_mem_busy;
  wire local_hit = L0 && ordinary && i_cacheable && (!i_mem_busy || i_l0_allowed);
  // A forwarded value needs neither memory port. As in the parent, a
  // partial flush closes the separate capture gate and a full flush clears
  // the pending flops even if their dead payloads were written.
  wire local_forward = Forward && need_probe && ordinary && i_all_older_known && i_can_forward;
  logic [1:0] data_class;
  always_comb begin
    if (!i_phase2 || !i_protected || i_cut_hold || i_address_fault ||
        (i_is_cached && i_sq_commit_pending))
      data_class = Never;
    else if (local_forward || (memory_ok && port_free)) data_class = Unheld;
    else if (memory_ok && local_hit) data_class = HitOnly;
    else data_class = Never;
  end

  wire offer = i_gate && i_found;
  wire replace_stage = offer && i_pending[0] && older_candidate;
  wire [1:0] clear_class = !i_pending[0] ? Never :
      i_older_amo ? Always : i_sector_hold ? Never : data_class;
  wire fault = i_pending[0] && i_address_fault && allowed && !i_flush_en &&
      !i_cut_hold && !i_sector_hold && i_cdb_available && !i_issue_cdb_fire;
  wire fault_wins = fault && !bypass && !launch_hold;
  logic clear_stage;
  lq_capture_select clear_dut (
      .i_code(o_clear_code),
      .i_hit(hit),
      .i_hold(launch_hold),
      .i_fault(o_fault_clear && !bypass && !launch_hold),
      .i_replace(1'b0),
      .o_choice(clear_stage)
  );
  always_comb begin
    assert (o_clear_code == clear_class);
    assert (o_fault_clear == fault && o_fault_take == (offer && fault));
    assert (clear_stage == (permits(clear_class) || fault_wins));
  end

  logic [3:0] take;
  for (genvar k = 0; k < 4; k++) begin : gen_copy
    // A blocked sector can park for a successor without clearing on its own.
    wire [1:0] take_class = !offer ? Never : !i_pending[k] ? Always :
        !i_pending[0] ? Never : i_sector_hold ? Always : clear_class;
    lq_capture_select take_dut (
        .i_code(o_take_code[k]),
        .i_hit(hit),
        .i_hold(launch_hold),
        .i_fault(o_fault_take && !bypass && !launch_hold),
        .i_replace(replace_stage),
        .o_choice(take[k])
    );
    always_comb begin
      assert (o_take_code[k] == take_class);
      assert (take[k] == (replace_stage || permits(take_class) || (offer && fault_wins)));
    end
  end

  wire full_stage = &i_pending && offer && !older_candidate && !i_flush_all && !i_flush_en;
  always_comb begin
    if (!offer) assert (take == 0);
    if (full_stage && !i_sector_hold && !i_older_amo &&
        (launch_hold || (i_address_fault && bypass)))
      assert (!clear_stage && take == 0);
    cover (full_stage && o_clear_code == Never && hit && launch_hold && fault && !clear_stage &&
           take == 0);
    cover (full_stage && !hit && o_clear_code == Unheld && clear_stage && &take);
    cover (full_stage && o_clear_code == Always && launch_hold && clear_stage && &take);
    cover (full_stage && i_sector_hold && !clear_stage && &take);
    cover (full_stage && fault_wins && !i_older_amo && clear_stage && &take);
    cover (full_stage && fault && bypass && !launch_hold && !clear_stage && take == 0);
    cover (i_flush_en && !i_gate && i_found && hit && launch_hold && i_address_fault &&
           &i_pending && !clear_stage && take == 0);
    cover (i_pending == 4'b0101 && offer && !older_candidate && take == 4'b1010);
    if (L0) begin
      cover (full_stage && o_clear_code == HitOnly && clear_stage && &take);
      cover (full_stage && o_clear_code == HitOnly && hit && launch_hold && take == 0);
    end
    if (Forward) begin
      cover (full_stage && i_forward_match && local_forward && i_mem_busy && !hit &&
             o_clear_code == Unheld && &take);
    end
  end
endmodule
