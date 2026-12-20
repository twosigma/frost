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

proc oq::fetch {root keys trap} {
    variable cpuClock
    set wide [expr {$root ne ""}]
    set pcbase pc_q
    set im u_immu
    if {$wide} {
        set front ${root}cpu_inst/if_stage_inst
        set pcbase $front/pc_controller_inst/pc_q
        set im $front/u_immu
    }
    set pc [bank $pcbase]
    set split [pin [reg $im/split_tier_q] D]
    any fetch.split.all $split
    q fetch.split.pc $pc $split
    foreach r {provider_q provider_ctl_q provider_btb_q split_retarget_q} {
        any fetch.$r [pin [bank $root$r] D]
    }
    if {!$wide} {
        foreach n {i_stall_q i_pc_en_q} {
            set d [pin [reg $n] D]
            set inputs [names [all_fanin -flat -startpoints_only -to $d]]
            same $n $inputs [list [string range $n 0 end-2]]
        }
        route fetch.pcData fetch.pcEnable fetch.pageCross fetch.pcReset
        foreach which {u c} {
            set d [pin [reg o_${which}_instr_valid_next_q] D]
            any fetch.$which.next $d
            q fetch.$which.stalled [reg i_stall_q] $d
            route fetch.$which.publishable fetch.$which.fatal fetch.$which.nextUse
        }
        if {$trap} {route fetch.trap.normal fetch.trap.cached}
        if {!$trap} {bits fetch.copy o_pa_valid_copy_q D 4}
        foreach x {instruction_valid fault0_early split_tier_early split_tier} {
            any fetch.early.$x [pin [reg o_${x}_q] D]
        }
    } else {
        route fetch.responseReady fetch.owner0 fetch.owner1 fetch.splitParity fetch.fatalPresent \
            fetch.word1Owner fetch.tagMatch fetch.responseMatch fetch.normalAccept \
            fetch.collapsedAccept fetch.wrongTag fetch.falseBTB fetch.returnPC
        route fetch.parity fetch.highWord fetch.bankSelect fetch.metadata \
            fetch.deliveredValid fetch.deliveredFault fetch.deliveredPayload \
            fetch.IFtoPD fetch.PDtoIF fetch.stall fetch.trapHold
    }
    route fetch.itlb.capture fetch.activeKey.capture fetch.fault0 fetch.fault1 \
        fetch.splitEarly fetch.lineAfter fetch.width fetch.reload
    if {$keys == 2} {
        foreach field {vpn ppn0 ppn1 fault cross valid mru} {
            route fetch.saved.$field.capture fetch.saved.$field.use
        }
        route fetch.bankMatch fetch.liveSavedSelect fetch.primaryWord1 fetch.savedWord1 \
            fetch.bareWord1 fetch.fullContext fetch.permission fetch.savedFault
        distinct [M saved.data] [M saved.vpn] [M saved.valid] [M saved.mru]
    } elseif {[llength [find C [format {%s/saved(_valid|_mru)?_q_reg.*} $im]]]} {
        error "unexpected saved storage"
    }
    foreach prov {cached_fetch uncached_fetch} {
        set stem $root$prov
        set key fetch.$prov
        set win [pin [reg $stem/window_ready_q] D]
        set ce {}
        set tagBits [expr {$prov eq "uncached_fetch" && [dict get $::cfg strict] ? 29 : 27}]
        foreach f {stallState publication clear invalidation currentValid owner requestPressure
                   responseId responseData responseError servedPrevious servedLast servedCurrent
                   payload identity parity sideband miss release} {route $key.$f}
        foreach row {0 1} {
            foreach f {tagData errorPresence cleanPresence writeControl} {route $key.slot.$row.$f}
            if {$tagBits == 27} {
                foreach f {errorCE discard liveAddress heldAddress fillParity} {route $key.slot.$row.$f}
            } else {route $key.strict.$row}
            for {set i 0} {$i < $tagBits} {incr i} {
                set d [pin [ff [format {%s/slot_line_q_reg\[%d\]\[%d\](_rep(__[0-9]+)?)?} \
                    $stem $row $i]] CE]
                any $key.line.$row.$i $d
                lappend ce {*}$d
            }
        }
        any $key.window $win
        set sinks [concat $ce $win]
        foreach part {line window} dest [list $ce $win] {
            subset $key.$part.pc $pc $dest
            foreach bit {5 13 50} {
                set src [reg $pcbase $bit]
                trial $key.$part.pc$bit $src $dest
            }
        }
        foreach bit {5 13 50} {
            trial $key.pc$bit.tier [reg $pcbase $bit] $sinks [M $key.tier]
        }
        foreach bus {pa0 pa1 pa_valid line_resp_error} {
            subset $key.$bus [K $cpuClock] $sinks [M $key.$bus.live]
        }
        foreach x {fault0 fault1 page0 page1 needWord1 retarget split slotData slotError
                   slotValid requestReady responseValid activeKey itlb} {
            route $key.$x
        }
        if {$wide} {
            route $key.span $key.btb $key.continuing
        }
        if {[dict get $::cfg has_pairing]} {
            foreach word {0 1} {
                foreach bit {8 9 10 11 80 81 82 83 84 85} {route $key.ctl.$word.$bit}
                foreach bit {0 1 78 79} {route $key.btb.$word.$bit}
                route $key.payload.$word
            }
        }
        if {$keys == 2} {
            # Corrected hardware uses the low-page bank select. The archived
            # high-PC select is checked exclusively in the calibration driver.
            route $key.livePA1 $key.liveBank
            subset $key.saved [M saved.data] $sinks [M $key.pa1.live]
        }
    }
}

# All five CPU views include these paths, even with external provider peers.
proc oq::frontEnd {cpu} {
    set front $cpu/if_stage_inst
    set span [reg $front/span_btb_valid_q]
    foreach recovery {call return} {
        q span.$recovery $span [pin [reg $front/[set recovery]_recovery_q] D]
    }
    # Stall feeds these captures in parallel. PD enable never drives queue drain.
    route parcel.stallDrain parcel.trapDrain parcel.drainOccupancy parcel.pushValid \
        parcel.pushOccupancy parcel.stopFetch parcel.stopLaunch parcel.stopCollapse \
        parcel.stopPC parcel.accept parcel.drainRelease parcel.flush \
        dispatch.stallPacket dispatch.redirectPC ras.stallCheckpoint
    foreach arm {predict accept cancel rawFaultVeto restore redirect} {route span.$arm}
    foreach arm {pdLive accepted selected speculative retired earlyRestore foldZero
                 foldIndex lookupRead tagHit chosen alternate f1Hold downstream} {
        route fresh.$arm
    }
    foreach bank {0 1} {
        foreach table {0 1 2 3} {route fresh.lookup.$bank.$table}
    }
    if {[dict get $::cfg has_pairing]} {
        foreach role {storedControl widthGuard faultGuard conditional takenVeto drainLengths
                      correction kill checkpoint rat rob link} {route branch.$role}
    }
}
