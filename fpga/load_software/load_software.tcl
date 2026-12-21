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

# Load low-BRAM and optional cached-DDR software images over JTAG-AXI.

if {$argc < 3 || $argc > 7} {
    puts "Usage: vivado -source load_software.tcl -tclargs <project_root> <app_name> <hw_target> \[remote_host\] \[has_ddr\] \[hw_server_url\] \[board_name\]"
    exit 1
}
set project_root [lindex $argv 0]
set software_application_name [lindex $argv 1]
set hw_target [lindex $argv 2]
if {$hw_target eq ""} {
    puts stderr "Error: a nonempty exact hardware target is required"
    exit 1
}
# has_ddr: the bitstream has the DDR loader's JTAG-AXI master (jtag_axi_ddr) and
# the DDR-backed cached region. load_software.py passes it from BOARD_CONFIG.
set has_ddr 0
if { $argc >= 5 } {
    set has_ddr [lindex $argv 4]
}
if {$has_ddr ne "0" && $has_ddr ne "1"} {
    puts stderr "Error: has_ddr must be 0 or 1"
    exit 1
}
# The Python loader always supplies the board. Direct Tcl callers can omit it.
set board_name [lindex $argv 6]
if {$argc == 7 && $board_name ni {x3 vcu118}} {
    puts stderr "Error: Invalid board '$board_name'. Expected x3 or vcu118"
    exit 1
}

set coremark_pro_apps [list coremark_pro_core coremark_pro_cjpeg \
                            coremark_pro_linear_alg coremark_pro_loops \
                            coremark_pro_nnet coremark_pro_parser \
                            coremark_pro_radix2 coremark_pro_sha \
                            coremark_pro_zip]

# Mirrors load_software.py VALID_APPS.
set valid_apps [list bootrom amo_irq_torture asid_test bpred_probe bpred_trap_pair_test branch_pred_test c_ext_test cbo_mgmt_test call_stress cf_ext_test copy_pair coremark \
                     {*}$coremark_pro_apps csr_test imsic_csr_test imsic_msi_test imsic_aplic_coexist_test debug_target ddr_atomic_test ddr_bench ddr_exec_test ddr_heap_test \
                     ddr_smc_test ddr_test dma_torture dram_timing fencei_jit_bench fplat_probe freertos_demo fpu_assembly_test fpu_test full_line_test \
                     hello_world irq_take_hold_test isa_test itlb_test l1i_set_test l2_capacity_chase linux_irq_active_ddr_test linux_boot linux_irq_ddr_test linux_irq_stack_slot_test lq_stale_slot_probe memerr_readback x3_ue_each_ddr_read \
                     memory_test misaligned_test mispen_probe sysreset_test nic_bench nic_cmo_loopback nic_echo nic_loopback odd_halfword_pred_test opensbi_smoke packet_parser pd_itt_slot2 pde_return_hazard perf_off_test pma_fault_test print_clock_speed ptw_coherence_test ras_stress_test ras_test \
                     smc_predict_test smode_test spanning_test sprintf_test sscofpmf_test store_fill_bench strings_test sum_toggle_test svpbmt_cmo_test tick_torture tomasulo_perf \
                     tomasulo_test uart_echo umode_test vec_arith_test vec_crypto_exec_test vec_ff_test vec_fp_test \
                     vec_index_test vec_integer_test vec_mem_reserved_forms_test vec_mem_source_eew_test vec_mem_test vec_order_test vec_segment_test \
                     vec_source_eew_test vec_state_test vec_stride_test vec_vsetvl_test vec_vstart_reload_test \
                     vec_vtype_handoff_test vm_test ddr_walk x3_ecc_capture_order]

if { [lsearch -exact $valid_apps $software_application_name] == -1 } {
    puts "Error: Invalid software app '$software_application_name'"
    puts "Valid apps: [join $valid_apps {, }]"
    exit 1
}

# The low-BRAM image. The CoreMark-PRO workloads share one build directory,
# sw/apps/coremark_pro.
set firmware_application_name $software_application_name
if { [lsearch -exact $coremark_pro_apps $software_application_name] != -1 } {
    set firmware_application_name coremark_pro
}
set firmware_text_file ${project_root}/sw/apps/${firmware_application_name}/sw.txt
if {![file isfile $firmware_text_file] || ![file readable $firmware_text_file] || [file size $firmware_text_file] == 0} {
    puts stderr "Error: missing, unreadable, or empty BRAM image: $firmware_text_file"
    exit 1
}

set ddr_text_file ${project_root}/sw/apps/${firmware_application_name}/sw_ddr.txt
if {$has_ddr && (![file isfile $ddr_text_file] || ![file readable $ddr_text_file])} {
    error "Missing or unreadable DDR image: $ddr_text_file"
}
# The build emits an empty file for no payload. Even one word needs a write.
set load_ddr [expr {$has_ddr && [file size $ddr_text_file] > 0}]
set preserve_ddr [expr {$software_application_name in {ddr_walk x3_ecc_capture_order}}]
if {$load_ddr && ($preserve_ddr || $software_application_name eq "irq_take_hold_test")} {
    error "Expected a BRAM-only image for $software_application_name"
}

# Load the BRAM and DDR write helpers.
set script_dir [file dirname [file normalize [info script]]]
source ${script_dir}/file_to_bram.tcl
source ${script_dir}/file_to_ddr.tcl

# Reject a blank image before even probing the AXI masters.
set first_word_fd [open $firmware_text_file r]
try {
    set first_word [read_bram_word $first_word_fd]
} finally {
    close $first_word_fd
}
if {$first_word eq ""} {
    error "BRAM image contains no data words: $firmware_text_file"
}

source ${script_dir}/../common/hw_session.tcl
frost_hw_session [lindex $argv 3] [lindex $argv 5] $hw_target {

set device [lindex [get_hw_devices] 0]
if {$board_name ne ""} {
    frost_check_hw_part $board_name $device
}
refresh_hw_device $device
reset_hw_axi [get_hw_axis -of_objects $device]

# Fetch ILA (build.py --debug-ila): the refresh above resets an armed ILA, so
# the hook that capture_fetch_ila.py writes arms it here, before the program
# this load starts can run.
if {[info exists ::env(FROST_ILA_ARM_HOOK)] && $::env(FROST_ILA_ARM_HOOK) ne ""} {
    current_hw_device $device
    puts "Arming the fetch ILA from $::env(FROST_ILA_ARM_HOOK)"
    source $::env(FROST_ILA_ARM_HOOK)
}

# Identify the JTAG-AXI masters. A DDR-enabled bitstream carries two of them,
# the BRAM loader and the DDR loader, and enumeration order is unstable, so
# match on the debug-core cell name first. When CELL_NAME is unavailable, write
# and read back address zero: the DDR master echoes the data, while the BRAM
# controller's read path is tied off and returns zero. The probe overwrites
# word zero; the BRAM load rewrites it, as does a DDR image if one is loaded.
proc find_hw_axi_by_cell {pattern} {
    foreach axi [get_hw_axis] {
        set cell ""
        catch {set cell [get_property CELL_NAME $axi]}
        if {$cell ne "" && [string match $pattern $cell]} {
            return [get_property NAME $axi]
        }
    }
    return ""
}

proc probe_hw_axi_echoes {axi_name} {
    # Returns 1 if a write to address 0 reads back (DDR), 0 if it reads zero
    # (the BRAM controller, whose read data is tied off).
    catch {delete_hw_axi_txn probe_wr}
    catch {delete_hw_axi_txn probe_rd}
    try {
        create_hw_axi_txn probe_wr [get_hw_axis $axi_name] \
            -type write -address 0x00000000 -len 1 -data {A5A5A5A5}
        run_hw_axi [get_hw_axi_txns probe_wr]
        create_hw_axi_txn probe_rd [get_hw_axis $axi_name] \
            -type read -address 0x00000000 -len 1
        run_hw_axi [get_hw_axi_txns probe_rd]
        set data [string trim [get_property DATA [get_hw_axi_txns probe_rd]]]
        if {[regexp -nocase {^(0x)?0*a5a5a5a5$} $data]} {return 1}
        if {[regexp -nocase {^(0x)?0+$} $data]} {return 0}
        error "Unexpected AXI probe data from $axi_name: $data"
    } finally {
        catch {delete_hw_axi_txn probe_wr}
        catch {delete_hw_axi_txn probe_rd}
    }
}

set all_hw_axis [get_hw_axis]
set bram_axi ""
set ddr_axi ""
if {$preserve_ddr} {
    # A probe write would invalidate the test of the first initialized word.
    source [file join $script_dir .. common ddr_axi.tcl]
    set ddr_axi [find_ddr_hw_axi]
    if {[llength $all_hw_axis] != 2 || $ddr_axi eq ""} {
        error "Cannot identify both masters without writing DDR"
    }
    foreach axi $all_hw_axis {
        set name [get_property NAME $axi]
        if {$name ne $ddr_axi} {set bram_axi $name}
    }
} elseif {[llength $all_hw_axis] == 1} {
    set bram_axi [get_property NAME [lindex $all_hw_axis 0]]
    if {$has_ddr && [probe_hw_axi_echoes $bram_axi]} {
        puts "Error: only one JTAG-AXI master enumerated, and it echoes like the"
        puts "DDR loader: the BRAM loader is missing from the debug chain."
        error "BRAM-loader JTAG-AXI master is missing"
    }
} else {
    set bram_axi [find_hw_axi_by_cell "*jtag_to_axi_bridge*"]
    set ddr_axi [find_hw_axi_by_cell "*jtag_axi_ddr*"]
    if {$bram_axi eq "" || $ddr_axi eq ""} {
        if {[llength $all_hw_axis] != 2} {
            error "Expected two JTAG-AXI masters for memory identification"
        }
        puts "CELL_NAME unavailable; probing JTAG-AXI masters to identify them..."
        # With two masters, one probe identifies both by elimination.
        set first_name [get_property NAME [lindex $all_hw_axis 0]]
        set second_name [get_property NAME [lindex $all_hw_axis 1]]
        if {[probe_hw_axi_echoes $first_name]} {
            set ddr_axi $first_name
            set bram_axi $second_name
        } else {
            set bram_axi $first_name
            set ddr_axi $second_name
        }
    }
    if {$bram_axi eq ""} {
        puts "Error: could not identify the BRAM-loader JTAG-AXI master"
        error "Could not identify the BRAM-loader JTAG-AXI master"
    }
}
set axi_report "JTAG-AXI masters: BRAM loader = ${bram_axi}"
if {$ddr_axi ne ""} {
    append axi_report ", DDR loader = ${ddr_axi}"
}
puts $axi_report

set bram_base_address 0x00000000
if {$load_ddr && $ddr_axi eq ""} {
    error "The software has a DDR image but the DDR-loader JTAG-AXI master is missing"
}

# Load DDR first, with the CPU held in reset. The rst_assert write starts the
# image reset, which releases after the last
# low-BRAM write. A multi-MB DDR load takes longer, so file2ddr keeps re-arming
# it with BRAM writes and the CPU never runs a partial image. The BRAM load
# that follows extends the reset, and reset invalidates the caches, so the new
# program cannot hit stale lines from an earlier DDR image.
if {$load_ddr} {
    create_hw_axi_txn rst_assert [get_hw_axis $bram_axi] \
        -type write -address 0x00000000 -len 1 -data $first_word
    run_hw_axi [get_hw_axi_txns rst_assert]
    set ddr_word_count [expr {[file size $ddr_text_file] / 9}]
    puts "Loading ~${ddr_word_count} words into DDR via ${ddr_axi} (bursts, CPU held in reset)..."
    file2ddr $ddr_text_file $ddr_axi 256 $bram_axi $first_word
}

# Write the low-BRAM image from address zero.
file2bram $bram_base_address $firmware_text_file $bram_axi

# Print the load sentinel and flush it. The CPU stays in reset until the image
# reset expires after the last BRAM write, so UART output before this line
# belongs to the previous program.
puts "FROST_LOAD_COMPLETE"
flush stdout

# Fetch ILA (see the arm hook above): wait for the trigger and write the
# capture, in the session that armed it. This blocks, so it runs after the
# sentinel to let the host start its UART capture on time.
if {[info exists ::env(FROST_ILA_COLLECT_HOOK)] && $::env(FROST_ILA_COLLECT_HOOK) ne ""} {
    puts "Collecting the fetch ILA capture via $::env(FROST_ILA_COLLECT_HOOK)"
    source $::env(FROST_ILA_COLLECT_HOOK)
    flush stdout
}
}
