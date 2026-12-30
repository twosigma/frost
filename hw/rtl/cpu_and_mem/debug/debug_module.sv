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
 * RISC-V Debug Module (Debug Spec 0.13.2 chapter 3).
 * One hart (hartsel reads zero), halt/resume/single-step through Debug Mode,
 * abstract GPR access, eight program-buffer words with impebreak,
 * autoexec for data and program words, and ndmreset. Always authenticated.
 * Memory access uses the program buffer; there is no system bus access.
 *
 * A halted hart waits at riscv_pkg::DebugParkAddr. debug_slice_writer copies
 * fixed, abstract, and program-buffer instructions into the low BRAM.
 * An abstract command uses:
 *   a0 = csrw ddata,xN to read a GPR, csrr xN,ddata to write one, or nop
 *        without a transfer. ddata is the 64-bit view of {data1,data0}.
 *   a1/a2: With postexec both tail words are nops except for the RVY a1
 *        acknowledgement below. Otherwise both are ebreak. The program
 *        buffer's implicit ebreak returns the hart to the park loop.
 * Dirty words are written in the background, so DMI need not wait for the
 * writer FIFO. The first halt waits for the park loop to be visible. Every
 * GO waits for a clean slice. GO and its target pass through a register.
 * Acknowledgement, module reset, ndmreset, core reset or fatal stop clears GO
 * on that clock edge. The command completes when the hart parks again.
 * Exceptions other than ebreak set cmderr 3 unless a busy error takes priority.
 * Unless haltreq is set in the same write, resumereq redirects a halted
 * hart to the resume word. Seeing the hart outside Debug Mode ends
 * a pending resume, unless reset, deactivation or a fatal stop ended it
 * first. A program that outlived a deactivation can execute its own dret
 * before the hart takes GO. A fresh resumereq without haltreq clears
 * resumeack even on the edge acknowledging that exit. A resume GO can
 * read 1 for the first clock outside Debug Mode. The hart takes no GO
 * there and the next edge withdraws it.
 *
 * A fatally stopped hart (i_hart_fatal_stop) cannot run Debug Mode code, so
 * it reads as unavailable until the reset that clears the stop: dmstatus
 * unavail, not running and not halted (haltsum0 reads 0), also when it was
 * already in Debug Mode. A supported command written then reports cmderr
 * 4. An interrupted command clears busy and reports 4 unless a busy
 * error takes priority. A resumereq without haltreq clears resumeack
 * and starts no resume. A resume in flight ends with resumeack still 0.
 * The hart ignores the stored haltreq level while stopped and halts on
 * it after reset.
 *
 * Register map (DMI addresses): data0/1 0x04-0x05, dmcontrol 0x10, dmstatus
 * 0x11, hartinfo 0x12 (nscratch 2, dataaccess 0, datasize 1, dataaddr
 * 0x7B4), abstractcs 0x16 (progbufsize 8, datacount 2), command 0x17 (W),
 * abstractauto 0x18, progbuf0-7 0x20-0x27, haltsum0 0x40; everything else
 * reads zero and ignores writes (sbcs = 0 advertises no system bus).
 * cmderr: 1 busy (an access collided with a running command), 2 not
 * supported (Access Register requires bit 23 and postincrement clear,
 * and a transfer must target a GPR at 64 bits, or 32 bits for a
 * read), 3 exception (the command's code trapped), 4 halt/resume (the hart
 * was not halted and parked, or was resuming), 7 other (the store mirror
 * overflowed during the command, see debug_slice_writer). dmactive = 0 holds
 * the other registers in reset. dmstatus retains its preset fields.
 *
 * RVY (riscv_pkg::RVY; riscv-cheri debug-integration.adoc, "Abstract
 * Commands"). The integer registers hold capabilities, so a register
 * transfer also has two capability-wide sizes, and the data registers are
 * data0..data10 at 0x04-0x0e (datacount 11):
 *   aarsize 4  the 128 bits of the register: address in data0/1, metadata in
 *              data2/3. No capability tag moves: a read does not return it
 *              and a write clears it.
 *   aarsize 7  the whole capability: as aarsize 4, with the capability tag
 *              in bit 0 of data10.
 * A 64-bit write clears the metadata and tag. The 32-bit form is read-only.
 * ddata is then a capability CSR (riscv_pkg::DbgDataW bits to and from the
 * hart), which the same two instructions move whole. Register reads replace
 * only the selected argument words and size 7 also returns the tag. The
 * transfer size governs only the a0 register transfer:
 *   32/64-bit transfer         {data1,data0}, zero metadata, no tag.
 *   aarsize 4                  data0..3, no tag.
 *   aarsize 7, or no transfer  data0..3 with the tag of data10. The hart
 *   (and postexec progbuf)     sees the tag only if the value is well formed
 *                              and a capability subset of the debug root
 *                              (drootc, the Infinite capability): a debugger
 *                              cannot forge a capability outside the root.
 * After a0 finishes, program-buffer instructions run by postexec=1 read and
 * write ddata with its full capability view: a register read clears the a0
 * view on its ddata write (as narrow_read_q does), and a 64- or 128-bit
 * untagged register write with postexec=1 schedules csrrw x0, ddata, x0 in
 * a1 to release the a0 view without altering data0..data10.
 * The tag is withheld for one cycle after a data write. Command sync and
 * the serialization of hart CSR accesses cover this cycle.
 * data4..data9 are the argument words Access Register does not use; they are
 * plain read/write words. Only data0 and data1 have autoexecdata bits.
 * Without RVY datacount is 2 and 0x06-0x0e read zero.
 *
 * Reset: i_rst is soc_top's system reset (the board-level reset, which
 * on X3 follows the clock lock and DDR readiness, and the image-load reset),
 * and it resets this module too, dmactive included. Debug Spec 0.13.2
 * section 3.2 resets the module only at power-up and while dmactive is 0; on
 * an FPGA these resets serve as power-up. A core-only reset aborts resumes
 * and commands awaiting GO acceptance (cmderr 4 unless a busy error
 * takes priority). ndmreset does so as soon as it is set, without
 * waiting for i_core_in_reset, so a resumereq in the same
 * write raises no GO. That write also leaves resumeack clear, unless haltreq
 * suppresses the resume, even when an earlier resume completes on its edge.
 * Clearing ndmreset with haltreq set before first publication clears
 * readback immediately. The module keeps o_ndmreset high until it presents
 * the halt or the debugger cancels it. Sampling an independent core reset
 * with haltreq set before publication also asserts o_ndmreset without
 * changing readback. CPU reset can briefly release as the request travels.
 * An accepted command can still finish on re-park after SYSRESET.
 * i_power_on_rst synchronously clears the DMI pending-request bit, which
 * must survive system reset.
 */
module debug_module #(
    parameter int unsigned MEM_BYTE_ADDR_WIDTH = 18
) (
    input logic i_clk,
    input logic i_rst,
    input logic i_power_on_rst,

    // DMI (from dtm_core)
    input  logic        i_dmi_req_valid,
    input  logic        i_dmi_cancel,  // abandon a DMI access waiting through system reset
    input  logic [ 1:0] i_dmi_req_op,      // 1 read, 2 write
    input  logic [ 6:0] i_dmi_req_addr,
    input  logic [31:0] i_dmi_req_data,
    output logic        o_dmi_resp_valid,
    output logic [31:0] o_dmi_resp_data,
    output logic [ 1:0] o_dmi_resp_op,

    // Hart 0 (cpu_ooo's debug interface)
    output logic        o_haltreq,
    output logic        o_go,
    output logic [31:0] o_go_addr,
    // {data1, data0} as the ddata CSR; with RVY the metadata and the
    // capability tag above them. The a0 view ends on the transfer or marker
    // pulse, or on an idle edge without a new command.
    output logic [riscv_pkg::DbgDataW-1:0] o_data,
    input  logic        i_data_we,
    input  logic [riscv_pkg::DbgDataW-1:0] i_data_wdata,
    input  logic        i_debug_mode,     // halted
    input  logic        i_parked,         // halted and idle in the park loop
    input  logic        i_cmd_err,        // the last command re-parked on an exception
    input  logic        i_go_taken,
    input  logic        i_core_in_reset,
    // The hart's fatal stop (set until the core reset that clears it).
    input  logic        i_hart_fatal_stop = 1'b0,
    output logic        o_ndmreset,

    // Debug-Mode BRAM store, with strobes relative to the aligned dword.
    input logic        i_store_valid,
    input logic [31:3] i_store_addr,
    input logic [63:0] i_store_data,
    input logic [ 7:0] i_store_strb,

    // Slice writer (WRITE requests only; mirrors come from soc_top)
    output logic o_slice_req_valid,
    output logic [MEM_BYTE_ADDR_WIDTH-1:2] o_slice_word_addr,
    output logic [31:0] o_slice_data,
    input logic i_slice_req_ready,
    input logic i_slice_all_done,
    input logic i_slice_overflow  // pulse, one cycle late: a mirror push was refused
);

`ifndef SYNTHESIS
  logic reset_seen_q = 1'b0;
`ifdef FORMAL
  wire dirty_check_enabled = 1'b1;
`else
  wire dirty_check_enabled = reset_seen_q;
`endif
`endif

  // ---------------------------------------------------------------------------
  // Constants
  // ---------------------------------------------------------------------------
  localparam logic [6:0] AddrData0 = 7'h04;
  localparam logic [6:0] AddrData1 = 7'h05;
  localparam logic [6:0] AddrData2 = 7'h06;  // data2..data10: with RVY only
  localparam logic [6:0] AddrData10 = 7'h0e;
  localparam logic [6:0] AddrDmcontrol = 7'h10;
  localparam logic [6:0] AddrDmstatus = 7'h11;
  localparam logic [6:0] AddrHartinfo = 7'h12;
  localparam logic [6:0] AddrAbstractcs = 7'h16;
  localparam logic [6:0] AddrCommand = 7'h17;
  localparam logic [6:0] AddrAbstractauto = 7'h18;
  localparam logic [6:0] AddrProgbuf0 = 7'h20;
  localparam logic [6:0] AddrHaltsum0 = 7'h40;

  localparam logic [31:0] InsnNop = 32'h0000_0013;
  localparam logic [31:0] InsnEbreak = 32'h0010_0073;
  localparam logic [31:0] InsnDret = 32'h7B20_0073;
  localparam logic [31:0] InsnPark = 32'h0000_006F;  // jal x0, 0
`ifdef FROST_RVY
  // csrrw x0, ddata, x0: releases a narrowed/untagged a0 write view before postexec.
  localparam logic [31:0] InsnDdataAck = {riscv_pkg::CsrDdata, 5'd0, 3'b001, 5'd0, 7'b1110011};
`endif

  localparam int unsigned ProgbufWords = riscv_pkg::DebugProgbufWords;
  // Slice word index map (see riscv_pkg::DebugSliceBase): 0 park, 1 nop,
  // 2..4 a0..a2, 5..12 progbuf, 13 impebreak, 14 dret, 15 ebreak.
  localparam int unsigned SliceWords = 16;
  localparam int unsigned IdxA0 = 2;
  localparam int unsigned IdxProgbuf = 5;
  localparam int unsigned IdxImpebreak = 13;
  localparam int unsigned IdxDret = 14;
  localparam int unsigned IdxEbreak = 15;

  localparam logic [2:0] CmderrNone = 3'd0;
  localparam logic [2:0] CmderrBusy = 3'd1;
  localparam logic [2:0] CmderrNotSupported = 3'd2;
  localparam logic [2:0] CmderrException = 3'd3;
  localparam logic [2:0] CmderrHaltResume = 3'd4;
  localparam logic [2:0] CmderrOther = 3'd7;

  // ---------------------------------------------------------------------------
  // State
  // ---------------------------------------------------------------------------
  logic dmactive_q;
  logic park_ready_q;
  logic haltreq_q, ndmreset_q, resumeack_q, havereset_q;
  logic [31:0] data0_q, data1_q;
  logic [31:0] progbuf_q[ProgbufWords];
  logic [1:0] autoexecdata_q;
  logic [ProgbufWords-1:0] autoexecprogbuf_q;
  logic [31:0] command_q;  // retained for autoexec only
  logic narrow_read_q;
  logic [2:0] cmderr_q;
  logic overflow_seen_q;
  logic [31:0] abs_word_q[3];
  logic [SliceWords-1:0] dirty_q;

  typedef enum logic [2:0] {
    CmdIdle,
    CmdSync,       // wait for a clean, visible slice
    CmdGo,         // request the redirect to a0
    CmdWaitStart,  // the hart leaves the park loop
    CmdWaitDone,   // ...and re-parks
    CmdCheck       // wait one cycle for the park cycle's overflow pulse
  } cmd_state_e;
  cmd_state_e cmd_state_q;

  typedef enum logic [1:0] {
    ResIdle,
    ResSync,
    ResGo,
    ResWait   // the hart leaves Debug Mode
  } res_state_e;
  res_state_e res_state_q;

  logic cmd_busy, res_busy;
  assign cmd_busy = (cmd_state_q != CmdIdle);
  assign res_busy = (res_state_q != ResIdle);
  // A pending resume that sees the hart outside Debug Mode is complete. The
  // dret that left it may be the resume word's, or that of a program left
  // running in Debug Mode when the request was made. The hart takes no GO
  // outside Debug Mode, so there is nothing left to wait for.
  logic res_exit;
  assign res_exit = res_busy && !i_debug_mode;

  logic halted, unavail;
  // A fatally stopped hart cannot run Debug Mode code (commit and the front
  // end are held), so it reads as unavailable, also when it was already in
  // Debug Mode, until the reset that clears the stop. ndmreset counts as
  // core reset: with independent clocks i_core_in_reset follows it several
  // clocks later. A request that has not reached GO by the ndmreset write
  // never raises it. A GO that is due then can still read 1 for one clock;
  // the next edge withdraws it and cancels a take on that edge.
  assign unavail = i_core_in_reset || o_ndmreset || i_hart_fatal_stop;
  assign halted  = i_debug_mode && !unavail;

  // ---------------------------------------------------------------------------
  // DMI decode
  // ---------------------------------------------------------------------------
  // Retain a request across reset and answer it once reset ends, with
  // dmactive=0. dtm_core holds the payload until the answer or cancellation.
  // Cancellation retires the pending request even during system reset.
`ifdef FROST_RANDOM_START
  localparam bit RandomStart = 1'b1;
`else
  localparam bit RandomStart = 1'b0;
`endif

  logic dmi_req_pending_q = RandomStart ? 'x : 1'b0;
  logic dmi_req_valid;
  // The DTM is not reset by i_rst, so its request waits out the reset.
  assign dmi_req_valid = (i_dmi_req_valid || dmi_req_pending_q) && !i_dmi_cancel;
  always_ff @(posedge i_clk) begin
    if (i_power_on_rst || i_dmi_cancel) dmi_req_pending_q <= 1'b0;
    else if (i_rst) dmi_req_pending_q <= i_dmi_req_valid || dmi_req_pending_q;
    else dmi_req_pending_q <= 1'b0;
  end

  logic dmi_read, dmi_write;
  assign dmi_read  = dmi_req_valid && (i_dmi_req_op == 2'd1);
  assign dmi_write = dmi_req_valid && (i_dmi_req_op == 2'd2);
  logic [ 6:0] addr;
  logic [31:0] wdata;
  assign addr  = i_dmi_req_addr;
  assign wdata = i_dmi_req_data;

  // Clear the other registers on the deactivating write itself. Only
  // dmactive takes a write while inactive, including on activation.
  logic dmcontrol_write, dm_clear;
  assign dmcontrol_write = dmi_write && (addr == AddrDmcontrol);
  assign dm_clear = !dmactive_q || (dmcontrol_write && !wdata[0]);

  // The hart is already running on the edge where the DM sees a DRET.
  // A fresh resume request clears the ack even on that edge (section 3.5).
  logic resume_write;
  assign resume_write = dmcontrol_write && wdata[30] && !wdata[31];

  logic sel_progbuf;
  logic [2:0] progbuf_idx;
  assign sel_progbuf = (addr[6:3] == AddrProgbuf0[6:3]);  // 0x20..0x27
  assign progbuf_idx = addr[2:0];
  // RVY: data2..data10. Never selected without RVY.
  logic sel_data_hi;
  logic [31:0] data_hi_rdata;
  assign sel_data_hi = riscv_pkg::RVY && (addr >= AddrData2) && (addr <= AddrData10);

  logic [31:0] dmstatus, dmcontrol_rd, hartinfo, abstractcs, abstractauto_rd;
  always_comb begin
    dmstatus = '0;
    dmstatus[22] = 1'b1;  // impebreak
    if (dmactive_q) begin
      dmstatus[19] = havereset_q;  // allhavereset
      dmstatus[18] = havereset_q;  // anyhavereset
      dmstatus[17] = resumeack_q;  // allresumeack
      dmstatus[16] = resumeack_q;  // anyresumeack
      dmstatus[13] = unavail;  // allunavail
      dmstatus[12] = unavail;  // anyunavail
      dmstatus[11] = !halted && !unavail;  // allrunning
      dmstatus[10] = !halted && !unavail;  // anyrunning
      dmstatus[9] = halted;  // allhalted
      dmstatus[8] = halted;  // anyhalted
    end
    dmstatus[7] = 1'b1;  // authenticated
    dmstatus[3:0] = 4'd2;  // version: 0.13
    dmcontrol_rd = '0;
    dmcontrol_rd[1] = ndmreset_q;
    dmcontrol_rd[0] = dmactive_q;
    hartinfo = '0;
    hartinfo[23:20] = 4'd2;  // nscratch
    hartinfo[16] = 1'b0;  // dataaccess: CSR-shadowed
    hartinfo[15:12] = 4'd1;  // datasize (CSRs)
    hartinfo[11:0] = riscv_pkg::CsrDdata;  // dataaddr
    abstractcs = '0;
    abstractcs[28:24] = 5'(ProgbufWords);
    abstractcs[12] = cmd_busy;
    abstractcs[10:8] = cmderr_q;
    abstractcs[3:0] = riscv_pkg::RVY ? 4'd11 : 4'd2;  // datacount
    abstractauto_rd = '0;
    abstractauto_rd[1:0] = autoexecdata_q;
    abstractauto_rd[16+:ProgbufWords] = autoexecprogbuf_q;
  end

  logic [31:0] rdata;
  always_comb begin
    rdata = '0;
    if (addr == AddrDmcontrol) rdata = dmcontrol_rd;
    else if (addr == AddrDmstatus) rdata = dmstatus;
    else if (dmactive_q) begin
      unique case (addr)
        AddrData0:        rdata = data0_q;
        AddrData1:        rdata = data1_q;
        AddrHartinfo:     rdata = hartinfo;
        AddrAbstractcs:   rdata = abstractcs;
        AddrCommand:      rdata = '0;  // write-only (section 3.12.7)
        AddrAbstractauto: rdata = abstractauto_rd;
        AddrHaltsum0:     rdata = {31'b0, halted};
        default:          rdata = sel_progbuf ? progbuf_q[progbuf_idx] : data_hi_rdata;
      endcase
    end
  end

  always_ff @(posedge i_clk) begin
    if (i_rst || i_power_on_rst) begin
      o_dmi_resp_valid <= 1'b0;
      o_dmi_resp_data  <= '0;
      o_dmi_resp_op    <= 2'd0;
    end else begin
      o_dmi_resp_valid <= dmi_req_valid;
      o_dmi_resp_data  <= rdata;
      o_dmi_resp_op    <= 2'd0;
    end
  end

  // ---------------------------------------------------------------------------
  // Command validation and instruction synthesis
  // ---------------------------------------------------------------------------
  logic cmd_write_req, cmd_autoexec_req, cmd_start_req;
  assign cmd_write_req = dmi_write && dmactive_q && (addr == AddrCommand);
  assign cmd_autoexec_req = dmactive_q && (dmi_read || dmi_write) &&
      ((addr == AddrData0 && autoexecdata_q[0]) || (addr == AddrData1 && autoexecdata_q[1]) ||
       (sel_progbuf && autoexecprogbuf_q[progbuf_idx]));
  assign cmd_start_req = cmd_write_req || cmd_autoexec_req;
  logic [31:0] cmd_value;
  assign cmd_value = cmd_write_req ? wdata : command_q;

  logic [7:0] cmd_type;
  logic [2:0] cmd_aarsize;
  logic cmd_postinc, cmd_postexec, cmd_transfer, cmd_write;
  logic [15:0] cmd_regno;
  assign cmd_type = cmd_value[31:24];
  assign cmd_aarsize = cmd_value[22:20];
  assign cmd_postinc = cmd_value[19];
  assign cmd_postexec = cmd_value[18];
  assign cmd_transfer = cmd_value[17];
  assign cmd_write = cmd_value[16];
  assign cmd_regno = cmd_value[15:0];

  // RVY: the two capability-wide sizes, for reads and writes.
  logic cmd_size_cap;
  assign cmd_size_cap = riscv_pkg::RVY && (cmd_aarsize == 3'd4 || cmd_aarsize == 3'd7);
`ifdef FROST_RVY
  // RVY: a 64- or 128-bit untagged register write followed by postexec puts
  // InsnDdataAck in a1 so the hart's ddata write pulse releases the a0 view
  // before the program buffer runs without overwriting data0..data10.
  logic cmd_write_ack;
  assign cmd_write_ack = cmd_transfer && cmd_write && cmd_postexec && (cmd_aarsize != 3'd7);
  logic view_write_ack_q;
`endif
  logic cmd_unsupported;
  assign cmd_unsupported = (cmd_type != 8'd0) || cmd_value[23] || cmd_postinc ||
      (cmd_transfer && ((cmd_regno[15:5] != 11'h080) ||  // GPRs x0..x31 only
      (cmd_aarsize != 3'd2 && cmd_aarsize != 3'd3 && !cmd_size_cap) ||
      (cmd_write && cmd_aarsize != 3'd3 && !cmd_size_cap)));

  logic [4:0] cmd_xn;
  assign cmd_xn = cmd_regno[4:0];
  logic [31:0] insn_xfer;
  // csrrw x0, ddata, xN (read the GPR into the data pair) or
  // csrrs xN, ddata, x0 (write the data pair into the GPR).
  assign insn_xfer = cmd_write ? {riscv_pkg::CsrDdata, 5'd0, 3'b010, cmd_xn, 7'b1110011} :
                                 {riscv_pkg::CsrDdata, cmd_xn, 3'b001, 5'd0, 7'b1110011};

  // ---------------------------------------------------------------------------
  // Register writes, command/resume sequencing
  // ---------------------------------------------------------------------------
  logic cmd_accept;  // a command starts this cycle
  assign cmd_accept = cmd_start_req && (cmderr_q == CmderrNone) && !cmd_busy && !res_busy &&
      halted && i_parked && !cmd_unsupported;

  // Slice word contents by index (the sync engine's data source).
  function automatic logic [31:0] slice_word(input int unsigned idx);
    if (idx == 0) slice_word = InsnPark;
    else if (idx == 1) slice_word = InsnNop;
    else if (idx < IdxProgbuf) slice_word = abs_word_q[idx-IdxA0];
    else if (idx < IdxImpebreak) slice_word = progbuf_q[idx-IdxProgbuf];
    else if (idx == IdxImpebreak) slice_word = InsnEbreak;
    else if (idx == IdxDret) slice_word = InsnDret;
    else slice_word = InsnEbreak;
  endfunction

  // Sync engine: push the lowest dirty word when the writer is ready.
  logic [3:0] sync_idx;
  logic sync_any;
  always_comb begin
    sync_any = 1'b0;
    sync_idx = 4'd0;
    for (int i = SliceWords - 1; i >= 0; i--) begin
      if (dirty_q[i]) begin
        sync_any = 1'b1;
        sync_idx = 4'(i);
      end
    end
  end
  assign o_slice_req_valid = sync_any;
  assign o_slice_word_addr =
      (MEM_BYTE_ADDR_WIDTH - 2)'((riscv_pkg::DebugSliceBase >> 2) + 32'(sync_idx));
  assign o_slice_data = slice_word(32'(sync_idx));
  logic sync_fire;
  assign sync_fire = sync_any && i_slice_req_ready;
  logic slice_clean;
  assign slice_clean = !sync_any && i_slice_all_done;

  logic dmactive_q_prev;
  logic dmactive_rise;
  assign dmactive_rise = dmactive_q && !dmactive_q_prev;

  always_ff @(posedge i_clk) begin
    if (i_rst) begin
      dmactive_q      <= 1'b0;
      dmactive_q_prev <= 1'b0;
    end else begin
      dmactive_q_prev <= dmactive_q;
      if (dmcontrol_write) dmactive_q <= wdata[0];
    end
  end

  // A hart store has already updated BRAM and requested an instruction
  // mirror. Merge the same bytes into the DMI copy without dirtying it.
  // The program buffer starts in the high half of a dword. A single store
  // can touch two words, or only one half of a boundary dword.
  for (genvar i = 0; i < ProgbufWords; i++) begin : gen_progbuf
    localparam logic [31:0] WordAddr = riscv_pkg::DebugProgbufAddr + 4 * i;
    localparam int unsigned Lane = WordAddr[2] ? 4 : 0;
    always_ff @(posedge i_clk) begin
      if (i_rst || dm_clear) progbuf_q[i] <= '0;
      else if (dmi_write && sel_progbuf && progbuf_idx == 3'(i) && !cmd_busy)
        progbuf_q[i] <= wdata;
      else if (i_store_valid && i_store_addr == WordAddr[31:3]) begin
        for (int b = 0; b < 4; b++) begin
          if (i_store_strb[Lane+b]) progbuf_q[i][8*b+:8] <= i_store_data[8*(Lane+b)+:8];
        end
      end
    end
  end

  // Section 3.12.6: status polling and command reads are harmless.
  // Any write to abstractcs while busy counts, including a W1C attempt.
  // RVY's data2..data10 count as data0/1 do.
  logic busy_access;
  assign busy_access = ((dmi_read || dmi_write) &&
      (addr == AddrData0 || addr == AddrData1 || sel_data_hi || sel_progbuf)) ||
      (dmi_write && (addr == AddrCommand || addr == AddrAbstractcs || addr == AddrAbstractauto));

  // A busy collision, including one on the last busy edge, hides the
  // executing command's error. The command itself must still finish.
  logic report_cmd_error;
  assign report_cmd_error = (cmderr_q == CmderrNone) && !busy_access;

  logic [SliceWords-1:0] coherent_dirty_next;
  always_ff @(posedge i_clk) begin
    if (i_rst || dm_clear) begin
      park_ready_q <= 1'b0;
      haltreq_q   <= 1'b0;
      ndmreset_q  <= 1'b0;
      resumeack_q <= 1'b0;
      havereset_q <= 1'b0;
      data0_q     <= '0;
      data1_q     <= '0;
      narrow_read_q <= 1'b0;
      autoexecdata_q  <= 2'b00;
      autoexecprogbuf_q <= '0;
      command_q       <= '0;
      cmderr_q        <= CmderrNone;
      overflow_seen_q <= 1'b0;
      for (int i = 0; i < 3; i++) abs_word_q[i] <= InsnEbreak;
      dirty_q     <= '0;
      cmd_state_q <= CmdIdle;
      res_state_q <= ResIdle;
    end else begin
      dirty_q <= coherent_dirty_next;
      // The hart was (or is being) reset: sticky until acknowledged.
      if (i_core_in_reset) havereset_q <= 1'b1;

      // dmactive_rise seeds dirty_q one clock after activation. Ignore
      // slice_clean until then. Later commands never rewrite the park word.
      if (!dmactive_rise && slice_clean) park_ready_q <= 1'b1;

      // ---- DMI writes and accesses while busy ----
      if (dmi_write && addr == AddrDmcontrol) begin
        haltreq_q  <= wdata[31];
        ndmreset_q <= wdata[1];
        if (wdata[28]) havereset_q <= 1'b0;  // ackhavereset
        // haltreq in this write suppresses both the resume and the ack clear.
        if (wdata[30] && !wdata[31]) begin
          resumeack_q <= 1'b0;
          if (halted && !cmd_busy && !res_busy) res_state_q <= ResSync;
        end
      end
      if (cmd_busy) begin
        if (busy_access && cmderr_q == CmderrNone) cmderr_q <= CmderrBusy;
      end else if (dmi_write) begin
        unique case (addr)
          AddrAbstractcs:   cmderr_q <= cmderr_q & ~wdata[10:8];  // W1C
          AddrAbstractauto: begin
            autoexecdata_q    <= wdata[1:0];
            autoexecprogbuf_q <= wdata[16+:ProgbufWords];
          end
          AddrData0:        data0_q <= wdata;
          AddrData1:        data1_q <= wdata;
          AddrCommand:      if (cmderr_q == CmderrNone) command_q <= wdata;
          default: ;
        endcase
      end

      // The synthesized csrw transfers a whole GPR. For a 32-bit read only
      // data0 belongs to arg0. A later program-buffer csrw still writes both.
`ifdef FROST_RVY
      if (i_data_we && !view_write_ack_q) begin
`else
      if (i_data_we) begin
`endif
        data0_q <= i_data_wdata[31:0];
        if (!narrow_read_q) data1_q <= i_data_wdata[63:32];
        narrow_read_q <= 1'b0;
      end

      // ---- Command start ----
      if (cmd_start_req && (cmderr_q == CmderrNone) && !cmd_busy) begin
        if (cmd_unsupported) cmderr_q <= CmderrNotSupported;
        else if (res_busy || !halted || !i_parked) cmderr_q <= CmderrHaltResume;
      end
      if (cmd_accept) begin
        narrow_read_q   <= cmd_transfer && !cmd_write && cmd_aarsize == 3'd2;
        abs_word_q[0]   <= cmd_transfer ? insn_xfer : InsnNop;
`ifdef FROST_RVY
        abs_word_q[1]   <= cmd_write_ack ? InsnDdataAck : (cmd_postexec ? InsnNop : InsnEbreak);
`else
        abs_word_q[1]   <= cmd_postexec ? InsnNop : InsnEbreak;
`endif
        abs_word_q[2]   <= cmd_postexec ? InsnNop : InsnEbreak;
        overflow_seen_q <= 1'b0;
        cmd_state_q     <= CmdSync;
      end
      if (i_slice_overflow) overflow_seen_q <= 1'b1;

      // ---- Command sequencing ----
      unique case (cmd_state_q)
        CmdIdle: ;
        CmdSync: if (slice_clean) cmd_state_q <= CmdGo;
        CmdGo: if (i_go_taken) cmd_state_q <= CmdWaitStart;
        CmdWaitStart: if (!i_parked) cmd_state_q <= CmdWaitDone;
        CmdWaitDone: if (i_parked) cmd_state_q <= CmdCheck;
        CmdCheck: begin
          // The extra cycle catches a refused mirror push in the park cycle.
          // i_cmd_err and overflow_seen_q retain earlier errors.
          if (report_cmd_error) begin
            if (i_cmd_err) cmderr_q <= CmderrException;
            else if (overflow_seen_q || i_slice_overflow) cmderr_q <= CmderrOther;
          end
          cmd_state_q <= CmdIdle;
        end
        default: cmd_state_q <= CmdIdle;
      endcase

      // An unavailable hart cannot take GO. After acceptance a command
      // can itself reset the core and finish on re-park. Only a fatal stop
      // aborts that wait. CmdCheck keeps its own completion status.
      if (unavail) begin
        if (cmd_state_q == CmdSync || cmd_state_q == CmdGo ||
            (i_hart_fatal_stop &&
             (cmd_state_q == CmdWaitStart || cmd_state_q == CmdWaitDone))) begin
          if (report_cmd_error) cmderr_q <= CmderrHaltResume;
          cmd_state_q <= CmdIdle;
        end
        // Losing Debug Mode to reset or fatal stop is not a DRET.
        res_state_q <= ResIdle;
      end else if (res_exit) begin
        if (!resume_write) resumeack_q <= 1'b1;
        res_state_q <= ResIdle;
      end else begin
        unique case (res_state_q)
          ResIdle: ;
          ResSync: if (slice_clean) res_state_q <= ResGo;
          ResGo:   if (i_go_taken) res_state_q <= ResWait;
          ResWait: ;  // res_exit ends the wait
          default: res_state_q <= ResIdle;
        endcase
      end
    end
  end

  if (1'b1) begin : gen_coherent_dirty
    logic [SliceWords-1:0] set_words;
    always_comb begin
      set_words = '0;
      if (dmi_write && sel_progbuf) begin
        if (cmd_busy) set_words = '0;
        else set_words[IdxProgbuf+32'(progbuf_idx)] = 1'b1;
      end
      // A program write with autoexec sets both its own bit and the
      // command bits. CmdSync waits for all of them before GO.
      if (cmd_accept) set_words[IdxA0+:3] = 3'b111;
    end
    // Leave words 0/1 intact when reactivating under a parked hart.
    debug_dirty_next next_state (
        .i_dirty(dirty_q),
        .i_reseed(dmactive_rise),
        .i_seed(i_debug_mode ? {SliceWords{1'b1}} & ~16'h0003 : {SliceWords{1'b1}}),
        .i_clear_valid(sync_any),
        .i_clear_index(sync_idx),
        .i_ready(i_slice_req_ready),
        .i_set(set_words),
        .o_dirty(coherent_dirty_next)
    );
`ifndef SYNTHESIS
    logic [SliceWords-1:0] reference_dirty;
    always_comb begin
      reference_dirty = dirty_q;
      if (dmactive_rise)
        reference_dirty = i_debug_mode ? {SliceWords{1'b1}} & ~16'h0003 : {SliceWords{1'b1}};
      if (sync_fire) reference_dirty[sync_idx] = 1'b0;
      if (dmi_write) begin
        case (addr)
          AddrDmcontrol, AddrAbstractcs, AddrAbstractauto, AddrData0, AddrData1, AddrCommand: ;
          default: begin
            if (sel_progbuf) begin
              if (cmd_busy) begin
                // A busy command ignores program-buffer writes.
              end else reference_dirty[IdxProgbuf+32'(progbuf_idx)] = 1'b1;
            end
          end
        endcase
      end
      if (cmd_accept) reference_dirty[IdxA0+:3] = 3'b111;
    end
    always @(posedge i_clk) begin
      if (dirty_check_enabled && !i_rst && dmactive_q) begin
        p_dirty_control_exact : assert (coherent_dirty_next == reference_dirty);
      end
    end
`endif
  end

  // ---------------------------------------------------------------------------
  // Hart-facing outputs
  // ---------------------------------------------------------------------------
  assign o_haltreq = haltreq_q && park_ready_q;
  // Debug 0.13.2 sections 3.2 and 4.5 require a halt out of reset
  // before the first instruction. The first halt needs the park word
  // published, even if the loader owns the port across reset release.
  // Keep dmcontrol readback separate from the registered reset output
  // that drives the asynchronous reset synchronizers, and hold off
  // release of any independent core reset seen while haltreq is held.
  always_ff @(posedge i_clk) begin
    if (i_rst || dm_clear) o_ndmreset <= 1'b0;
    else if (dmcontrol_write)
      o_ndmreset <= wdata[1] || ((o_ndmreset || i_core_in_reset) && wdata[31] && !park_ready_q);
    else if (park_ready_q) o_ndmreset <= ndmreset_q;
    else if (i_core_in_reset && haltreq_q) o_ndmreset <= 1'b1;
  end
  always_ff @(posedge i_clk) begin
    if (i_rst || dm_clear) begin
      o_go <= 1'b0;
      o_go_addr <= riscv_pkg::DebugAbstractAddr;
    end else begin
      // A resume GO is raised only while the hart is seen in Debug Mode.
      o_go <= ((cmd_state_q == CmdGo) || ((res_state_q == ResGo) && i_debug_mode)) &&
          !i_go_taken && !unavail;
      o_go_addr <= (res_state_q == ResGo) ? riscv_pkg::DebugResumeAddr :
                                            riscv_pkg::DebugAbstractAddr;
    end
  end

  // ---------------------------------------------------------------------------
  // RVY: data2..data10 and the capability view of ddata
  // ---------------------------------------------------------------------------
  if (riscv_pkg::RVY) begin : gen_rvy_data
    localparam int unsigned XLEN = riscv_pkg::XLEN;
    localparam int unsigned MetaW = riscv_pkg::YMetaW;

    logic [31:0] data_hi_q[2:10];
    // The a0 view ends on the transfer or marker pulse, or on an idle edge
    // without a new command.
    logic view_scalar_q;  // 32/64-bit transfer: metadata reads zero
    logic view_tagged_q;  // aarsize 7 or no transfer: the tag moves too

    // The hart's write above data0/data1 (which the block above stores).
    logic [MetaW-1:0] hart_meta;
    logic hart_ctag;
    assign hart_meta = i_data_wdata[XLEN+:MetaW];
    assign hart_ctag = i_data_wdata[XLEN+MetaW];

    always_ff @(posedge i_clk) begin
      if (i_rst || dm_clear) begin
        for (int i = 2; i <= 10; i++) data_hi_q[i] <= '0;
        view_scalar_q <= 1'b0;
        view_tagged_q <= 1'b1;
`ifdef FROST_RVY
        view_write_ack_q <= 1'b0;
`endif
      end else begin
        if (dmi_write && sel_data_hi && !cmd_busy) data_hi_q[addr[3:0]-4'd4] <= wdata;
        // The hart's ddata write: a0 of a register read writes only its
        // selected argument words and releases the a0 view; a1 of a narrowed
        // or untagged write with postexec releases the view while keeping
        // data0..data10 intact; later program-buffer writes store the full
        // capability.
        if (i_data_we) begin
`ifdef FROST_RVY
          if (!view_write_ack_q) begin
            if (!view_scalar_q) begin
              data_hi_q[2] <= hart_meta[31:0];
              data_hi_q[3] <= hart_meta[63:32];
            end
            if (view_tagged_q) data_hi_q[10] <= {31'b0, hart_ctag};
          end
          view_write_ack_q <= 1'b0;
`else
          if (!view_scalar_q) begin
            data_hi_q[2] <= hart_meta[31:0];
            data_hi_q[3] <= hart_meta[63:32];
          end
          if (view_tagged_q) data_hi_q[10] <= {31'b0, hart_ctag};
`endif
          view_scalar_q <= 1'b0;
          view_tagged_q <= 1'b1;
        end
        if (cmd_accept) begin
          view_scalar_q <= cmd_transfer && !cmd_size_cap;
          view_tagged_q <= !cmd_transfer || (cmd_aarsize == 3'd7);
`ifdef FROST_RVY
          view_write_ack_q <= cmd_write_ack;
`endif
        end else if (!cmd_busy) begin
          view_scalar_q <= 1'b0;
          view_tagged_q <= 1'b1;
`ifdef FROST_RVY
          view_write_ack_q <= 1'b0;
`endif
        end
      end
    end
    assign data_hi_rdata = sel_data_hi ? data_hi_q[addr[3:0]-4'd4] : '0;

    // The root grants every permission and starts at zero. Only integrity
    // and top <= 2^XLEN can reject the raw value. Capture the mantissas and
    // the carry and borrow into bit 63 of the corrected address prefix.
    logic [MetaW-1:0] raw_meta, view_meta;
    logic [XLEN-1:0] raw_addr, prefix_mask;
    riscv_pkg::ydrv_t drv, drv_q;
    logic [13:0] mid_q, t_q;
    logic ones_q, zero_q, checked_q, data_write;
    assign raw_addr = {data1_q, data0_q};
    assign raw_meta = {data_hi_q[3], data_hi_q[2]};
    assign view_meta = view_scalar_q ? '0 : raw_meta;
    assign drv = riscv_pkg::yderive(raw_meta);
    assign prefix_mask = ~(XLEN'(0)) << (7'(drv.e) + 7'(riscv_pkg::YMW));
`ifdef FROST_RVY
    assign data_write = (i_data_we && !view_write_ack_q) || (dmi_write && !cmd_busy &&
        (addr == AddrData0 || addr == AddrData1 || sel_data_hi));
`else
    assign data_write = i_data_we || (dmi_write && !cmd_busy &&
        (addr == AddrData0 || addr == AddrData1 || sel_data_hi));
`endif
    always_ff @(posedge i_clk) begin
      if (i_rst || dm_clear) checked_q <= 1'b0;
      else checked_q <= !data_write;
      drv_q <= drv;
      mid_q <= 14'(raw_addr >> drv.e);
      t_q <= {drv.t_msb, raw_meta[25:17], raw_meta[riscv_pkg::YMetaEF] ? raw_meta[16:14] : 3'b0};
      ones_q <= (~raw_addr[62:0] & prefix_mask[62:0]) == '0;
      zero_q <= (raw_addr[62:0] & prefix_mask[62:0]) == '0;
    end

    // For E < 50 the correction adds one to the prefix when the
    // mantissa is below R and the address is not, or subtracts one in
    // the opposite case. The top MSB correction yields B[63] & !T[63].
    // In that case the adjacent prefixes straddle zero, so T is above
    // the root exactly when the top mantissa is nonzero. For E >= 50
    // the mantissas themselves supply the high bits.
    logic a_hi, carry_in, b63, t63, above_root, view_ctag;
    assign a_hi = mid_q < drv_q.r;
    assign carry_in = a_hi ? zero_q : ones_q;
    assign b63 = raw_addr[63] ^ (carry_in && (a_hi != drv_q.b_hi));
    assign t63 = raw_addr[63] ^ (carry_in && (a_hi != drv_q.t_hi));
    always_comb begin
      case (drv_q.e)
        6'd52: above_root = t_q[12] && (|t_q[11:0]);
        6'd51: above_root = t_q[13] && (|t_q[12:0]);
        6'd50: above_root = raw_meta[13] && !t_q[13] && (|t_q[12:0]);
        default: above_root = b63 && !t63 && (|t_q);
      endcase
    end
    // A writer invalidates the check of the previous value. The first
    // command GO and the next serialized CSR read both follow this edge.
    assign view_ctag = view_tagged_q && !view_scalar_q && data_hi_q[10][0] &&
        checked_q && !drv_q.malformed && !above_root;
    assign o_data = {view_ctag, view_meta, raw_addr};

`ifdef FORMAL
    logic f_past_valid = 1'b0;
    logic reference_tag;
    assign reference_tag = view_tagged_q && !view_scalar_q && data_hi_q[10][0] &&
        riscv_pkg::ysubset(riscv_pkg::ymake(raw_addr, view_meta, 1'b0), riscv_pkg::YRootVal);
`ifdef FROST_RVY
    // Independent command-acceptance and a1-schedule reference derived from
    // raw DMI inputs, state registers and command bits (no shared decode).
    logic f_dmi_valid, f_dmi_rd, f_dmi_wr, f_dm_clear;
    logic f_cmd_wr, f_auto_data, f_auto_progbuf, f_cmd_start;
    logic [31:0] f_cmd_word;
    logic f_cmd_supported, f_hart_ready, f_expect_accept;
    logic f_expect_postexec, f_expect_ack;
    assign f_dmi_valid = (i_dmi_req_valid || dmi_req_pending_q) && !i_dmi_cancel;
    assign f_dmi_rd = f_dmi_valid && (i_dmi_req_op == 2'd1);
    assign f_dmi_wr = f_dmi_valid && (i_dmi_req_op == 2'd2);
    assign f_dm_clear = !dmactive_q || (f_dmi_wr && (i_dmi_req_addr == AddrDmcontrol) &&
        !i_dmi_req_data[0]);
    assign f_cmd_wr = f_dmi_wr && dmactive_q && (i_dmi_req_addr == AddrCommand);
    assign f_auto_data = dmactive_q && (f_dmi_rd || f_dmi_wr) &&
        ((i_dmi_req_addr == AddrData0 && autoexecdata_q[0]) ||
         (i_dmi_req_addr == AddrData1 && autoexecdata_q[1]));
    assign f_auto_progbuf = dmactive_q && (f_dmi_rd || f_dmi_wr) &&
        (i_dmi_req_addr[6:3] == AddrProgbuf0[6:3]) && autoexecprogbuf_q[i_dmi_req_addr[2:0]];
    assign f_cmd_start = f_cmd_wr || f_auto_data || f_auto_progbuf;
    assign f_cmd_word = f_cmd_wr ? i_dmi_req_data : command_q;
    assign f_cmd_supported = (f_cmd_word[31:24] == 8'd0) && !f_cmd_word[23] && !f_cmd_word[19] &&
        (!f_cmd_word[17] ||
         ((f_cmd_word[15:5] == 11'h080) &&
          ((!f_cmd_word[16] && (f_cmd_word[22:20] == 3'd2)) ||
           (f_cmd_word[22:20] == 3'd3) ||
           (f_cmd_word[22:20] == 3'd4) ||
           (f_cmd_word[22:20] == 3'd7))));
    assign f_hart_ready = (cmderr_q == CmderrNone) && (cmd_state_q == CmdIdle) &&
        (res_state_q == ResIdle) && i_debug_mode &&
        !(i_core_in_reset || o_ndmreset || i_hart_fatal_stop) && i_parked;
    assign f_expect_accept = f_cmd_start && f_hart_ready && f_cmd_supported;
    assign f_expect_postexec = f_cmd_word[18];
    assign f_expect_ack = f_cmd_word[17] && f_cmd_word[16] && f_cmd_word[18] &&
        ((f_cmd_word[22:20] == 3'd3) || (f_cmd_word[22:20] == 3'd4));
`endif
    always_ff @(posedge i_clk) f_past_valid <= 1'b1;
    always_ff @(posedge i_clk) begin
      if (f_past_valid) begin
        p_debug_tag_exact :
        assert (view_ctag == (reference_tag && !$past(i_rst || dm_clear || data_write)));
        if (view_ctag) begin
          p_debug_tag_well_formed : assert (!riscv_pkg::ymalformed(view_meta));
          p_debug_tag_root_subset : assert (reference_tag);
        end
        if (!view_tagged_q) p_debug_untagged_view : assert (!o_data[XLEN+MetaW]);
        if (view_scalar_q) p_debug_scalar_view : assert (o_data[XLEN+:MetaW+1] == '0);
`ifdef FROST_RVY
        if ($past(!i_rst && !f_dm_clear && i_data_we && !f_expect_accept))
          p_debug_post_transfer_full_view :
          assert (!view_scalar_q && view_tagged_q && !view_write_ack_q);
        if ($past(!i_rst && !f_dm_clear && i_data_we && view_write_ack_q &&
                  !(f_dmi_wr && (cmd_state_q == CmdIdle))))
          p_debug_write_ack_preserves_data :
          assert ({data_hi_q[10], data_hi_q[3], data_hi_q[2], data1_q, data0_q} ==
                  $past({data_hi_q[10], data_hi_q[3], data_hi_q[2], data1_q, data0_q}));
        if ($past(!i_rst && !f_dm_clear && i_data_we && !view_write_ack_q &&
                  !(f_dmi_wr && (cmd_state_q == CmdIdle)))) begin
          if ($past(view_scalar_q))
            p_debug_scalar_read_preserves_meta :
            assert ({data_hi_q[3], data_hi_q[2]} == $past({data_hi_q[3], data_hi_q[2]}));
          if ($past(!view_tagged_q))
            p_debug_untagged_read_preserves_tag_word :
            assert (data_hi_q[10] == $past(data_hi_q[10]));
        end
        if ($past(!i_rst && !f_dm_clear && f_expect_accept)) begin
          p_debug_postexec_write_ack_insn :
          assert (abs_word_q[1] == ($past(f_expect_ack) ? InsnDdataAck :
                                    ($past(f_expect_postexec) ? InsnNop : InsnEbreak)));
          p_debug_postexec_write_ack_flag : assert (view_write_ack_q == $past(f_expect_ack));
        end
        if ($past(!i_rst && !f_dm_clear && (cmd_state_q == CmdIdle) && !f_expect_accept))
          p_debug_idle_full_view :
          assert (!view_scalar_q && view_tagged_q && !view_write_ack_q);
        c_debug_tag_offered : cover (view_ctag);
        c_debug_tag_refused :
        cover (checked_q && view_tagged_q && !view_scalar_q && data_hi_q[10][0] && !view_ctag);
        c_debug_write_ack_restores_tag :
        cover ($past(!i_rst && !f_dm_clear && i_data_we && view_write_ack_q && view_scalar_q) &&
               view_ctag);
        c_debug_read_clears_scalar_view :
        cover ($past(!i_rst && !f_dm_clear && i_data_we && !view_write_ack_q && view_scalar_q) &&
               !view_scalar_q && view_tagged_q);
        c_debug_progbuf_autoexec_write_ack :
        cover ($past(!i_rst && !f_dm_clear && f_expect_accept && f_auto_progbuf &&
                     (i_dmi_req_addr == AddrProgbuf0) && f_expect_ack &&
                     (f_cmd_word[22:20] == 3'd4)) &&
               (abs_word_q[1] == InsnDdataAck) && view_write_ack_q);
`endif
      end
    end
`endif
  end else begin : gen_no_rvy_data
    assign data_hi_rdata = '0;
    assign o_data = {data1_q, data0_q};
  end

`ifndef SYNTHESIS
  // A resume GO raised in Debug Mode can read 1 on the first clock outside it,
  // while the sequencer sees the exit. Any other GO outside Debug Mode is an
  // error.
  logic debug_mode_seen_q;  // i_debug_mode on the previous clock
  logic go_exit_clock;
  assign go_exit_clock = (res_state_q == ResGo) && debug_mode_seen_q;
  always_ff @(posedge i_clk) begin
    debug_mode_seen_q <= i_debug_mode;
    if (i_rst || !dmactive_q) reset_seen_q <= 1'b1;
    if (reset_seen_q && !i_rst && dmactive_q) begin
      if ((cmd_state_q == CmdGo) && (res_state_q == ResGo))
`ifdef FROST_SIM_ASSERTIONS
        assert (1'b0) else
`endif
        $error("debug_module: command and resume go requests overlap");
      if (o_go && !i_debug_mode && !go_exit_clock)
`ifdef FROST_SIM_ASSERTIONS
        assert (1'b0) else
`endif
        $error("debug_module: go requested outside Debug Mode");
    end
  end
`endif

`ifdef DEBUG_GO_PIPELINE_PROOF
  logic f_go_past_valid = 1'b0;
  always_ff @(posedge i_clk) begin
    f_go_past_valid <= 1'b1;
    if (!f_go_past_valid) assume (i_rst);
    assume (!i_go_taken || o_go);
    if (f_go_past_valid) begin
      assert (!(cmd_busy && res_busy));
      if (o_go) begin
        assert ((cmd_state_q == CmdGo) ^ (res_state_q == ResGo));
        assert (o_go_addr == ((res_state_q == ResGo) ? riscv_pkg::DebugResumeAddr :
                                                               riscv_pkg::DebugAbstractAddr));
      end
      if ($past(i_rst || dm_clear || i_go_taken)) assert (!o_go);
      if ($past(i_rst || dm_clear)) p_reset_clears_ack : assert (!resumeack_q);
      if ($past(i_go_taken)) assert (cmd_state_q != CmdGo && res_state_q != ResGo);
      // Check both outcomes on every edge, including after a stop or reset.
      // A resume GO also falls once the hart is seen outside Debug Mode.
      if ($past(o_go && !i_go_taken && !i_rst && !dm_clear &&
                !(res_state_q == ResGo && !i_debug_mode))) begin
        assert (o_go == !$past(i_core_in_reset || o_ndmreset || i_hart_fatal_stop));
        assert (o_go_addr == $past(o_go_addr));
      end
      if ($past((cmd_state_q == CmdGo || (res_state_q == ResGo && i_debug_mode)) &&
                !i_rst && !dm_clear && !i_go_taken))
        assert (o_go == !$past(i_core_in_reset || o_ndmreset || i_hart_fatal_stop));
      // A resume GO is high only after a Debug Mode clock, so it can read 1
      // for one clock outside Debug Mode and never for two.
      if (o_go && res_state_q == ResGo) assert ($past(i_debug_mode));
      // A pending resume seen outside Debug Mode ends in every state and
      // drops GO.
      if ($past(res_busy && !i_debug_mode && !i_rst && !dm_clear))
        assert (!res_busy && !o_go);
      if ($past(i_hart_fatal_stop)) begin
        assert (cmd_state_q == CmdIdle && res_state_q == ResIdle);
      end
      if (i_hart_fatal_stop) assert (unavail && !halted);
      if ($past(i_hart_fatal_stop || i_core_in_reset || o_ndmreset)) assert (!o_go && !res_busy);
      if ($past((i_core_in_reset || o_ndmreset) &&
                (cmd_state_q == CmdSync || cmd_state_q == CmdGo)))
        assert (!cmd_busy);
      if (res_busy) assert (!resumeack_q);
      if ($past(unavail && res_busy)) assert (!resumeack_q);
      // A fresh effective request clears even a coincident completion.
      // A suppressed request leaves that completion acknowledged.
      if ($past(dmcontrol_write && wdata[30] && !wdata[31] && !i_rst && !dm_clear))
        assert (!resumeack_q);
      if ($past(res_busy && !i_debug_mode && !unavail && !i_rst && !dm_clear &&
                !(dmcontrol_write && wdata[30] && !wdata[31])))
        assert (resumeack_q);
      // Only a pending resume seen outside Debug Mode sets resumeack.
      if (resumeack_q && !$past(resumeack_q))
        assert ($past(res_busy && !i_debug_mode && !unavail));
      if ($past(dmcontrol_write && !wdata[0])) assert (!dmactive_q);
      if (!dmactive_q) assert (!o_haltreq && !o_ndmreset && !o_go && !cmd_busy && !res_busy);
      if (dmactive_rise) assert (!park_ready_q && !o_haltreq);
      if ($past(!park_ready_q && (dmactive_rise || !slice_clean)))
        assert (!park_ready_q && !o_haltreq);
      if (haltreq_q && $past(park_ready_q || (slice_clean && !dmactive_rise)))
        assert (o_haltreq);
      if ($past(o_ndmreset) && !o_ndmreset) assert (!haltreq_q || o_haltreq);
      if (ndmreset_q) assert (o_ndmreset);
      if (!ndmreset_q && (!haltreq_q || $past(park_ready_q))) assert (!o_ndmreset);
      if ($past(i_core_in_reset && !i_rst && !dm_clear) && haltreq_q && !o_haltreq)
        assert (o_ndmreset);
      if ($past(!o_ndmreset && !i_core_in_reset) && !ndmreset_q) assert (!o_ndmreset);
      cover ($past(o_ndmreset && !ndmreset_q && haltreq_q) && !o_ndmreset && o_haltreq);
      cover ($past(!o_ndmreset && i_core_in_reset && !ndmreset_q && haltreq_q && !park_ready_q) &&
             o_ndmreset && !ndmreset_q);
      cover ($past(i_hart_fatal_stop && !i_rst && !dm_clear && cmd_busy));
      cover ($past(i_hart_fatal_stop && !i_rst && !dm_clear && res_busy));
      cover (o_go && i_go_taken && o_go_addr == riscv_pkg::DebugAbstractAddr);
      cover (o_go && i_go_taken && o_go_addr == riscv_pkg::DebugResumeAddr);
      cover (o_go && $past(o_go) && !i_go_taken);
      cover ($past(f_go_past_valid && o_go && i_rst) && !o_go);
      cover ($past(o_go && !i_rst && dm_clear) && !dmactive_q);
      cover ($past(o_go && i_core_in_reset && !i_rst && !dm_clear) && !o_go);
      // ndmreset alone withdraws a presented GO and cancels a resume whose
      // slice is already clean.
      cover ($past(o_go && o_ndmreset && !i_core_in_reset && !i_hart_fatal_stop &&
                   !i_go_taken && !i_rst && !dm_clear) && !o_go);
      cover ($past(res_state_q == ResSync && slice_clean && o_ndmreset && !i_core_in_reset &&
                   !i_hart_fatal_stop && !i_rst && !dm_clear) && !res_busy);
      cover ($past(res_state_q == ResWait && i_core_in_reset && !i_debug_mode &&
                   !i_rst && !dm_clear) && !resumeack_q);
      // A resumereq that sets ndmreset on the edge where a resume completes.
      cover ($past(res_state_q == ResWait && !i_debug_mode && !unavail && !i_rst && !dm_clear &&
                   dmcontrol_write && wdata[30] && !wdata[31] && wdata[1]) && !resumeack_q);
      // The same overlap with no reset and with the hart already running.
      cover ($past(res_state_q == ResWait && !i_debug_mode && !unavail && !i_rst && !dm_clear &&
                   dmcontrol_write && wdata[30] && !wdata[31] && !wdata[1]) && !resumeack_q);
      cover ($past(haltreq_q && !o_haltreq && !park_ready_q) && o_haltreq);
      // A program's own dret ends a resume before the hart takes GO: while the
      // slice is being published, and with the resume GO up.
      cover ($past(res_state_q == ResSync && !slice_clean && !i_debug_mode && !unavail &&
                   !i_rst && !dm_clear) && resumeack_q);
      c_reset_clears_ack : cover ($past(resumeack_q && i_rst) && !resumeack_q);
      c_clear_races_resume : cover ($past(res_busy && !i_debug_mode && !unavail &&
                                         !i_rst && dm_clear && !resume_write) && !resumeack_q);
      cover ($past(o_go && res_state_q == ResGo && !i_debug_mode && !unavail && !i_go_taken &&
                   !i_rst && !dm_clear) && resumeack_q && !o_go);
    end
  end
`endif

endmodule : debug_module
