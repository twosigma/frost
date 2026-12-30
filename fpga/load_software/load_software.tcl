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

if {$argc < 3 || $argc > 8} {
    puts "Usage: vivado -source load_software.tcl -tclargs <project_root> <app_name> <hw_target> \[remote_host\] \[has_ddr\] \[hw_server_url\] \[board_name\] \[tag_table\]"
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
if {$argc >= 7 && $board_name ni {x3 vcu118}} {
    puts stderr "Error: Invalid board '$board_name'. Expected x3 or vcu118"
    exit 1
}
# tag_table: 1 when the image is for a design with the capability tag table,
# 0 when it is not; direct callers can omit it.
set tag_table [lindex $argv 7]
if {$tag_table ni {"" 0 1}} {
    puts stderr "Error: tag_table must be 0 or 1"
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
                     tomasulo_test uart_echo umode_test vec_arith_test vec_bf16_test vec_crypto_exec_test vec_dot4_q4_bench vec_ff_test vec_fp_test \
                     vec_index_test vec_integer_test vec_matrix_test vec_mem_reserved_forms_test vec_mem_source_eew_test vec_mem_test vec_order_test vec_segment_test \
                     vec_source_eew_test vec_state_test vec_stride_test vec_tile_lsu_test vec_vsetvl_test vec_vstart_reload_test \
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

# Reject an unusable image before opening the hardware target. A word past the
# BRAM would be dropped or taken as a command.
set bram_image_words [count_bram_words $firmware_text_file]
if {$bram_image_words == 0} {
    error "BRAM image contains no data words: $firmware_text_file"
}
if {$bram_image_words > $bram_words} {
    error "BRAM image has $bram_image_words words, but the low BRAM holds $bram_words: $firmware_text_file"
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
# the AXI4-Lite BRAM loader and the full-AXI4 DDR loader, and enumeration order
# is unstable. Match on the debug-core cell name, or else on the protocol the
# core reports (AXI4_Lite or AXI4_Full). Never write to find out which is which:
# until the hold, the running program owns the memory behind a master. Stop
# instead when neither settles it.
proc hw_axi_property {axi property} {
    set value ""
    catch {set value [get_property $property $axi]}
    return $value
}

# Return bram, ddr or an empty string. The protocol test for the DDR master is
# the one find_ddr_hw_axi (../common/ddr_axi.tcl) applies.
proc hw_axi_role {cell protocol} {
    if {[string match "*jtag_to_axi_bridge*" $cell]} {return bram}
    if {[string match "*jtag_axi_ddr*" $cell]} {return ddr}
    if {[string match -nocase "*lite*" $protocol]} {return bram}
    if {[string match -nocase "*full*" $protocol] || [string equal -nocase $protocol AXI4]} {
        return ddr
    }
    return ""
}

set bram_masters {}
set ddr_masters {}
set master_list {}
foreach axi [get_hw_axis] {
    set name [get_property NAME $axi]
    set cell [hw_axi_property $axi CELL_NAME]
    set protocol [hw_axi_property $axi PROTOCOL]
    lappend master_list "$name (CELL_NAME '$cell', PROTOCOL '$protocol')"
    switch [hw_axi_role $cell $protocol] {
        bram {lappend bram_masters $name}
        ddr {lappend ddr_masters $name}
    }
}
set master_list [expr {[llength $master_list] ? [join $master_list ", "] : "none"}]
if {[llength $bram_masters] == 0} {
    error "BRAM-loader JTAG-AXI master is missing or unidentified. Found: $master_list"
}
if {[llength $bram_masters] > 1 || [llength $ddr_masters] > 1} {
    error "Ambiguous JTAG-AXI masters. Found: $master_list"
}
set bram_axi [lindex $bram_masters 0]
set ddr_axi [lindex $ddr_masters 0]
if {$preserve_ddr && $ddr_axi eq ""} {
    error "Cannot identify both masters without writing DDR. Found: $master_list"
}
if {$tag_table eq "1" && $ddr_axi eq ""} {
    error "DDR master missing for capability image. Found: $master_list"
}
set axi_report "JTAG-AXI masters: BRAM loader = ${bram_axi}"
if {$ddr_axi ne ""} {
    append axi_report ", DDR loader = ${ddr_axi}"
}
puts $axi_report

set bram_base_address 0x00000000
if {$load_ddr && $ddr_axi eq ""} {
    error "The software has a DDR image but the DDR-loader JTAG-AXI master is missing. Found: $master_list"
}

# A capability design keeps its tag table at the top of DDR and refuses every
# JTAG access there, while a design without one answers OKAY, so a read there
# tells whether the programmed design has a table. An image built for the other
# kind is refused before anything is written. For an image without a table,
# another failure of the read is only reported, and load_software.py asks for no
# probe when the programmed design is recorded as one without capabilities.
set ddr_limit ""
if {$tag_table ne "" && $board_name ne ""} {
    set tag_offset [frost_ddr_data_bytes [dict get $::frost_board_ddr_bytes $board_name]]
    if {$tag_table} {
        set ddr_limit $tag_offset
    }
    if {$ddr_axi ne ""} {
        create_hw_axi_txn tagprobe [get_hw_axis $ddr_axi] \
            -type read -address [format 0x%08x $tag_offset] -len 1
        set probe [frost_run_ddr_txn_status $ddr_axi tagprobe STATUS.RRESP]
        delete_hw_axi_txn [get_hw_axi_txns tagprobe]
        set probe_before_refreshed [dict get $probe before_refreshed]
        set probe_before [string trim [dict get $probe before_response]]
        set probe_failed [dict get $probe failed]
        set probe_refreshed [dict get $probe refreshed]
        set probe_response [string trim [dict get $probe response]]
        set probe_before_okay [expr {
            $probe_before_refreshed
            && [regexp -nocase {^(okay|(0b)?0+)$} $probe_before]
        }]
        set probe_decerr [expr {
            $probe_refreshed
            && [regexp -nocase {^decerr$} $probe_response]
            && (!$probe_failed || $probe_before_okay)
        }]
        set probe_okay [expr {
            !$probe_failed && $probe_refreshed
            && [regexp -nocase {^(okay|(0b)?0+)$} $probe_response]
        }]
        if {$probe_decerr} {
            if {!$tag_table} {
                error "The programmed design has a capability tag table, and this image was not built for it: load with --rvy-hybrid, or a purecap build on a purecap-only design"
            }
        } elseif {$probe_okay} {
            if {$tag_table} {
                error "The programmed design has no capability tag table, and this image was built for one: load with --no-rvy-hybrid and without FROST_PURECAP=1"
            }
        } else {
            if {$probe_failed && $probe_refreshed && [regexp -nocase {^decerr$} $probe_response] && !$probe_before_okay} {
                set failure "response '$probe_response' from $ddr_axi was not preceded by OKAY (before: '$probe_before'): [dict get $probe message]"
            } else {
                set failure [frost_format_ddr_txn_failure $ddr_axi STATUS.RRESP $probe]
            }
            if {$tag_table} {
                error "Cannot check the programmed design: $failure. STATUS: [frost_axi_status $ddr_axi]"
            } else {
                puts "WARNING: could not read DDR offset [format 0x%08x $tag_offset]: $failure"
            }
        }
    }
}

# Put the CPU in reset before changing memory that the running program uses. An
# FPGA image with the command word keeps it there until release_image_load
# below, however long the load takes. An error in between leaves it there until
# a later load completes or the FPGA is configured again. An older image with
# only a release timer does not: while address zero is parked, it can time out
# onto that jump during a pause or a long DDR transfer, or after an error.
# Reset invalidates the caches, so the new program cannot hit stale lines from
# an earlier DDR image.
hold_image_load $bram_axi
puts "Hold command sent and reset entry parked"

if {$load_ddr} {
    set ddr_word_count [expr {[file size $ddr_text_file] / 9}]
    puts "Loading ~${ddr_word_count} words into DDR via ${ddr_axi} (bursts)..."
    if {$ddr_limit eq ""} {
        file2ddr $ddr_text_file $ddr_axi
    } else {
        file2ddr $ddr_text_file $ddr_axi 256 $ddr_limit
    }
}

# Write the low-BRAM image from address zero, all but its first word.
set first_word [file2bram $bram_base_address $firmware_text_file $bram_axi]

# Print the load sentinel and flush it before the new program can run, so UART
# output before this line belongs to the previous program. The pause lets the
# host start its UART capture. It comes before the first word because an FPGA
# image with a release timer can start the CPU during the pause, and the CPU
# then only loops on the parked word.
puts "FROST_LOAD_COMPLETE"
flush stdout
after 2000
release_image_load $bram_axi $first_word

# Fetch ILA (see the arm hook above): wait for the trigger and write the
# capture, in the session that armed it. The program causes the trigger, so this
# blocks and must follow the release.
if {[info exists ::env(FROST_ILA_COLLECT_HOOK)] && $::env(FROST_ILA_COLLECT_HOOK) ne ""} {
    puts "Collecting the fetch ILA capture via $::env(FROST_ILA_COLLECT_HOOK)"
    source $::env(FROST_ILA_COLLECT_HOOK)
    flush stdout
}
}
