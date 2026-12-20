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

proc oq::memory {cpu coupled} {
    variable cpuClock
    set tom $cpu/u_tomasulo
    set lq $tom/u_lq
    set mask [bank $tom/u_mem_rs/stage2_src1_bypass_mask_l1]
    if {![dict get $::cfg strict]} {
        set decisions {}
        for {set i 0} {$i < 8} {incr i} {
            set d [pin [reg [format {%s/(gen_sq_exclusion[./])?stored_clear_q} $lq] $i] D]
            any cleared.$i $d
            q bypass.$i $mask $d
            lappend decisions $d
            route exclusion.$i.use exclusion.$i.forward exclusion.$i.winner
        }
        distinct {*}$decisions
        set k 0
        foreach src $mask {
            set paths [get_timing_paths -setup -from $src -to [concat {*}$decisions] \
                -nworst 1 -max_paths [expr {1+[llength [concat {*}$decisions]]}] \
                -no_report_unconstrained]
            if {[llength $paths] > [llength [concat {*}$decisions]]} {error "bypass saturation"}
            if {[llength $paths]} {
                subset bypass.replica.$k $src [concat {*}$decisions]
            } else {
                route bypass.replica.$k.otherUse
            }
            incr k
        }
    } else {route exclusion.strictBypass}
    if {[dict get $::cfg has_exclusion] && ![dict get $::cfg strict]} {
        route exclusion.arriving exclusion.stored exclusion.updateClear exclusion.wbufEmpty \
            exclusion.sameBeat exclusion.disjointBytes exclusion.pbmt exclusion.alignment
    }
    foreach field {winner error boxing valid tag grant take noWinner} {route lq.cdb.$field}
    for {set bit 0} {$bit < 64} {incr bit} {route lq.cdb.value.$bit}
    if {$coupled} {
        set via [list [M cutHold.cacheOut] [M cutHold.hart] [M cutHold.cpuIn]]
        foreach point $via {
            set nets [need cutHold [get_nets -segments -of_objects $point]]
            if {[info exists segments]} {same cutHold $segments [names $nets]}
            set segments [names $nets]
        }
    }
    set def [format {%s/u_l0_cache/gen_store_defer[./]} $lq]
    set groups {}
    foreach field {clear update strb} n {1 1 8} {
        for {set i 0} {$i < $n} {incr i} {
            set b [expr {$n == 1 ? "-" : $i}]
            set d [pin [reg [format {%s%s_q} $def $field] $b] D]
            any defer.$field.$i $d
            if {$coupled} {any cutHold.$field.$i $d [M cutHold.live]}
            lappend groups $d
        }
    }
    distinct {*}$groups
    countIs defer.logical $groups 10
    if {$coupled} {
        set actual [llength [names [concat {*}$groups]]]
        if {$actual != 16} {route defer.physicalSuccessors}
        route defer.physicalLoads
    }
    set cand [bank [format {%s/gen_pre_match_candidates[./]gen_coherent_candidate_select[./]candidate_select/candidates_q} $lq]]
    set sets {}
    foreach f {staged_push_match_q coh_hold_valid_q} {
        dict set sets $f [pin [reg $lq/$f] D]
    }
    foreach f {staged_holder_match_q sq_check_pending_copy} n {8 3} {
        for {set j 0} {$j < $n} {incr j} {
            dict set sets $f.$j [pin [reg $lq/$f $j] D]
        }
    }
    for {set k 0} {$k < 8} {incr k} {
        route candidate.$k.tags candidate.$k.select candidate.$k.payload
    }
    foreach f {pending no_older_store phase2} {
        dict set sets $f [P [format {%s/sq_check_%s_ff(_rep(__[0-9]+)?)?(/[^/]+)*/D} $lq $f]]
    }
    for {set i 0} {$i < 8} {incr i} {
        foreach f {holder_match_q push_match_q} {
            set base [format {%s/gen_registered_sector_match[./]gen_entry\[%d\][./]%s} $lq $i $f]
            if {$f eq "holder_match_q"} {
                for {set j 0} {$j < 8} {incr j} {
                    dict set sets $f.$i.$j [pin [reg $base $j] D]
                }
            } else {dict set sets $f.$i [pin [reg $base] D]}
        }
        dict set sets flight.$i [P [format {%s/gen_sq_check_in_flight_mask_ff\[%d\][./]sq_check_in_flight_mask_ff(/[^/]+)*/D} $lq $i]]
    }
    dict for {label dst} $sets {
        any book.$label $dst
        trial candidates.$label $cand $dst
    }
    foreach f {addr addrB addrC addrD low class fault index tag probe} {
        route sq.capture.$f sq.enable.$f
    }
    foreach f {live live_count_lo_q live_count_hi_q committed_empty_q committed_empty_rob_q
               committed_empty_trap_q committed_empty_lq_q sq_sent write_inflight_cnt
               write_inflight_special write_inflight_cached drain_idx_q} {
        route sq.$f
    }
    foreach f {mmio pbmt fault walkerSelect l2tlb ptwReturn replay} {route translation.$f}
    foreach f {valid data fill store invalidate scInvalidate} {route l0.$f}
    route sq.toLq lq.toSq sq.bufferRequest sq.bufferReturn sq.flush sq.reallocate \
        sq.drain lq.hold lq.replay guard.veto
    if {$coupled} {route guard.toL1D guard.fromL1D} else {route guard.cut}
    for {set i 0} {$i < 7} {incr i} {route guard.source.$i}
}
