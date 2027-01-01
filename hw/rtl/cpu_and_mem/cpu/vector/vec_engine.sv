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
  The vector engine executes committed vector instructions over DLEN = VLEN
  register groups.

  Engine VRF read ports 0..3 pass through a fabric output register (rf_rdata_q)
  before reaching the execution pipelines. The integer group ALU (including
  mixed-width add/subtract and shifts) is pipelined at one register group
  per cycle across the VRF address stage (R), the VRF data register stage (R1),
  the three-stage vec_int_lane pipeline (E0..E2), and writeback (W). Groups
  before vstart and past vl are skipped. Whole-register moves substitute
  their encoded register count and effective length for LMUL and vl.
  Consecutive group-ALU instructions overlap and chain at register-group
  granularity, stalling only when a source register (or v0 / old vd when
  used) has a pending write in the pipeline.

  vec_int_exec executes integer multiply/MAC/packed dot (up to eight 64-bit
  lanes per pipelined beat with Stage-5 forwarding into the lane adders
  and the registered widening addend),
  reductions (pipelined 128-bit lane at VLEN 128 or 256-bit lane at VLEN
  256/512 with SEW-aware early exit), packed mask
  logic (64 mask bits per cycle), and fixed-point, extension, divide, mask-scan
  and permutation operations. vec_fp_exec
  sequences FP16/32/64 arithmetic, conversions and reductions. vec_crypto_exec
  gathers registered element groups for AES, SHA-2 and GHASH, and handles Zvbc
  carry-less multiplication. These auxiliary executors take exclusive ownership
  of engine VRF ports while busy, unless DOT_FP_PAIR lets a full unmasked FP
  instruction share them. That instruction reads on clocks when a packed dot
  samples no operand, and writes whole registers on clocks when neither the dot
  nor the group pipeline writes. Split issue can replace an integer or crypto
  stream on its final VRF read. The caller checks the next descriptor's
  sources and retains older destination reservations through writeback. o_unsupported pulses for unrecognized
  encodings.

  Masking and the tail use the register file's byte enables: only active body
  elements (vstart <= i < vl, and v0[i] set when masked) are written, so tail
  and inactive elements stay undisturbed, which both policies allow. Integer
  compares build their mask in a register from the old destination, set one bit
  per active body element, and write the mask once at the end. FP compares
  update one mask bit per active element in vec_fp_exec.

  Two ports serve the memory side (and a bench): a read of one register
  (registered, one cycle) and a byte-enabled write of one register.

  o_wr_mask names every register a group-ALU instruction (through stage W) or
  a live FP context will still write, and o_rd_mask every register a sequenced
  group-ALU instruction or a live FP context may still read: for group ALU,
  the caller's i_rd_mask is held until the read address of its last group has
  been sampled; for FP, each live context holds its i_fp_rw_mask until its
  writes drain. With vec_pkg::FpSumUnit it holds that mask until it has read
  its sources, and its i_fp_wr_mask until its writes drain. The memory side
  orders its own VRF accesses against both. The caller reserves integer and
  crypto operands through the last read and destinations through the last
  write, including replaced streams.
*/
module vec_engine #(
    parameter  int unsigned VLEN                  = 256,
    parameter  bit          SPLIT_ISSUE           = 1'b0,
    parameter  bit          FP_PREDECODED_OVERLAP = 1'b0,
    // The caller states i_fp_rw_mask and i_fp_wr_mask after each edge through
    // i_fp_next_*; see vec_fp_contexts.
    parameter  bit          FP_REGISTERED_HAZARD  = 1'b0,
    parameter  bit          FP_ROLLING            = vec_pkg::FpRolling,
    // Share the arithmetic ports between one FP instruction and packed dots.
    parameter  bit          DOT_FP_PAIR           = vec_pkg::DotFpPair,
    parameter  int unsigned VECTOR_FP_LANES       = (VLEN >= 256) ? 4 : 2,
    localparam int unsigned Lanes                 = VLEN / 64,
    localparam int unsigned Bytes                 = VLEN / 8,
    localparam int unsigned ByteBits              = $clog2(Bytes)
) (
    input  logic             i_clk,
    input  logic             i_rst,
    input  logic             i_valid,
    input  logic             i_int_valid = 1'b0,
    input  logic             i_fp_valid = 1'b0,
    input  logic             i_fp_prepare = 1'b0,
    input  logic             i_fp_overlap = 1'b0,
    input  logic             i_crypto_valid = 1'b0,
    input  logic             i_mx_valid = 1'b0,
    // i_fp_join marks an i_fp_valid that shares the ports. i_pair_fp stays
    // high from the next clock until that instruction has drained.
    input  logic             i_fp_join = 1'b0,
    input  logic             i_pair_fp = 1'b0,
    output logic             o_aux_idle,
    output logic             o_fp_idle,
    output logic             o_crypto_idle,
    output logic             o_seq_empty,
    output logic             o_group_empty,
    output logic             o_no_compare,
    output logic             o_pair_fp_ready,
    output logic             o_pair_rd_done,
    output logic             o_pair_starved,
    output logic [      5:1] o_pmu_beats,
    output logic [      3:0] o_pmu_busy,
    output logic             o_pmu_cmp,
    output logic             o_pmu_fp_conflict,
    output logic             o_pmu_raw,
    output logic             o_pmu_iter,
    output logic             o_pmu_concurrent,
    output logic             o_idle,
    output logic             o_grp_ready,
    output logic             o_int_stream_ready,
    output logic             o_int_final_read,
    output logic             o_int_finishing,
    output logic             o_crypto_stream_ready,
    output logic             o_crypto_final_read,
    output logic             o_fp_ready,
    input  logic [     31:0] i_fp_rw_mask = 32'hffffffff,
    input  logic [     31:0] i_fp_wr_mask = 32'hffffffff,
    input  logic             i_fp_next_a = 1'b0,
    input  logic [     31:0] i_fp_next_a_rw_mask = 32'd0,
    input  logic [     31:0] i_fp_next_a_wr_mask = 32'd0,
    input  logic             i_fp_next_b = 1'b0,
    input  logic [     31:0] i_fp_next_b_rw_mask = 32'd0,
    input  logic [     31:0] i_fp_next_b_wr_mask = 32'd0,
    output logic [     31:0] o_wr_mask,
    // Registers the instruction issued on i_valid may read (sources, v0 and
    // any old destination), and those the sequenced instruction still reads
    input  logic [     31:0] i_rd_mask = 32'd0,
    output logic [     31:0] o_rd_mask,
    input  logic [     31:0] i_insn,
    input  logic [      2:0] i_vsew,
    input  logic [      2:0] i_vlmul,
    input  logic [     15:0] i_vl,
    input  logic [     15:0] i_vstart,
    input  logic [     63:0] i_rs1,
    output logic             o_unsupported,
    input  logic [      1:0] i_vxrm = 2'b00,
    output logic             o_sat,
    input  logic [      2:0] i_frm = 3'b000,
    output logic             o_flags_valid,
    output logic [      4:0] o_flags,
    // Memory-side ports
    input  logic [      4:0] i_xr_addr,
    output logic [ VLEN-1:0] o_xr_data,
    input  logic             i_xw_en,
    input  logic [      4:0] i_xw_addr,
    input  logic [ VLEN-1:0] i_xw_data,
    input  logic [Bytes-1:0] i_xw_be
);
  localparam logic [2:0] ZvvmEnabled = riscv_pkg::zvvm_datapaths(1'b1, VLEN);
  localparam bit ZvvmComputeEnabled = riscv_pkg::zvvm_compute_enabled(1'b1, VLEN);

  // --------------------------------------------------------------------------
  // Register file: reads 0 vs2, 1 vs1, 2 old vd, 3 v0, 4 memory side;
  // writes 0 engine, 1 memory side. Engine read ports 0..3 are registered once
  // more in fabric (rf_rdata_q) before fanning out to the execution units.
  // --------------------------------------------------------------------------
  logic [1:0] rf_we;
  logic [1:0][4:0] rf_waddr;
  logic [1:0][VLEN-1:0] rf_wdata;
  logic [1:0][Bytes-1:0] rf_wbe;
  logic [4:0][4:0] rf_raddr;
  logic [4:0][VLEN-1:0] rf_rdata;
  logic [3:0][VLEN-1:0] rf_rdata_q;
  vec_vrf #(
      .DEPTH(32),
      .WIDTH(VLEN),
      .NR(5),
      .NW(2)
  ) u_vrf (
      .i_clk  (i_clk),
      .i_we   (rf_we),
      .i_waddr(rf_waddr),
      .i_wdata(rf_wdata),
      .i_wbe  (rf_wbe),
      .i_raddr(rf_raddr),
      .o_rdata(rf_rdata)
  );
  always_ff @(posedge i_clk) begin
    rf_rdata_q <= rf_rdata[3:0];
  end
  assign rf_raddr[4] = i_xr_addr;
  assign o_xr_data   = rf_rdata[4];
  assign rf_we[1]    = i_xw_en;
  assign rf_waddr[1] = i_xw_addr;
  assign rf_wdata[1] = i_xw_data;
  assign rf_wbe[1]   = i_xw_be;

  // Only the production split caller supplies registered hazard lookahead.
  localparam bit Rolling = FP_ROLLING && (VLEN == 256 || VLEN == 512) && SPLIT_ISSUE &&
      FP_PREDECODED_OVERLAP && FP_REGISTERED_HAZARD;
  localparam bit Pair = DOT_FP_PAIR && (VLEN == 256 || VLEN == 512) && riscv_pkg::VectorDot4 &&
      SPLIT_ISSUE && FP_PREDECODED_OVERLAP && FP_REGISTERED_HAZARD;
  // Owners of read ports 0..3 and of write port 0.
  logic fp_rd_sel, fp_wr_sel, fp_rd_grant, fp_wr_grant, fp_rd_req_next;
  logic pmu_integer, pmu_iter, pmu_refill;
  logic aux_idle, aux_we;
  logic int_exec_idle, int_exec_we;
  logic int_exec_stream_ready, int_exec_final_read, int_exec_finishing, int_exec_rd_slot_next;
  logic [3:0][4:0] aux_raddr, int_exec_raddr, int_raddr;
  logic [4:0] aux_waddr, int_exec_waddr, int_waddr;
  logic [VLEN-1:0] aux_wdata, int_exec_wdata, int_wdata;
  logic [Bytes-1:0] aux_wbe, int_exec_wbe, int_wbe;
  logic int_we, d_extra;
  assign d_extra = riscv_pkg::vector_int_exec_ok(i_insn);
  vec_int_exec #(
      .VLEN(VLEN),
      .STREAM_ISSUE(SPLIT_ISSUE)
  ) u_int_exec (
      .i_clk(i_clk),
      .i_rst(i_rst),
      .i_valid(SPLIT_ISSUE ? i_int_valid : (i_valid && o_idle && d_extra)),
      .i_insn(i_insn),
      .i_sew(i_vsew[1:0]),
      .i_lmul(i_vlmul),
      .i_vl(i_vl),
      .i_vstart(i_vstart),
      .i_scalar(i_rs1),
      .i_vxrm(i_vxrm),
      .i_pair_yield(Pair && i_pair_fp && fp_rd_req_next),
      .i_pair_grant(Pair && i_pair_fp && fp_rd_grant),
      .o_stream_ready(int_exec_stream_ready),
      .o_final_read(int_exec_final_read),
      .o_finishing(int_exec_finishing),
      .o_rd_slot_next(int_exec_rd_slot_next),
      .o_pmu_integer(pmu_integer),
      .o_pmu_mul(o_pmu_beats[2]),
      .o_pmu_dot(o_pmu_beats[3]),
      .o_pmu_iter(pmu_iter),
      .o_idle(int_exec_idle),
      .o_sat(o_sat),
      .o_raddr(int_exec_raddr),
      .i_rdata(rf_rdata_q),
      .o_we(int_exec_we),
      .o_waddr(int_exec_waddr),
      .o_wdata(int_exec_wdata),
      .o_wbe(int_exec_wbe)
  );
  logic fp_idle, fp_we, d_fp, fp_ready, fp_flags_valid;
  logic [4:0] fp_flags;
  logic [31:0] fp_wr_mask, fp_rw_mask;
  logic [3:0][4:0] fp_raddr;
  logic [4:0] fp_waddr;
  logic [VLEN-1:0] fp_wdata;
  logic [Bytes-1:0] fp_wbe;
  assign d_fp = riscv_pkg::vector_fp_ok(i_insn) && !(i_insn[14:12] == 1 && i_insn[31:26] == 6'h10);
  logic fp_read_selected;
  vec_fp_exec #(
      .FP_ROLLING(Rolling),
      .DOT_PAIR(Pair),
      .EXTERNAL_READ_MUX(1'b1),
      .VLEN(VLEN),
      .LANES(VECTOR_FP_LANES),
      .VRF_REG_DATA(1'b1),
      .PREDECODED_OVERLAP(FP_PREDECODED_OVERLAP),
      .REGISTERED_HAZARD(FP_REGISTERED_HAZARD)
  ) u_fp_exec (
      .i_clk(i_clk),
      .i_rst(i_rst),
      .i_valid(SPLIT_ISSUE ? i_fp_valid : (i_valid && o_idle && d_fp)),
      .i_prepare(SPLIT_ISSUE && i_fp_prepare && !fp_idle),
      .i_overlap(i_fp_overlap),
      .i_insn(i_insn),
      .i_sew(i_vsew[1:0]),
      .i_vl(i_vl),
      .i_vstart(i_vstart),
      .i_scalar(i_rs1),
      .i_frm(i_frm),
      .i_rw_mask(i_fp_rw_mask),
      .i_wr_mask(i_fp_wr_mask),
      .i_next_a(i_fp_next_a),
      .i_next_a_rw_mask(i_fp_next_a_rw_mask),
      .i_next_a_wr_mask(i_fp_next_a_wr_mask),
      .i_next_b(i_fp_next_b),
      .i_next_b_rw_mask(i_fp_next_b_rw_mask),
      .i_next_b_wr_mask(i_fp_next_b_wr_mask),
      .o_ready(fp_ready),
      .o_wr_mask(fp_wr_mask),
      .o_rw_mask(fp_rw_mask),
      .o_pmu_fp(o_pmu_beats[4]),
      .o_pmu_refill(pmu_refill),
      .o_pmu_conflict(o_pmu_fp_conflict),
      .o_idle(fp_idle),
      .o_flags_valid(fp_flags_valid),
      .o_flags(fp_flags),
      .o_raddr(fp_raddr),
      .i_selected_addr(rf_raddr[3:0]),
      .i_selected_fp(fp_read_selected),
      .i_pair(i_fp_join),
      .i_rd_grant(fp_rd_grant),
      .i_wr_grant(fp_wr_grant),
      .o_rd_req_next(fp_rd_req_next),
      .o_rd_done(o_pair_rd_done),
      .i_rdata(rf_rdata_q),
      .o_we(fp_we),
      .o_waddr(fp_waddr),
      .o_wdata(fp_wdata),
      .o_wbe(fp_wbe)
  );
  logic crypto_idle, crypto_we, d_crypto, crypto_stream_ready, crypto_final_read;
  logic [3:0][4:0] crypto_raddr;
  logic [4:0] crypto_waddr;
  logic [VLEN-1:0] crypto_wdata;
  logic [Bytes-1:0] crypto_wbe;
  assign d_crypto = riscv_pkg::vector_crypto_ok(i_insn);
  vec_crypto_exec #(
      .VLEN(VLEN),
      .VRF_REG_DATA(1'b1)
  ) u_crypto_exec (
      .i_clk(i_clk),
      .i_rst(i_rst),
      .i_valid(SPLIT_ISSUE ? i_crypto_valid : (i_valid && o_idle && d_crypto)),
      .i_insn(i_insn),
      .i_sew(i_vsew[1:0]),
      .i_vl(i_vl),
      .i_vstart(i_vstart),
      .i_scalar(i_rs1),
      .o_pmu_crypto(o_pmu_beats[5]),
      .o_idle(crypto_idle),
      .o_stream_ready(crypto_stream_ready),
      .o_final_read(crypto_final_read),
      .o_raddr(crypto_raddr),
      .i_rdata(rf_rdata_q),
      .o_we(crypto_we),
      .o_waddr(crypto_waddr),
      .o_wdata(crypto_wdata),
      .o_wbe(crypto_wbe)
  );
  logic mx_idle, mx_busy_q, mx_we, mx_flags_valid, d_mx;
  logic [3:0][4:0] mx_raddr;
  logic [4:0] mx_waddr;
  logic [VLEN-1:0] mx_wdata;
  logic [Bytes-1:0] mx_wbe;
  logic [4:0] mx_flags;
  if (ZvvmComputeEnabled) begin : gen_mx_exec
    assign d_mx = riscv_pkg::vector_matrix_ok(i_insn, ZvvmEnabled[1], ZvvmEnabled[2]);
    vec_matrix_exec #(
        .VLEN   (VLEN),
        .INT_EN (ZvvmEnabled[1]),
        .BF16_EN(ZvvmEnabled[2])
    ) u_matrix_exec (
        .i_clk        (i_clk),
        .i_rst        (i_rst),
        .i_valid      (SPLIT_ISSUE ? i_mx_valid : (i_valid && o_idle && d_mx)),
        .i_insn       (i_insn),
        .i_lmul       (i_vlmul),
        .i_vl         (i_vl),
        .i_altfmt     (i_rs1[1:0]),
        .i_frm        (i_frm),
        .o_idle       (mx_idle),
        .o_raddr      (mx_raddr),
        .i_rdata      (rf_rdata_q),
        .o_we         (mx_we),
        .o_waddr      (mx_waddr),
        .o_wdata      (mx_wdata),
        .o_wbe        (mx_wbe),
        .o_flags_valid(mx_flags_valid),
        .o_flags      (mx_flags)
    );
    assign mx_busy_q = !mx_idle;
    assign aux_idle = int_exec_idle && mx_idle;
    assign aux_raddr = mx_busy_q ? mx_raddr : int_exec_raddr;
    assign aux_we = mx_busy_q ? mx_we : int_exec_we;
    assign aux_waddr = mx_busy_q ? mx_waddr : int_exec_waddr;
    assign aux_wdata = mx_busy_q ? mx_wdata : int_exec_wdata;
    assign aux_wbe = mx_busy_q ? mx_wbe : int_exec_wbe;
    assign o_int_stream_ready = !mx_busy_q && int_exec_stream_ready;
    assign o_int_final_read = !mx_busy_q && int_exec_final_read;
    assign o_int_finishing = !mx_busy_q && int_exec_finishing;
    assign o_crypto_stream_ready = !mx_busy_q && crypto_stream_ready;
    assign o_crypto_final_read = !mx_busy_q && crypto_final_read;
    assign o_flags_valid = fp_flags_valid || mx_flags_valid;
    assign o_flags = mx_flags_valid ? mx_flags : fp_flags;
  end else begin : gen_no_mx_exec
    assign d_mx = 1'b0;
    assign mx_idle = 1'b1;
    assign mx_busy_q = 1'b0;
    assign mx_raddr = '0;
    assign mx_we = 1'b0;
    assign mx_waddr = 5'd0;
    assign mx_wdata = '0;
    assign mx_wbe = '0;
    assign mx_flags_valid = 1'b0;
    assign mx_flags = 5'd0;
    assign aux_idle = int_exec_idle;
    assign aux_raddr = int_exec_raddr;
    assign aux_we = int_exec_we;
    assign aux_waddr = int_exec_waddr;
    assign aux_wdata = int_exec_wdata;
    assign aux_wbe = int_exec_wbe;
    assign o_int_stream_ready = int_exec_stream_ready;
    assign o_int_final_read = int_exec_final_read;
    assign o_int_finishing = int_exec_finishing;
    assign o_crypto_stream_ready = crypto_stream_ready;
    assign o_crypto_final_read = crypto_final_read;
    assign o_flags_valid = fp_flags_valid;
    assign o_flags = fp_flags;
    logic unused_mx;
    assign unused_mx = &{1'b0, i_mx_valid, d_mx, mx_idle, mx_busy_q, mx_raddr, mx_we, mx_waddr,
                         mx_wdata, mx_wbe, mx_flags_valid, mx_flags};
  end
  if (Pair) begin : gen_pair_ports
    // One flop owns read ports 0..3 for a sharing FP instruction. Once
    // i_pair_fp is active, i_pair_yield suppresses int_exec_rd_slot_next
    // when FP asks for the next clock so FP wins fp_rd_grant_q on that edge and
    // i_pair_grant pauses the integer multiplier read for that clock (on the
    // initial FP join, if a dot already reserved that clock before pair_fp_q
    // makes yield effective, the first PRE request can wait once). Every other
    // clock belongs to the integer side, which also keeps write port 0 whenever
    // it writes.
    logic fp_rd_grant_q;
    // Clocks for which a complete FP register has waited for port 0.
    logic [5:0] starve_q;
    always_ff @(posedge i_clk) begin
      if (i_rst) begin
        fp_rd_grant_q <= 1'b0;
        starve_q <= '0;
      end else begin
        fp_rd_grant_q <= fp_rd_req_next && !int_exec_rd_slot_next;
        if (!(i_pair_fp && fp_we && !fp_wr_grant)) starve_q <= '0;
        else if (!starve_q[5]) starve_q <= starve_q + 6'd1;
      end
    end
    assign fp_rd_grant = fp_rd_grant_q;
    // Only the integer executor and group pipe can compete with a paired
    // FP write. Use their write controls directly. Waiting for aux_we
    // would put matrix ownership on the path through queue pop and context
    // release to the next read grant. Matrix still owns the physical ports
    // while busy, when there is no pair and neither side requests a slot.
    assign fp_wr_grant = !(int_exec_we || int_we);
    assign fp_rd_sel = i_pair_fp ? fp_rd_grant_q : !fp_idle;
    assign fp_wr_sel = i_pair_fp ? fp_wr_grant : !fp_idle;
    assign o_pair_starved = starve_q[5];
  end else begin : gen_exclusive_ports
    assign fp_rd_grant = 1'b1;
    assign fp_wr_grant = 1'b1;
    assign fp_rd_sel = !fp_idle;
    assign fp_wr_sel = !fp_idle;
    assign o_pair_starved = 1'b0;
    logic unused;
    assign unused = &{1'b0, int_exec_rd_slot_next, fp_rd_req_next};
  end
  // Echo ownership and the actual post-arbitration rows to the FP reader.
  assign fp_read_selected = crypto_idle && fp_rd_sel;
  assign rf_raddr[3:0] = !crypto_idle ? crypto_raddr :
      fp_rd_sel ? fp_raddr : aux_idle ? int_raddr : aux_raddr;
  assign rf_we[0] = !crypto_idle ? crypto_we : fp_wr_sel ? fp_we : aux_idle ? int_we : aux_we;
  assign rf_waddr[0] = !crypto_idle ? crypto_waddr :
      fp_wr_sel ? fp_waddr : aux_idle ? int_waddr : aux_waddr;
  // Each group of data and byte enables uses a local decode of the
  // arithmetic write port. Ownership follows the same priority as the
  // address even when the selected unit leaves its write slot empty.
  for (genvar g = 0; g < VLEN / 32; g++) begin : gen_write_group
`ifdef FROST_XILINX_PRIMS
    (* dont_touch = "yes" *)
`endif
    vec_write_group u_write_group (
        .i_crypto_idle(crypto_idle),
        .i_fp_sel(fp_wr_sel),
        .i_mx_idle(mx_idle),
        .i_exec_idle(int_exec_idle),
        .i_crypto({crypto_wbe[4*g+:4], crypto_wdata[32*g+:32]}),
        .i_fp({fp_wbe[4*g+:4], fp_wdata[32*g+:32]}),
        .i_mx({mx_wbe[4*g+:4], mx_wdata[32*g+:32]}),
        .i_exec({int_exec_wbe[4*g+:4], int_exec_wdata[32*g+:32]}),
        .i_group({int_wbe[4*g+:4], int_wdata[32*g+:32]}),
        .o_write({rf_wbe[0][4*g+:4], rf_wdata[0][32*g+:32]})
    );
  end

  // --------------------------------------------------------------------------
  // Pipelined group-ALU sequencer (Stage R): pre-decoded on seq_accept
  // --------------------------------------------------------------------------
  // One group is one register at the wider EEW. Each operand at the
  // narrower EEW advances by half a register. R1 and E0 retain the parity
  // of the issued group, including when a RAW stall delays the next one.
  typedef struct packed {
    logic expand_a;
    logic expand_b;
    logic sign_ext;
    logic narrow;
  } width_ctl_t;
  width_ctl_t d_width, seq_width_q, r1_width_q, e0_width_q;
  logic r1_high_q, e0_high_q, e1_high_q, e2_high_q;
  logic e1_narrow_q, e2_narrow_q, w_narrow_q;
  logic seq_valid_q, seq_started_q, seq_on_last_q;
  logic seq_ok_q, seq_no_body_q, seq_mask_dest_q, seq_unary_q;
  logic seq_use_scalar_q, seq_masked_q, seq_need_vs2_q, seq_need_vs1_q, seq_need_v0_q;
  vec_pkg::int_op_e seq_op_q;
  logic [4:0] seq_vd_q, r_vs2_addr_q, r_vs1_addr_q;
  logic [1:0] seq_sew_q;
  logic [2:0] seq_epr_shift_q;
  logic [3:0] seq_g_q, seq_last_g_q;
  logic [15:0] seq_vl_q, seq_vstart_q;
  logic [63:0] seq_scalar_q;
  logic [ 7:0] seq_wr_mask_q;
  logic [31:0] seq_rd_mask_q;

  // Pipeline stages aligned with rf_rdata_q and vec_int_lane:
  //   R  -> VRF read address presented (seq_*_q)
  //   R1 -> VRF output exiting BRAM, latched into rf_rdata_q on the R1->E0 edge
  //   E0 -> rf_rdata_q ready, presented to vec_int_lane
  //   E1 -> vec_int_lane stage 0 (s0)
  //   E2 -> vec_int_lane stage 1 (s1)
  //   W  -> vec_int_lane output valid (o_result / o_mask), writes VRF
  logic r1_valid_q, r1_mask_dest_q, r1_masked_q, r1_use_scalar_q, r1_first_q, r1_last_q;
  vec_pkg::int_op_e r1_op_q;
  logic [1:0] r1_sew_q;
  logic [4:0] r1_vd_reg_q;
  logic [15:0] r1_gbase_q, r1_vl_q, r1_vstart_q;
  logic [63:0] r1_scalar_q;

  logic e0_valid_q, e0_mask_dest_q, e0_masked_q, e0_use_scalar_q, e0_first_q, e0_last_q;
  vec_pkg::int_op_e e0_op_q;
  logic [1:0] e0_sew_q;
  logic [4:0] e0_vd_reg_q;
  logic [15:0] e0_gbase_q, e0_vl_q, e0_vstart_q;
  logic [63:0] e0_scalar_q;

  logic e1_valid_q, e1_mask_dest_q, e1_masked_q, e1_last_q;
  logic [1:0] e1_sew_q;
  logic [4:0] e1_vd_reg_q;
  logic [15:0] e1_gbase_q, e1_vl_q, e1_vstart_q;
  logic [Bytes-1:0] e1_gmask_q;

  logic e2_valid_q, e2_mask_dest_q, e2_last_q;
  logic [1:0] e2_sew_q;
  logic [4:0] e2_vd_reg_q;
  logic [15:0] e2_gbase_q;
  logic [Bytes-1:0] e2_act_q;

  logic w_valid_q, w_mask_dest_q, w_last_q;
  logic [1:0] w_sew_q;
  logic [4:0] w_vd_reg_q;
  logic [15:0] w_gbase_q;
  logic [Bytes-1:0] w_wbe_q;
  logic [VLEN-1:0] w_act_sh_q;

  logic mwr_pending_q;
  logic [4:0] mwr_vd_q;
  logic [VLEN-1:0] mres_q;

  // Pre-decode incoming group-ALU instruction (latched on seq_accept).
  wire [5:0] d_funct6 = i_insn[31:26];
  wire [2:0] d_funct3 = i_insn[14:12];
  wire d_vm_bit = i_insn[25];
  wire [4:0] d_vs2 = i_insn[24:20];
  wire [4:0] d_vs1 = i_insn[19:15];
  wire [4:0] d_vd = i_insn[11:7];

  wire d_whole = riscv_pkg::vector_whole_move_ok(i_insn);
  wire d_mixed = riscv_pkg::vector_mixed_alu_ok(i_insn);
  wire d_waddsub = d_mixed && ((d_funct3 == 2) || (d_funct3 == 6));
  assign d_width.expand_a = d_mixed && (d_waddsub ? !d_funct6[2] : (d_funct6 == 6'h35));
  assign d_width.expand_b = d_mixed;
  assign d_width.sign_ext = d_waddsub && d_funct6[0];
  assign d_width.narrow   = d_mixed && !d_waddsub && (d_funct6 != 6'h35);

  logic d_ok, d_mask_dest, d_unary, d_uimm, d_imm6;
  vec_pkg::int_op_e d_op;
  always_comb begin
    d_ok = 1'b0;
    d_op = vec_pkg::VI_ADD;
    d_mask_dest = 1'b0;
    d_unary = 1'b0;
    d_uimm = 1'b0;
    d_imm6 = 1'b0;
    if (i_insn[6:0] == 7'b1010111) begin
      if (d_mixed) begin
        d_ok   = 1'b1;
        d_uimm = 1'b1;
        if (d_waddsub) d_op = d_funct6[1] ? vec_pkg::VI_SUB : vec_pkg::VI_ADD;
        else if (d_width.narrow) d_op = d_funct6[0] ? vec_pkg::VI_SRA : vec_pkg::VI_SRL;
        else d_op = vec_pkg::VI_SLL;
      end else if (d_funct3 == 3'b000 || d_funct3 == 3'b100 || d_funct3 == 3'b011) begin
        d_ok = 1'b1;
        unique casez (d_funct6)
          6'b000000: d_op = vec_pkg::VI_ADD;
          6'b000001: d_op = vec_pkg::VI_ANDN;
          6'b000010: d_op = vec_pkg::VI_SUB;
          6'b000011: d_op = vec_pkg::VI_RSUB;
          6'b000100: d_op = vec_pkg::VI_MINU;
          6'b000101: d_op = vec_pkg::VI_MIN;
          6'b000110: d_op = vec_pkg::VI_MAXU;
          6'b000111: d_op = vec_pkg::VI_MAX;
          6'b001001: d_op = vec_pkg::VI_AND;
          6'b001010: d_op = vec_pkg::VI_OR;
          6'b001011: d_op = vec_pkg::VI_XOR;
          6'b010100: begin
            d_op   = vec_pkg::VI_ROR;
            d_uimm = 1'b1;
          end
          6'b010101: begin
            // vrol.vv/.vx; with .vi it is vror.vi with imm[5] set
            d_op   = (d_funct3 == 3'b011) ? vec_pkg::VI_ROR : vec_pkg::VI_ROL;
            d_uimm = 1'b1;
            d_imm6 = (d_funct3 == 3'b011);
          end
          6'b010111: d_op = d_vm_bit ? vec_pkg::VI_MV : vec_pkg::VI_MERGE;
          6'b011000: d_op = vec_pkg::VI_MSEQ;
          6'b011001: d_op = vec_pkg::VI_MSNE;
          6'b011010: d_op = vec_pkg::VI_MSLTU;
          6'b011011: d_op = vec_pkg::VI_MSLT;
          6'b011100: d_op = vec_pkg::VI_MSLEU;
          6'b011101: d_op = vec_pkg::VI_MSLE;
          6'b011110: d_op = vec_pkg::VI_MSGTU;
          6'b011111: d_op = vec_pkg::VI_MSGT;
          6'b100101: begin
            d_op   = vec_pkg::VI_SLL;
            d_uimm = 1'b1;
          end
          6'h27: begin
            d_op = vec_pkg::VI_MV;
            d_ok = d_whole;
          end
          6'b101000: begin
            d_op   = vec_pkg::VI_SRL;
            d_uimm = 1'b1;
          end
          6'b101001: begin
            d_op   = vec_pkg::VI_SRA;
            d_uimm = 1'b1;
          end
          default:   d_ok = 1'b0;
        endcase
        d_mask_dest = (d_funct6[5:3] == 3'b011);
        if (d_funct6 == 6'b010100 && d_funct3 == 3'b011) d_imm6 = 1'b0;
      end else if (d_funct3 == 3'b010 && d_funct6 == 6'b010010) begin
        d_unary = 1'b1;
        d_ok = 1'b1;
        unique case (d_vs1)
          5'b01000: d_op = vec_pkg::VI_BREV8;
          5'b01001: d_op = vec_pkg::VI_REV8;
          5'b01010: d_op = vec_pkg::VI_BREV;
          5'b01100: d_op = vec_pkg::VI_CLZ;
          5'b01101: d_op = vec_pkg::VI_CTZ;
          5'b01110: d_op = vec_pkg::VI_CPOP;
          default:  d_ok = 1'b0;
        endcase
      end
    end
  end

  logic d_use_scalar, d_masked, d_merge;
  assign d_use_scalar = (d_funct3 == 3'b100) || (d_funct3 == 3'b110) ||
      (d_funct3 == 3'b011 && !d_whole);
  // vmerge reads v0 as its select and writes every body element.
  assign d_masked = !d_vm_bit && !(d_op == vec_pkg::VI_MERGE);
  assign d_merge = (d_op == vec_pkg::VI_MERGE);

  function automatic logic [63:0] replicate(input logic [63:0] x, input logic [1:0] sew);
    unique case (sew)
      2'd0: replicate = {8{x[7:0]}};
      2'd1: replicate = {4{x[15:0]}};
      2'd2: replicate = {2{x[31:0]}};
      default: replicate = x;
    endcase
  endfunction

  logic [63:0] d_scalar_raw, d_scalar_rep;
  always_comb begin
    if (d_funct3 == 3'b011) begin
      if (d_uimm) d_scalar_raw = 64'({d_imm6 ? i_insn[26] : 1'b0, i_insn[19:15]});
      else d_scalar_raw = {{59{i_insn[19]}}, i_insn[19:15]};
    end else begin
      d_scalar_raw = i_rs1;
    end
    d_scalar_rep = replicate(d_scalar_raw, i_vsew[1:0]);
  end

  // Active register-group range for [i_vstart, i_vl), precomputed for seq_accept.
  logic [1:0] d_lane_sew;
  logic [3:0] d_groups, d_eff_last_g;
  logic [ 2:0] d_epr_shift;
  logic [15:0] d_first_g_raw;
  logic [4:0] d_vs2_init, d_vs1_init;
  logic d_no_body;
  // Legality excludes mixed-width e64 and m8. A fractional group fits
  // in one wide word. vl bounds the used fraction of that word.
  assign d_lane_sew = i_vsew[1:0] + 2'(d_mixed);
  assign d_groups = i_vlmul[2] ? 4'd1 : ((d_mixed ? 4'd2 : 4'd1) << i_vlmul[1:0]);
  assign d_epr_shift = 3'(ByteBits) - {1'b0, d_lane_sew};
  assign d_first_g_raw = i_vstart >> d_epr_shift;
  // For a whole move every register through nr is full. The ordinary
  // prestart byte enables apply in the first register, even with vl = 0.
  assign d_no_body = d_whole ? (d_first_g_raw > 16'(d_vs1)) :
      (i_vl == 16'd0) || (i_vstart >= i_vl) || (d_first_g_raw >= {12'd0, d_groups});
  assign d_vs2_init = d_vs2 + 5'(d_first_g_raw[3:0] >> d_width.expand_a);
  assign d_vs1_init = d_vs1 + 5'(d_first_g_raw[3:0] >> d_width.expand_b);
  // Registered write mask of pipeline tail stages (E0, E1, E2, W and compare
  // MWR), updated each cycle from the previous stages' flops so RAW hazard
  // checks only combine this registered mask with stage R1. Because vec_vrf
  // reads return pre-edge data, a register stays hazardous through W.
  // The final compare tag also covers E2 and W before MWR. Earlier
  // pieces do not block reads by later groups of the same comparison.
  logic [31:0] pipe_tail_wr_mask_d, pipe_tail_wr_mask_q, pipe_wr_mask;
  always_comb begin
    pipe_tail_wr_mask_d = 32'd0;
    if (r1_valid_q && !r1_mask_dest_q) pipe_tail_wr_mask_d[r1_vd_reg_q] = 1'b1;
    if (e0_valid_q && !e0_mask_dest_q) pipe_tail_wr_mask_d[e0_vd_reg_q] = 1'b1;
    if (e1_valid_q && (!e1_mask_dest_q || e1_last_q)) pipe_tail_wr_mask_d[e1_vd_reg_q] = 1'b1;
    if (e2_valid_q && (!e2_mask_dest_q || e2_last_q)) pipe_tail_wr_mask_d[e2_vd_reg_q] = 1'b1;
    if (w_valid_q && w_mask_dest_q && w_last_q) pipe_tail_wr_mask_d[w_vd_reg_q] = 1'b1;
  end
  always_comb begin
    pipe_wr_mask = pipe_tail_wr_mask_q;
    if (r1_valid_q && !r1_mask_dest_q) pipe_wr_mask[r1_vd_reg_q] = 1'b1;
  end

  // Reserve each compare destination from the first issue, even before
  // the last group reaches the local hazard mask.
  logic [31:0] cmp_wr_mask, seq_wr_mask;
  logic [7:0] d_wr_mask;
  always_comb begin
    cmp_wr_mask = 32'd0;
    if (r1_valid_q && r1_mask_dest_q) cmp_wr_mask[r1_vd_reg_q] = 1'b1;
    if (e0_valid_q && e0_mask_dest_q) cmp_wr_mask[e0_vd_reg_q] = 1'b1;
    if (e1_valid_q && e1_mask_dest_q) cmp_wr_mask[e1_vd_reg_q] = 1'b1;
    if (e2_valid_q && e2_mask_dest_q) cmp_wr_mask[e2_vd_reg_q] = 1'b1;
    if (w_valid_q && w_mask_dest_q) cmp_wr_mask[w_vd_reg_q] = 1'b1;
  end
  // The last body element lies in group (vl - 1) >> shift. Every element
  // width splits vl at its own group size into {more, group, rest}, so
  // that group is at most one below the group field and needs neither a
  // full decrement nor a shifter. With more set it is at least 7, the
  // highest group there is. With vl = 0 the decrement wraps, and the
  // group field alone wraps to 7 as well.
  (* keep = "true" *) logic [3:0][2:0] body_last_by_width;
  (* keep = "true" *) logic [3:0] body_past_by_width;
  for (genvar w = 0; w < 4; w++) begin : gen_body_last
    localparam int unsigned Shift = ByteBits - w;
    wire [2:0] group = i_vl[Shift+:3];
    wire rest = |i_vl[Shift-1:0];
    assign body_last_by_width[w] = group - 3'(!rest);
    assign body_past_by_width[w] = |i_vl[15:Shift+3];
  end
  // Compute the group range and the possible relative write masks from the
  // vector configuration and the restart point. Only the final selection
  // depends on instruction decode. A whole move uses vs1 as its
  // last group and cannot be a mixed-width operation.
  (* keep = "true" *) logic [7:0] ordinary_mask, wide_mask, narrow_mask, whole_mask;
  logic [1:0][3:0] range_last;
  // The first group is also the last one.
  logic [1:0] range_single;
  logic whole_single;
  for (genvar m = 0; m < 2; m++) begin : gen_write_range
    localparam logic [3:0] Base = m == 0 ? 4'd1 : 4'd2;
    wire [1:0] sew = i_vsew[1:0] + 2'(m);
    wire [2:0] shift = 3'(ByteBits) - {1'b0, sew};
    wire [3:0] first = 4'(i_vstart >> shift);
    // limit is 0, 1, 3 or 7. The reserved mixed-width m8 wraps the group
    // count to zero, and its range always ends at 15.
    wire [3:0] limit = i_vlmul[2] ? 4'd0 : (Base << i_vlmul[1:0]) - 4'd1;
    wire unlimited = limit[3];
    wire [2:0] body_last = body_last_by_width[sew];
    wire body_past = body_past_by_width[sew];
    // reaches[i]: the range does not end before group i.
    logic [7:0] reaches;
    always_comb begin
      for (int i = 0; i < 8; i++) begin
        reaches[i] = unlimited || (4'(i) <= limit && (body_past || body_last >= 3'(i)));
      end
    end
    assign range_last[m] = limit &
        ({1'b0, body_last} | {4{unlimited || body_past || |(body_last & ~limit[2:0])}});
    assign range_single[m] =
        (first == limit && (unlimited || body_past || body_last >= first[2:0])) ||
        (first < limit && !unlimited && !body_past && body_last == first[2:0]);
    if (m == 0) begin : gen_ordinary
      always_comb begin
        for (int i = 0; i < 8; i++) begin
          ordinary_mask[i] = 4'(i) >= first && reaches[i];
          whole_mask[i] = 4'(i) >= first && 4'(i) <= d_vs1[3:0];
        end
      end
      assign whole_single = first == d_vs1[3:0];
    end else begin : gen_mixed
      // A narrowing destination holds groups 2 * i and 2 * i + 1 in offset i.
      always_comb begin
        for (int i = 0; i < 8; i++) begin
          wide_mask[i]   = 4'(i) >= first && reaches[i];
          narrow_mask[i] = 4'(i) >= (first >> 1) && (i < 4 ? reaches[(2*i)%8] : unlimited);
        end
      end
    end
  end
  assign d_eff_last_g = d_whole ? d_vs1[3:0] : range_last[d_mixed];
  wire d_single = d_whole ? whole_single : range_single[d_mixed];
  assign d_wr_mask = d_mask_dest ? 8'h01 : d_whole ? whole_mask :
      d_width.narrow ? narrow_mask : d_mixed ? wide_mask : ordinary_mask;
  always_comb begin
    seq_wr_mask = 32'd0;
    for (int i = 0; i < 8; i++) seq_wr_mask[5'(seq_vd_q+5'(i))] = seq_wr_mask_q[i];
  end
  assign o_wr_mask = pipe_wr_mask | cmp_wr_mask | fp_wr_mask |
      ((seq_valid_q && seq_ok_q && !seq_no_body_q) ? seq_wr_mask : 32'd0);
  // Every group-ALU source, v0 and old-destination read happens in stage R
  // while the sequencer holds the instruction; the edge that retires its last
  // group samples the last read address, so that reservation ends with
  // seq_valid_q. Live FP contexts export their union read/write masks through
  // fp_rw_mask until each context drains. With vec_pkg::FpSumUnit a context
  // that has read its sources exports only its writes.
  assign o_rd_mask = fp_rw_mask | (seq_valid_q ? seq_rd_mask_q : 32'd0);

  // Registered source read addresses for the current sequencer group.
  assign int_raddr[0] = r_vs2_addr_q;
  assign int_raddr[1] = r_vs1_addr_q;
  assign int_raddr[2] = seq_vd_q;
  assign int_raddr[3] = 5'd0;

  // Check the registered tail mask and the R1 tag in parallel. Only a
  // compare also reads the old destination to merge its result bits.
  logic r1_writes, source_raw_hazard, raw_hazard;
  assign r1_writes = r1_valid_q && !r1_mask_dest_q;
  assign source_raw_hazard = (seq_need_vs2_q && pipe_tail_wr_mask_q[r_vs2_addr_q]) ||
      (seq_need_vs1_q && pipe_tail_wr_mask_q[r_vs1_addr_q]) ||
      (seq_need_v0_q && pipe_tail_wr_mask_q[0]) ||
      (r1_writes && ((seq_need_vs2_q && r1_vd_reg_q == r_vs2_addr_q) ||
                     (seq_need_vs1_q && r1_vd_reg_q == r_vs1_addr_q) ||
                     (seq_need_v0_q && r1_vd_reg_q == 5'd0)));
  assign raw_hazard = source_raw_hazard || (seq_mask_dest_q &&
      (pipe_tail_wr_mask_q[seq_vd_q] || (r1_writes && r1_vd_reg_q == seq_vd_q)));

  logic grp_pipe_busy, cmp_in_flight, seq_has_body, seq_issue_fire, seq_accept;
  assign grp_pipe_busy = r1_valid_q || e0_valid_q || e1_valid_q || e2_valid_q ||
      w_valid_q || mwr_pending_q;
  // Once the last compare group reaches E1, accept the next setup.
  // Its first R can meet E2, when the final tag is already in the RAW
  // mask. Its E0 can seed mres_q at MWR, which reads the older value.
  // A peer sharing the engine still waits for every compare stage.
  assign cmp_in_flight = (seq_valid_q && seq_mask_dest_q) || (r1_valid_q && r1_mask_dest_q) ||
      (e0_valid_q && e0_mask_dest_q);
  assign seq_has_body = seq_valid_q && seq_ok_q && !seq_no_body_q;
  assign seq_issue_fire = seq_has_body && !raw_hazard;

  // Observation only. A body which did not reach R1 was RAW blocked.
  // Reconstruct this after the edge, away from the launch enables.
  logic pmu_body_q;
  always_ff @(posedge i_clk) pmu_body_q <= !i_rst && seq_has_body;
  assign o_pmu_raw = pmu_body_q && !r1_valid_q;
  assign o_pmu_beats[1] = (e2_valid_q && (|e2_act_q)) || pmu_integer;
  assign o_pmu_busy = {!crypto_idle, !fp_idle, !aux_idle, seq_valid_q || grp_pipe_busy};
  assign o_pmu_cmp = cmp_in_flight;
  assign o_pmu_iter = pmu_iter || pmu_refill;
  assign o_pmu_concurrent = &rf_we;

  assign o_aux_idle = aux_idle;
  assign o_fp_idle = fp_idle;
  assign o_crypto_idle = crypto_idle;
  assign o_seq_empty = !seq_valid_q;
  assign o_group_empty = !seq_valid_q && !grp_pipe_busy;
  assign o_no_compare = !cmp_in_flight && !(e1_valid_q && e1_mask_dest_q) &&
      !(e2_valid_q && e2_mask_dest_q) && !(w_valid_q && w_mask_dest_q) && !mwr_pending_q;
  // An idle FP executor with registered hazards accepts any instruction.
  assign o_pair_fp_ready = Pair && fp_idle && crypto_idle && o_group_empty;

  assign o_fp_ready = !seq_valid_q && !grp_pipe_busy && aux_idle && crypto_idle && fp_ready;
  assign o_idle = !seq_valid_q && !grp_pipe_busy && aux_idle && fp_idle && crypto_idle;
  // A compare in the sequencer blocks replacement via cmp_in_flight. Check
  // just the last group's sources here, independently of the R1 data enable.
  assign o_grp_ready = aux_idle && fp_idle && crypto_idle && !cmp_in_flight &&
      (!seq_has_body || (seq_on_last_q && !source_raw_hazard));
  assign seq_accept = SPLIT_ISSUE ? i_valid :
      (i_valid && o_grp_ready && !d_extra && !d_fp && !d_crypto && !d_mx);

  // --------------------------------------------------------------------------
  // Stage E0 -> vec_int_lane instances -> Stage W
  // --------------------------------------------------------------------------
  // Expand 32 contiguous input bits per lane before the lane's input
  // register. The existing adder and shifter then operate at 2*SEW, so
  // their carry boundaries and shift-amount masks are the wide ones.
  function automatic logic [63:0] expand_half(input logic [31:0] x, input logic [1:0] width,
                                              input logic sign_ext);
    case (width)
      2'd1:
      for (int i = 0; i < 4; i++) expand_half[16*i+:16] = {{8{sign_ext && x[8*i+7]}}, x[8*i+:8]};
      2'd2:
      for (int i = 0; i < 2; i++)
      expand_half[32*i+:32] = {{16{sign_ext && x[16*i+15]}}, x[16*i+:16]};
      default: expand_half = {{32{sign_ext && x[31]}}, x};
    endcase
  endfunction

  logic [VLEN/2-1:0] half_a, half_b, packed_shift;
  assign half_a = e0_high_q ? rf_rdata_q[0][VLEN-1:VLEN/2] : rf_rdata_q[0][VLEN/2-1:0];
  assign half_b = e0_high_q ? rf_rdata_q[1][VLEN-1:VLEN/2] : rf_rdata_q[1][VLEN/2-1:0];
  logic [Lanes-1:0] lane_ovalid;
  logic [Lanes-1:0][63:0] lane_a, lane_b, lane_res;
  logic [Lanes-1:0][7:0] lane_min, lane_mout;
  logic [VLEN-1:0] e0_gmask_full;
  // Only the low Bytes mask bits feed the lanes and E1. Select whole
  // chunks first so the final shift needs at most 2*Bytes-1 input bits.
  // Keep the high offset bits so a shift past the register returns zero.
  logic [VLEN-1:0] e0_mask_window;
  assign e0_mask_window = rf_rdata_q[3] >> {e0_gbase_q[15:ByteBits], {ByteBits{1'b0}}};
  assign e0_gmask_full  = e0_mask_window >> e0_gbase_q[ByteBits-1:0];

  always_comb begin
    for (int l = 0; l < Lanes; l++) begin
      lane_a[l] = e0_width_q.expand_a ?
          expand_half(half_a[32*l+:32], e0_sew_q, e0_width_q.sign_ext) : rf_rdata_q[0][64*l+:64];
      lane_b[l] = e0_use_scalar_q ? e0_scalar_q : rf_rdata_q[1][64*l+:64];
      if (e0_width_q.expand_b)
        lane_b[l] = expand_half(
          e0_use_scalar_q ? e0_scalar_q[31:0] : half_b[32*l+:32], e0_sew_q, e0_width_q.sign_ext
        );
      unique case (e0_sew_q)
        2'd0: lane_min[l] = e0_gmask_full[8*l+:8];
        2'd1: lane_min[l] = 8'(e0_gmask_full[4*l+:4]);
        2'd2: lane_min[l] = 8'(e0_gmask_full[2*l+:2]);
        default: lane_min[l] = 8'(e0_gmask_full[l]);
      endcase
    end
  end

  for (genvar l = 0; l < Lanes; l++) begin : gen_lanes
    vec_int_lane u_lane (
        .i_clk   (i_clk),
        .i_rst   (i_rst),
        .i_valid (e0_valid_q),
        .i_op    (e0_op_q),
        .i_sew   (vec_pkg::sew_e'(e0_sew_q)),
        .i_a     (lane_a[l]),
        .i_b     (lane_b[l]),
        .i_mask  (lane_min[l]),
        .o_valid (lane_ovalid[l]),
        .o_result(lane_res[l]),
        .o_narrow(packed_shift[32*l+:32]),
        .o_mask  (lane_mout[l])
    );
  end

  // Active body elements computed in E1 -> registered into E2.
  logic [Bytes-1:0] e2_act_d;
  always_comb begin
    for (int k = 0; k < Bytes; k++) begin
      logic [15:0] e;
      e = e1_gbase_q + 16'(k);
      e2_act_d[k] = (16'(k) < (16'(Bytes) >> e1_sew_q)) && (e < e1_vl_q) && (e >= e1_vstart_q) &&
          (!e1_masked_q || e1_gmask_q[k]);
    end
  end

  // Per-byte write enables and shifted compare mask computed in E2 -> W.
  logic [Bytes-1:0] w_wbe_d, wide_be;
  logic [VLEN-1:0] w_act_sh_d;
  always_comb begin
    // Keep the byte index unsigned. A size cast keeps its operand's sign, so
    // for 8-bit elements an int would index the upper bytes with negatives.
    for (int unsigned b = 0; b < Bytes; b++) wide_be[b] = e2_act_q[ByteBits'(b>>e2_sew_q)];
    // Every pair of wide bytes maps to one packed byte. The other
    // destination half is undisturbed, including on an in-place shift.
    w_wbe_d = wide_be;
    if (e2_narrow_q) begin
      for (int b = 0; b < Bytes / 2; b++) begin
        w_wbe_d[b] = !e2_high_q && wide_be[2*b];
        w_wbe_d[b+Bytes/2] = e2_high_q && wide_be[2*b];
      end
    end
    w_act_sh_d = VLEN'(e2_act_q) << e2_gbase_q;
  end

  // Compare results of group g in Stage W, element k at bit k.
  logic [VLEN-1:0] gcmp, lane_res_vec;
  always_comb begin
    gcmp = '0;
    for (int l = 0; l < Lanes; l++) begin
      lane_res_vec[64*l+:64] = lane_res[l];
      unique case (w_sew_q)
        2'd0: gcmp[8*l+:8] = lane_mout[l];
        2'd1: gcmp[4*l+:4] = lane_mout[l][3:0];
        2'd2: gcmp[2*l+:2] = lane_mout[l][1:0];
        default: gcmp[l] = lane_mout[l][0];
      endcase
    end
  end

  // Control pipeline valid flags (reset-bearing flops only).
  always_ff @(posedge i_clk) begin
    if (i_rst) begin
      seq_valid_q         <= 1'b0;
      seq_started_q       <= 1'b0;
      r1_valid_q          <= 1'b0;
      e0_valid_q          <= 1'b0;
      e1_valid_q          <= 1'b0;
      e2_valid_q          <= 1'b0;
      w_valid_q           <= 1'b0;
      mwr_pending_q       <= 1'b0;
      pipe_tail_wr_mask_q <= 32'd0;
      o_unsupported       <= 1'b0;
    end else begin
      o_unsupported       <= seq_valid_q && !seq_ok_q;
      pipe_tail_wr_mask_q <= pipe_tail_wr_mask_d;

      // Sequencer control (Stage R)
      if (seq_accept) begin
        seq_valid_q   <= 1'b1;
        seq_started_q <= 1'b0;
      end else if (seq_valid_q) begin
        if (!seq_ok_q || seq_no_body_q) begin
          seq_valid_q   <= 1'b0;
          seq_started_q <= 1'b0;
        end else if (seq_issue_fire) begin
          if (seq_on_last_q) begin
            seq_valid_q   <= 1'b0;
            seq_started_q <= 1'b0;
          end else begin
            seq_started_q <= 1'b1;
          end
        end
      end

      r1_valid_q <= seq_issue_fire;
      e0_valid_q <= r1_valid_q;
      e1_valid_q <= e0_valid_q;
      e2_valid_q <= e1_valid_q;
      w_valid_q  <= e2_valid_q;

      if (mwr_pending_q) mwr_pending_q <= 1'b0;
      if (w_valid_q && w_mask_dest_q && w_last_q) mwr_pending_q <= 1'b1;
    end
  end

  // Reset-free pipeline and sequencer datapath latches (CE-only, no i_rst).
  always_ff @(posedge i_clk) begin
    if (seq_accept) begin
      seq_ok_q         <= d_ok;
      seq_no_body_q    <= d_no_body;
      seq_mask_dest_q  <= d_mask_dest;
      seq_unary_q      <= d_unary;
      seq_use_scalar_q <= d_use_scalar;
      seq_masked_q     <= d_masked;
      seq_need_vs2_q   <= (d_op != vec_pkg::VI_MV);
      seq_need_vs1_q   <= !d_use_scalar && !d_unary;
      seq_need_v0_q    <= d_masked || d_merge;
      seq_op_q         <= d_op;
      seq_vd_q         <= d_vd;
      seq_sew_q        <= d_lane_sew;
      seq_width_q      <= d_width;
      seq_epr_shift_q  <= d_epr_shift;
      seq_last_g_q     <= d_eff_last_g;
      seq_vl_q         <= d_whole ? ((16'(d_vs1) + 16'd1) << d_epr_shift) : i_vl;
      seq_vstart_q     <= i_vstart;
      seq_scalar_q     <= d_scalar_rep;
      seq_wr_mask_q    <= d_wr_mask;
      seq_rd_mask_q    <= i_rd_mask;
      seq_g_q          <= d_first_g_raw[3:0];
      seq_on_last_q    <= d_single;
      r_vs2_addr_q     <= (d_op == vec_pkg::VI_MV) ? d_vs2 : d_vs2_init;
      // VI_MV copies lane B. Feed vs2 through that port and its RAW check.
      r_vs1_addr_q     <= d_whole ? d_vs2_init : d_unary ? d_vs2 : d_vs1_init;
    end else if (seq_issue_fire) begin
      seq_g_q       <= seq_g_q + 4'd1;
      seq_on_last_q <= ((seq_g_q + 4'd1) == seq_last_g_q);
      if (seq_need_vs2_q && (!seq_width_q.expand_a || seq_g_q[0]))
        r_vs2_addr_q <= r_vs2_addr_q + 5'd1;
      if (!seq_unary_q && (!seq_width_q.expand_b || seq_g_q[0]))
        r_vs1_addr_q <= r_vs1_addr_q + 5'd1;
    end

    // Stage R -> R1
    if (seq_issue_fire) begin
      r1_op_q <= seq_op_q;
      r1_sew_q <= seq_sew_q;
      r1_mask_dest_q <= seq_mask_dest_q;
      r1_masked_q <= seq_masked_q;
      r1_use_scalar_q <= seq_use_scalar_q;
      r1_first_q <= !seq_started_q;
      r1_last_q <= seq_on_last_q;
      r1_width_q <= seq_width_q;
      r1_high_q <= seq_g_q[0];
      r1_vd_reg_q <= seq_mask_dest_q ? seq_vd_q : (seq_vd_q + 5'(seq_g_q >> seq_width_q.narrow));
      r1_gbase_q <= {12'd0, seq_g_q} << seq_epr_shift_q;
      r1_vl_q <= seq_vl_q;
      r1_vstart_q <= seq_vstart_q;
      r1_scalar_q <= seq_scalar_q;
    end

    // Stage R1 -> E0
    if (r1_valid_q) begin
      e0_width_q      <= r1_width_q;
      e0_high_q       <= r1_high_q;
      e0_op_q         <= r1_op_q;
      e0_sew_q        <= r1_sew_q;
      e0_mask_dest_q  <= r1_mask_dest_q;
      e0_masked_q     <= r1_masked_q;
      e0_use_scalar_q <= r1_use_scalar_q;
      e0_first_q      <= r1_first_q;
      e0_last_q       <= r1_last_q;
      e0_vd_reg_q     <= r1_vd_reg_q;
      e0_gbase_q      <= r1_gbase_q;
      e0_vl_q         <= r1_vl_q;
      e0_vstart_q     <= r1_vstart_q;
      e0_scalar_q     <= r1_scalar_q;
    end

    // Stage E0 -> E1 (aligned with vec_int_lane s0)
    if (e0_valid_q) begin
      e1_narrow_q    <= e0_width_q.narrow;
      e1_high_q      <= e0_high_q;
      e1_sew_q       <= e0_sew_q;
      e1_mask_dest_q <= e0_mask_dest_q;
      e1_masked_q    <= e0_masked_q;
      e1_last_q      <= e0_last_q;
      e1_vd_reg_q    <= e0_vd_reg_q;
      e1_gbase_q     <= e0_gbase_q;
      e1_vl_q        <= e0_vl_q;
      e1_vstart_q    <= e0_vstart_q;
      e1_gmask_q     <= e0_gmask_full[Bytes-1:0];
      if (e0_mask_dest_q && e0_first_q) mres_q <= rf_rdata_q[2];
    end

    // Stage E1 -> E2 (aligned with vec_int_lane s1)
    if (e1_valid_q) begin
      e2_narrow_q    <= e1_narrow_q;
      e2_high_q      <= e1_high_q;
      e2_sew_q       <= e1_sew_q;
      e2_mask_dest_q <= e1_mask_dest_q;
      e2_last_q      <= e1_last_q;
      e2_vd_reg_q    <= e1_vd_reg_q;
      e2_gbase_q     <= e1_gbase_q;
      e2_act_q       <= e2_act_d;
    end

    // Stage E2 -> W (aligned with vec_int_lane o_valid)
    if (e2_valid_q) begin
      w_narrow_q    <= e2_narrow_q;
      w_sew_q       <= e2_sew_q;
      w_mask_dest_q <= e2_mask_dest_q;
      w_last_q      <= e2_last_q;
      w_vd_reg_q    <= e2_vd_reg_q;
      w_gbase_q     <= e2_gbase_q;
      w_wbe_q       <= w_wbe_d;
      w_act_sh_q    <= w_act_sh_d;
    end

    // Stage W -> compare mask accumulate and MWR
    if (w_valid_q && w_mask_dest_q) begin
      mres_q <= (mres_q & ~w_act_sh_q) | ((gcmp << w_gbase_q) & w_act_sh_q);
      if (w_last_q) mwr_vd_q <= w_vd_reg_q;
    end
  end

  // Group-ALU VRF writes, driven directly from registered lane/mask outputs.
  always_comb begin
    int_we = 1'b0;
    int_waddr = w_vd_reg_q;
    int_wdata = w_narrow_q ? {2{packed_shift}} : lane_res_vec;
    int_wbe = w_wbe_q;
    if (mwr_pending_q) begin
      int_we    = 1'b1;
      int_waddr = mwr_vd_q;
      int_wdata = mres_q;
      int_wbe   = '1;
    end else if (w_valid_q && !w_mask_dest_q) begin
      int_we = 1'b1;
    end
  end

`ifndef SYNTHESIS
`ifndef FORMAL
  // Register file port 0 and the read ports belong to whichever executor is
  // busy, so at most one may be. The exception is an FP instruction that
  // shares them with either the integer executor or the group pipeline.
  logic [31:0] exp_tail_wr_mask;
  logic [7:0] exp_seq_wr_mask;
  wire [15:0] exp_last_raw = (i_vl - 16'd1) >> d_epr_shift;
  wire  [ 3:0] exp_last_g = d_whole ? d_vs1[3:0] :
      exp_last_raw >= {12'd0, d_groups} ? d_groups - 4'd1 : exp_last_raw[3:0];
  always_comb begin
    exp_tail_wr_mask = 32'd0;
    if (e0_valid_q && !e0_mask_dest_q) exp_tail_wr_mask[e0_vd_reg_q] = 1'b1;
    if (e1_valid_q && !e1_mask_dest_q) exp_tail_wr_mask[e1_vd_reg_q] = 1'b1;
    if (e2_valid_q && (!e2_mask_dest_q || e2_last_q)) exp_tail_wr_mask[e2_vd_reg_q] = 1'b1;
    if (w_valid_q && (!w_mask_dest_q || w_last_q)) exp_tail_wr_mask[w_vd_reg_q] = 1'b1;
    if (mwr_pending_q) exp_tail_wr_mask[mwr_vd_q] = 1'b1;
    for (int i = 0; i < 8; i++) begin
      exp_seq_wr_mask[i] = d_mask_dest ? i == 0 :
          (4'(i) >= (d_first_g_raw[3:0] >> d_width.narrow) &&
           4'(i) <= (exp_last_g >> d_width.narrow));
    end
  end
  logic eng_reset_seen_q = 1'b0;
  always @(posedge i_clk) begin
    if (i_rst) eng_reset_seen_q <= 1'b1;
    if (eng_reset_seen_q && !i_rst) begin
      // An unmasked operation may read an unwritten mask register.
      if (e0_valid_q && ((^rf_rdata_q[3]) !== 1'bx)) begin
        p_group_mask_window : assert (e0_gmask_full === (rf_rdata_q[3] >> e0_gbase_q));
      end
      // Disabled bytes may carry unspecified data.
      if (rf_we[0]) begin
        p_write_groups_match :
        assert ({rf_wbe[0], rf_wdata[0]} ===
            (!crypto_idle ? {crypto_wbe, crypto_wdata} : fp_wr_sel ? {fp_wbe, fp_wdata} :
             aux_idle ? {int_wbe, int_wdata} : {aux_wbe, aux_wdata}));
      end
      // Check all eight relative offsets against the decoded group range.
      // One assertion outside the loop keeps its name unique for the readers
      // that unroll procedural loops.
      if (seq_accept) begin
        p_seq_write_range : assert (d_wr_mask == exp_seq_wr_mask);
      end
      assert ($onehot0(
          {seq_valid_q || grp_pipe_busy, !aux_idle, !fp_idle, !crypto_idle}
      ) || (Pair && i_pair_fp && crypto_idle && !fp_idle && (aux_idle || o_group_empty)))
      else
        $error(
            "vec_engine: executors busy at once: group %0b, integer %0b, FP %0b, crypto %0b",
            seq_valid_q || grp_pipe_busy,
            !aux_idle,
            !fp_idle,
            !crypto_idle
        );
      assert (!(!int_exec_idle && !mx_idle))
      else $error("vec_engine: integer and matrix executors busy at once");
      if (ZvvmComputeEnabled) begin
        if (mx_busy_q) begin
          p_mx_ports :
          assert (o_group_empty && fp_idle && crypto_idle && !i_pair_fp &&
                               rf_raddr[3:0] == mx_raddr && rf_we[0] == mx_we);
          p_mx_exclusive :
          assert (!(o_int_stream_ready || o_int_final_read || o_int_finishing ||
                                     o_crypto_stream_ready || o_crypto_final_read));
        end
        if (mx_we) begin
          p_mx_result :
          assert (mx_busy_q && rf_we[0] &&
              {rf_waddr[0], rf_wbe[0], rf_wdata[0]} === {mx_waddr, mx_wbe, mx_wdata});
        end
        p_mx_flags_owner : assert (!(mx_flags_valid && fp_flags_valid));
      end
      assert (w_valid_q == lane_ovalid[0])
      else $error("vec_engine: stage W valid %0b != lane o_valid %0b", w_valid_q, lane_ovalid[0]);
      assert (!(mwr_pending_q && w_valid_q))
      else $error("vec_engine: compare MWR collided with Stage W");
      assert (pipe_tail_wr_mask_q == exp_tail_wr_mask)
      else
        $error(
            "vec_engine: pipe_tail_wr_mask_q %08x != expected %08x",
            pipe_tail_wr_mask_q,
            exp_tail_wr_mask
        );
      // A caller that reserves registers (vec_unit) names every register a
      // group actually reads in stage R.
      assert (!seq_issue_fire || (seq_rd_mask_q == 32'd0) ||
              ((!seq_need_vs2_q || seq_rd_mask_q[r_vs2_addr_q]) &&
               (!seq_need_vs1_q || seq_rd_mask_q[r_vs1_addr_q]) &&
               (!seq_need_v0_q || seq_rd_mask_q[0]) &&
               (!seq_mask_dest_q || seq_rd_mask_q[seq_vd_q])))
      else
        $error(
            "vec_engine: group read outside its reservation %08x (vs2 %0d, vs1 %0d, vd %0d)",
            seq_rd_mask_q,
            r_vs2_addr_q,
            r_vs1_addr_q,
            seq_vd_q
        );
      assert (!seq_valid_q || !seq_ok_q || seq_no_body_q ||
              (seq_on_last_q == (seq_g_q == seq_last_g_q)))
      else
        $error(
            "vec_engine: seq_on_last_q %0b disagreed with seq_g_q %0d / seq_last_g_q %0d",
            seq_on_last_q,
            seq_g_q,
            seq_last_g_q
        );
    end
  end
  if (Pair) begin : gen_check_pair
    // The integer executor samples its rows on the edge that ends this clock.
    logic int_slot_q;
    always_ff @(posedge i_clk) begin
      int_slot_q <= !i_rst && int_exec_rd_slot_next;
      if (eng_reset_seen_q && !i_rst) begin
        p_pair_idle_ready : assert ((!fp_idle || fp_ready) && (!i_fp_valid || fp_ready));
        p_pair_admission :
        assert (!i_pair_fp ||
                (crypto_idle && o_no_compare && !i_fp_valid && !i_fp_prepare && !i_crypto_valid));
        p_pair_join : assert (!i_fp_join || (i_fp_valid && o_pair_fp_ready));
        p_pair_level : assert (!(i_pair_fp && !fp_idle) || u_fp_exec.dot_pair_q);
        // Check the reservation against the actual port whenever it can
        // steer a write or a pop, including the last clock of a pair.
        p_pair_write_grant : assert (!(i_pair_fp || fp_we) || fp_wr_grant == !(aux_we || int_we));
        p_pair_matrix_quiet :
        assert (!mx_busy_q || !(int_exec_rd_slot_next || fp_rd_req_next || fp_we));
        p_pair_one_writer : assert ($onehot0({crypto_we, aux_we, int_we}));
        // One owner reads in each clock, and each consumer gets its own rows.
        p_pair_read_clash : assert (!(fp_rd_grant && int_slot_q));
        if (int_slot_q && i_pair_fp) p_pair_aux_rows : assert (rf_raddr[3:0] == aux_raddr);
        if (fp_rd_grant) p_pair_fp_rows : assert (i_pair_fp && rf_raddr[3:0] == fp_raddr);
        if (fp_read_selected) p_pair_echo_rows : assert (rf_raddr[3:0] == fp_raddr);
        if (seq_valid_q && i_pair_fp) p_pair_group_read : assert (o_pair_rd_done);
        // Neither integer writer is displaced or altered. Case equality checks
        // the routing alone: in four-state simulation the data can hold bytes
        // that no instruction has written, such as the tail after a short vl.
        if (aux_we)
          p_pair_aux_write :
          assert (rf_we[0] && {rf_waddr[0], rf_wbe[0], rf_wdata[0]} ===
                  {aux_waddr, aux_wbe, aux_wdata});
        if (int_we)
          p_pair_group_write :
          assert (rf_we[0] && {rf_waddr[0], rf_wbe[0], rf_wdata[0]} ===
                  {int_waddr, int_wbe, int_wdata});
        if (rf_we[0] && |rf_wbe[0] && rf_we[1] && |rf_wbe[1])
          p_pair_distinct_writes : assert (rf_waddr[0] != rf_waddr[1]);
      end
    end
  end
`endif
`endif

endmodule

// Decode priority next to the four byte enables and their data. Keeping
// the group boundary prevents identical owner decodes from being shared
// across the full vector.
`ifdef FROST_XILINX_PRIMS (* keep_hierarchy = "yes" *)
`endif
module vec_write_group (
    input logic i_crypto_idle,
    input logic i_fp_sel,
    input logic i_mx_idle,
    input logic i_exec_idle,
    input logic [35:0] i_crypto,
    input logic [35:0] i_fp,
    input logic [35:0] i_mx,
    input logic [35:0] i_exec,
    input logic [35:0] i_group,
    output logic [35:0] o_write
);
  // The last mux takes FP, matrix or the selected integer/crypto
  // result. Neither FP nor matrix ownership feeds the first mux.
`ifdef FROST_XILINX_PRIMS
  (* keep = "true" *)
`endif
  logic use_crypto, use_exec, use_group;
`ifdef FROST_XILINX_PRIMS
  (* keep = "true" *)
`endif
  logic [35:0] int_or_crypto;
  assign use_crypto = !i_crypto_idle;
  assign use_exec = i_crypto_idle && !i_exec_idle;
  assign use_group = i_crypto_idle && i_exec_idle;
  assign int_or_crypto = ({36{use_crypto}} & i_crypto) | ({36{use_exec}} & i_exec) |
      ({36{use_group}} & i_group);

`ifdef FROST_XILINX_PRIMS
  (* keep = "true" *)
`endif
  logic use_fp, use_mx, use_int_or_crypto;
  assign use_fp = i_crypto_idle && i_fp_sel;
  assign use_mx = i_crypto_idle && !i_fp_sel && !i_mx_idle;
  assign use_int_or_crypto = !i_crypto_idle || (!i_fp_sel && i_mx_idle);
  assign o_write = ({36{use_fp}} & i_fp) | ({36{use_mx}} & i_mx) |
      ({36{use_int_or_crypto}} & int_or_crypto);
endmodule
