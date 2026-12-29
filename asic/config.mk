#    Copyright 2026 Two Sigma Open Source, LLC
#
#    Licensed under the Apache License, Version 2.0 (the "License");
#    you may not use this file except in compliance with the License.
#    You may obtain a copy of the License at
#
#        http://www.apache.org/licenses/LICENSE-2.0
#
#    Unless required by applicable law or agreed to in writing, software
#    distributed under the License is distributed on an "AS IS" BASIS,
#    WITHOUT WARRANTIES OR CONDITIONS OF ANY KIND, either express or implied.
#    See the License for the specific language governing permissions and
#    limitations under the License.

# OpenROAD-flow-scripts design configuration for FROST on Nangate45. Run it
# with asic/orfs.py, which writes $(WORK_HOME)/sources.mk before calling the
# flow's Makefile.

export DESIGN_NAME = platform_top
export DESIGN_NICKNAME = frost
export PLATFORM = nangate45

# VERILOG_FILES: the frost.f sources, with the NIC and MAC/PCS converted by
# sv2v.
export FROST_ROOT = $(abspath $(dir $(DESIGN_CONFIG))..)
include $(WORK_HOME)/sources.mk

# Portable RTL (no FROST_XILINX_PRIMS) with the cached tier ending at the DDR
# AXI port instead of the behavioral DDR model. FROST_SRAM_MACROS builds the
# RAM wrappers' memories (hw/rtl/lib/ram) in asic/sram. The L2 holds 256 KiB,
# where the X3's holds 2 MiB, which keeps the die, and the memory that the
# flow's steps need with it, smaller (asic/README.md). Match frost.sv's
# 256 KiB low data RAM and disable raw loopback for independent MAC clocks.
export VERILOG_DEFINES = -DSYNTHESIS -DFROST_SRAM_MACROS
export VERILOG_TOP_PARAMS = ENABLE_CACHED_TIER 1 USE_BEHAVIORAL_DDR 0 L2_CACHE_BYTES 262144 MEM_SIZE_BYTES 262144 MAC_CLOCKS_SHARED 0 RAW_LOOPBACK 0
ifneq ($(FROST_CPU_CLOCK_PERIOD),)
export FROST_CPU_CLOCK_PERIOD
export VERILOG_TOP_PARAMS += ASYNC_CPU_CLOCK 1
endif
export SYNTH_CANONICALIZE_TCL = $(DESIGN_DIR)/canonicalize.tcl

# The SRAM macros that asic/openram.py generates with OpenRAM, one directory
# each, and the modules that build the wrappers' memories from them. The
# flow has the macros' abstract LEF and Liberty views but not their layouts,
# so the final GDS leaves their cells empty.
SRAM_MACRO_DIRECTORIES = $(sort $(wildcard $(FROST_ROOT)/asic/sram/macros/*))
export VERILOG_FILES += \
  $(FROST_ROOT)/asic/sram/frost_sram_1w1r.sv \
  $(FROST_ROOT)/asic/sram/frost_sram_2rw.sv
export ADDITIONAL_LEFS = $(foreach macro,$(SRAM_MACRO_DIRECTORIES),$(macro)/$(notdir $(macro)).lef)
export ADDITIONAL_LIBS = $(foreach macro,$(SRAM_MACRO_DIRECTORIES),$(macro)/$(notdir $(macro)).lib)
export GDS_ALLOW_EMPTY = sram_.*
export PRE_PDN_TCL = $(DESIGN_DIR)/sram_power.tcl
export POST_PDN_TCL = $(DESIGN_DIR)/check_power_grid.tcl

# After canonicalize.tcl maps the cached fetch arrays and RX lengths,
# remaining inferred memories over SYNTH_MEMORY_MAX_BITS keep one row
# each in flip-flops. Smaller ones become flip-flops at full depth.
export SYNTH_MOCK_LARGE_MEMORIES = 1
export SYNTH_MEMORY_MAX_BITS = 4096

export SDC_FILE = $(DESIGN_DIR)/constraint.sdc
# ORFS copies this value straight to ABC's -D argument in ps. The SDC
# and the optional override are both in ns. abc_speed.script currently
# ignores this target. Keep the fractional ps of a four-decimal override.
export ABC_CLOCK_PERIOD_IN_PS := $(shell awk -v override="$(FROST_CORE_CLOCK_PERIOD)" \
  '/^set clk_period / {print 1000 * (override != "" ? override : $$3); exit}' \
  $(FROST_ROOT)/asic/constraint.sdc)
ifeq ($(ABC_CLOCK_PERIOD_IN_PS),)
$(error Cannot determine the core clock period for ABC)
endif
# Writes reports/.../6_clock_slack.rpt for asic/orfs.py's summary.
export POST_FINAL_REPORT_TCL = $(DESIGN_DIR)/clock_slack.tcl
# Clock tree synthesis takes its root nets, those of the clock ports, from
# -clk_nets rather than from the SDC's clocks: constraint.sdc generates each
# clock's I/O copy at a register's clock pin, on its master's net, and clock
# tree synthesis would take the copy for a second clock on that net and stop
# (CTS-0114). The other arguments are ORFS's defaults. A clock added to
# constraint.sdc needs its port here.
export CTS_ARGS = -sink_clustering_enable -repair_clock_nets \
  -clk_nets {i_clk i_clk_div4 i_nic_tx_clk i_nic_rx_clk i_jtag_tck}

ifneq ($(FROST_CPU_CLOCK_PERIOD),)
export CTS_ARGS = -sink_clustering_enable -repair_clock_nets \
  -clk_nets {i_clk i_cpu_clk i_clk_div4 i_nic_tx_clk i_nic_rx_clk i_jtag_tck}
endif

# Skip the formal equivalence check between the synthesized and final
# netlists. On this design it needs over 40 GB of memory and spends more than
# 13 minutes just loading the netlists.
export LEC_CHECK = 0

# The core holds the SRAM macros where asic/macro_placement.tcl puts them,
# with a 120 um ring around them and an 800 um band for the logic between
# the top band and the instruction memory's. The third row of the bottom
# band adds 859.41 um of data RAM and a 40 um gap. The die adds another
# 15 um on each side for the pins.
export DIE_AREA = 0 0 5130 9005
export CORE_AREA = 15 15 5115 8990
export MACRO_PLACEMENT_TCL = $(DESIGN_DIR)/macro_placement.tcl
# The pins go on the left and right edges, which pass the logic band, not
# on the top and bottom edges, which run along the macros.
export PLACE_PINS_ARGS = -exclude top:* -exclude bottom:*
# The initial placement target is its lower bound plus a tenth of the
# remaining room and 0.01. Whitespace gives routes room around the SRAM macros.
export PLACE_DENSITY_LB_ADDON = 0.10
# Move each clock-domain synchroniser's stages together after global
# placement, so that wire delay does not eat into their settling time.
export POST_GLOBAL_PLACE_TCL = $(DESIGN_DIR)/place_synchronizers.tcl
# Repair after global routing, over its wires: buffer and resize for slew and
# capacitance, then fix setup and hold timing. Without these repairs, the
# routed design had over 4,000 slew and capacitance violations and failed hold.
# These calls can dominate global routing. See "The whole flow" in README.md
# for measured times and "Testing routing without incremental repair" for a
# separate routing experiment.
export SKIP_INCREMENTAL_REPAIR = 0
# Hold repair, here and at clock tree synthesis, keeps this margin in ns at
# each endpoint, so that extracted parasitics do not turn it into a violation.
export HOLD_SLACK_MARGIN = 0.02
# Skip the antenna repair after global routing. It has nothing to repair
# here: the platform has no antenna diode cell, and it finds no violation.
# The placement check that follows it builds a grid of the core's placement
# sites, which raised global routing's peak memory by 4.5 GB.
export SKIP_ANTENNA_REPAIR = 1
# Skip antenna repair after detailed routing too: the platform has no diode
# cell to insert. detail_route.tcl still checks the antennas of the final
# routes and writes reports/.../drt_antennas.log.
export SKIP_ANTENNA_REPAIR_POST_DRT = 1
# Detailed routing keeps detail_route.tcl's default arguments, which include
# its own pin access. Do not add -no_pin_access: the repairs after global
# routing add and move cells after global routing's pin access, which leaves
# its saved access points stale.

# Global placement without the I/O diverged at OpenROAD's default of 1.05
# for the density penalty's largest growth per iteration: near iteration 470
# the wirelength grew a hundredfold and the step ran to the 5,000-iteration
# limit, hours later. At 1.03 the same netlist converges in about 1,000
# iterations. ORFS passes these arguments to both global placement steps.
# asic/orfs.py stops the flow if a placement diverges anyway.
export GLOBAL_PLACEMENT_ARGS = -max_phi_coef 1.03

# PDN generation drops a via that it cannot fit and carries on, which can
# leave a strap unconnected. Fail the floorplan stage on any dropped via.
.PHONY: frost-check-pdn
frost-complete-floorplan: frost-check-pdn
frost-check-pdn:
	@$(PYTHON_EXE) $(FROST_ROOT)/asic/orfs.py check-pdn $(LOG_DIR)/2_4_floorplan_pdn.log

# orfs.py orders each of these goals after all the ORFS goals for its
# stage, including do-gds on a resume. Neither a log nor a GDS proves that
# its producer exited successfully. Keep the goals strictly sequential.
.NOTPARALLEL:
FROST_COMPLETIONS = $(addprefix frost-complete-,synth floorplan place cts grt route finish)
.PHONY: $(FROST_COMPLETIONS)
$(FROST_COMPLETIONS):
	@touch $(WORK_HOME)/.$@
