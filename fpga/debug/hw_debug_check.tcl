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

# Debug transport check for fpga/hw_regression.py's debug_port stage. Source
# this after a board configuration and before init:
#
#   openocd -f fpga/debug/openocd_x3.cfg -f fpga/debug/hw_debug_check.tcl \
#       -c init -c frost_debug_check -c shutdown
#
# frost_debug_check reads dtmcs over JTAG and dmstatus over DMI. It issues a
# raw read and hard-resets the DTM before collecting the response, then checks
# the reset capture and reads hartinfo. It halts the hart if it is running,
# reads dpc, resumes it, and repeats the reset and checks with DMI idle.
# Earlier designs that retain DMI address or data across dmihardreset fail
# this check while leaving the hart running.
# It prints raw values as "FROST_DEBUG <key>=<value>" lines in
# a fixed order, then FROST_DEBUG_DONE, and leaves the verdict to the caller
# (judge_debug_output in hw_regression.py), which accepts exactly that
# sequence. A failure prints "FROST_DEBUG_ERR: <reason>" and ends the
# sequence early; a hart this procedure halted is resumed even then, and its
# last state is printed as state_left. frost_debug_recover runs in a separate
# OpenOCD process to resume a halted hart if needed and report state_left so
# the caller confirms the hart's state independently of the first transcript.
#
# OpenOCD's background polling scans the TAP on a timer. It is switched off
# for the whole check: a poll between a raw irscan and its drscan would change
# the instruction and the scan would read another register. It is switched on
# again on every path.

if {[catch {
    riscv set_ebreakm off
    riscv set_ebreaks off
    riscv set_ebreaku off
}]} {
    catch {[target current] configure -ebreak exception}
}
catch {riscv autofence off}

# Every line is flushed at once so that a killed OpenOCD still leaves what it
# had printed.
proc frost_debug_print {key value} {
    puts "FROST_DEBUG $key=$value"
    flush stdout
}

# Scan DTMCS through the TAP's DTMCS instruction (USER3 on the FPGA's own TAP).
proc frost_debug_scan_dtmcs {tap value} {
    set dtmcs_ir [expr {$tap eq "frost.fpga" ? 0x22 : 0x10}]
    irscan $tap $dtmcs_ir
    return [expr {"0x[drscan $tap 32 $value]"}]
}

# dtmcs, after clearing a sticky busy status left by batched DMI scans in an
# earlier session; dmireset (dtmcs bit 16) clears it.
proc frost_debug_clean_dtmcs {tap} {
    set dtmcs [frost_debug_scan_dtmcs $tap 0]
    if {($dtmcs & 0xf) == 1 && (($dtmcs >> 4) & 0x3f) == 7 && (($dtmcs >> 10) & 0x3) == 3} {
        frost_debug_scan_dtmcs $tap 0x10000
        set dtmcs [frost_debug_scan_dtmcs $tap 0]
    }
    return $dtmcs
}

# Seven address bits, 32 data bits and two op/status bits on the DMI chain.
proc frost_debug_scan_dmi {tap value} {
    irscan $tap [expr {$tap eq "frost.fpga" ? 0x23 : 0x11}]
    return [expr {"0x[drscan $tap 41 [format 0x%011x $value]]"}]
}

proc frost_debug_hardreset_hartinfo {tap state idle} {
    frost_debug_scan_dtmcs $tap 0x20000
    set request [expr {(0x12 << 34) | 1}]
    set capture [frost_debug_scan_dmi $tap $request]
    if {$capture != 0} {
        error "$state dmihardreset left DMI capture $capture"
    }
    runtest $idle
    set reply [frost_debug_scan_dmi $tap 0]
    if {($reply & 3) != 0 || ($reply >> 34) != 0x12} {
        error "$state dmihardreset hartinfo read returned $reply"
    }
    return [expr {($reply >> 2) & 0xffffffff}]
}

proc frost_debug_state {tgt} {
    poll
    return [$tgt curstate]
}

proc frost_debug_check_steps {tgt} {
    upvar 1 resume_needed resume_needed
    set tap [$tgt cget -chain-position]

    set dtmcs [frost_debug_clean_dtmcs $tap]
    frost_debug_print dtmcs [format 0x%08x $dtmcs]
    if {($dtmcs & 0xfff) != 0x071} {
        error "unexpected DTMCS version, address width, or status"
    }
    set idle [expr {($dtmcs >> 12) & 7}]

    frost_debug_print dmstatus [format 0x%08x [riscv dmi_read 0x11]]
    # The read ignores its data field. A nonzero value identifies this probe
    # for the bench that suppresses its response pulse.
    set request [expr {(0x11 << 34) | (1 << 2) | 1}]
    set capture [frost_debug_scan_dmi $tap $request]
    if {($capture & 3) != 0} {
        error "DMI capture before pending dmihardreset returned $capture"
    }
    frost_debug_print hartinfo [format 0x%08x [frost_debug_hardreset_hartinfo $tap pending $idle]]

    set before [frost_debug_state $tgt]
    frost_debug_print state_before $before
    if {$before ne "running" && $before ne "halted"} {
        error "the hart is $before before the check"
    }

    if {$before eq "running"} {
        set resume_needed 1
        halt
        wait_halt 2000
    }
    set halted [frost_debug_state $tgt]
    frost_debug_print state_halted $halted
    frost_debug_print dmstatus_halted [format 0x%08x [riscv dmi_read 0x11]]
    if {$halted ne "halted"} {
        error "the hart did not halt (state $halted)"
    }

    set resume_needed 1
    frost_debug_print dpc [format 0x%x [dict get [get_reg -force dpc] dpc]]

    resume
    set resume_needed 0
    frost_debug_print state_after_resume [frost_debug_state $tgt]
    frost_debug_print dmstatus_running [format 0x%08x [riscv dmi_read 0x11]]
    # The transport and the debug module must read the same after the run.
    # Read dtmcs without clearing sticky status so any error left by the check
    # itself is reported.
    frost_debug_print dtmcs_after [format 0x%08x [frost_debug_scan_dtmcs $tap 0]]
    frost_debug_print hartinfo_after [format 0x%08x [frost_debug_hardreset_hartinfo $tap idle $idle]]
}

proc frost_debug_check {} {
    set tgt [target current]
    set resume_needed 0
    catch {poll off}
    if {[catch {frost_debug_check_steps $tgt} message]} {
        puts "FROST_DEBUG_ERR: $message"
        flush stdout
    }
    # Leave the hart running whatever happened above.
    if {$resume_needed} {
        catch {
            poll
            if {[$tgt curstate] eq "halted"} {
                resume
            }
        }
    }
    catch {poll on}
    catch {frost_debug_print state_left [frost_debug_state $tgt]}
    puts "FROST_DEBUG_DONE"
    flush stdout
}

proc frost_debug_recover {} {
    set tgt [target current]
    if {[catch {
        poll
        if {[$tgt curstate] eq "halted"} {
            resume
        }
    } message]} {
        puts "FROST_DEBUG_ERR: $message"
        flush stdout
    }
    catch {frost_debug_print state_left [frost_debug_state $tgt]}
    puts "FROST_DEBUG_DONE"
    flush stdout
}
