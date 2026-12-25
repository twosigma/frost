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

proc oq::issue {e r1 width} {
    set ledger {}
    foreach row [::rows issue.tsv] {
        lassign $row field i term disposition
        set id $field.$i.$term
        if {[llength $row] != 4 || $disposition ni {live constant} ||
            [dict exists $ledger $id]} {error $row}
        dict set ledger $id $disposition
    }
    set n 0
    set all {}
    foreach {field bits} {
        r1_mask_dest 1 r1_masked 1 r1_use_scalar 1 r1_first 1 r1_last 1
        r1_op 5 r1_sew 2 r1_width 4 r1_high 1 r1_vd_reg 5 r1_gbase 16
        r1_vl 16 r1_vstart 16 r1_scalar 64 r1_valid 1 seq_g 4
    } {
        set term [expr {$field in {r1_valid seq_g} ? "D" : "CE"}]
        for {set j 0} {$j < $bits} {incr j} {
            set i [expr {$bits == 1 ? "-" : $j}]
            set id $field.$i.$term
            set decision [dict get $ledger $id]
            dict unset ledger $id
            if {$decision eq "constant"} {
                if {$term eq "D"} {error "missing issue D $id"}
                set idx ""
                if {$i ne "-"} {set idx [format {\[%d\]} $i]}
                if {[llength [find C [format {%s/%s_q_reg%s(_rep(__[0-9]+)?)?} $e $field $idx]]]} {
                    error "live register listed constant $id"
                }
                continue
            }
            set d [pin [reg $e/${field}_q $i] $term]
            any issue.$id $d
            q r1Issue.$id $r1 $d
            lappend all $d
            incr n
        }
    }
    if {[dict size $ledger]} {error "unknown issue rows"}
    distinct {*}$all
    if {$width == 256 && $n != 134} {route issue.changedPopulation}
    if {$n == 0} {error "empty issue inventory"}
}
# Report whether an option's registers are in the netlist. They must be there
# when the case turns the option on, and absent when it turns the option off.
# Without a request, the source default decides.
proc oq::built {option base} {
    variable copies
    set found [expr {[llength [find C [format {%s_reg%s} $base $copies]]] > 0}]
    if {[dict exists $::cfg $option] && [dict get $::cfg $option] != $found} {
        error "$option is [dict get $::cfg $option] but registers found is $found"
    }
    return $found
}
# Time the executor's event registers and the registers that the options add.
proc oq::fpOptions {e width} {
    set f $e/u_fp_exec
    if {[dict exists $::cfg has_vector_events]} {
        foreach event {launch refill} {any fp.pmu.$event [pin [reg $f/pmu_${event}_q] D]}
    }
    # One copy enables each 32-bit slice of the three source snapshots.
    set due [format {%s/g_snapshot[./]g_bank\[%%s\][./]g_slice\[%%s\][./]due_local_q} $f]
    set every [format $due {[0-9]+} {[0-9]+}]
    if {[built rolling $every]} {
        for {set r 0} {$r < 3} {incr r} {
            for {set b 0} {$b < $width / 32} {incr b} {
                any rolling.due.$r.$b [pin [reg [format $due $r $b]] D]
            }
        }
        countIs rolling.due [reg $every] [expr {3 * $width / 32}]
    }
    set grant [format {%s/gen_pair_ports[./]fp_rd_grant_q} $e]
    if {[built dot_pair $grant]} {any vector.pair.grant [pin [reg $grant] D]}
}
proc oq::execute {v width} {
    set e $v/u_engine
    set f $e/u_fp_exec
    set fp [bank $f/(FSM_onehot_)?state]
    set r1 [bank $e/r1_vd_reg_q]
    set head [bank $v/head_q]
    set all {}
    set n 0
    foreach {field size term} {
        head_rw_mask 32 CE head_wr_mask 32 CE hz_load 2 D hz_store 2 D
        hz_cmd 1 D crypto_clear 1 D stream_clear 1 D waiting_group_clear 1 D
        count 4 D viq_valid 8 D span_admit 1 D
    } {
        for {set j 0} {$j < $size} {incr j} {
            set i [expr {$size == 1 ? "-" : $j}]
            set base $v/${field}_q
            if {$field in {hz_load hz_store}} {
                set base [format {%s/(gen_ctx_hazard\[%d\][./])?%s_q} $v $j $field]
            }
            set d [pin [reg $base $i] $term]
            any pop.$field.$j $d
            q fp85.$field.$j $fp $d
            if {$n < 72} {q r172.$field.$j $r1 $d}
            lappend all $d
            incr n
        }
    }
    distinct {*}$all
    countIs fp85 $all 85
    issue $e $r1 $width
    fpOptions $e $width
    bits head.seq_wr_mask $e/seq_wr_mask_q D 8 $head
    set last [pin [reg $e/seq_on_last_q] D]
    any seq_on_last.all $last
    q head.seq_on_last $head $last
    set stateD [pin $fp D]
    any reverse.all $stateD
    set pop [M fp.pop_fp_exec]
    set ready [M fp.eng_fp_ready]
    set ctx $f/u_contexts
    foreach k {0 1} {
        set finish [reg $ctx/finished_q $k]
        subset reverse.retire.$k $finish $stateD [M fp.owner_retiring.$k] $ready $pop
        subset reverse.admit.$k $finish [pin [bank $v/count_q] D] \
            [M fp.owner_retiring.$k] $ready $pop
    }
    subset queueToFP [bank $v/count_q] $stateD $pop
    subset reverse.ready $fp [pin [bank $v/viq_valid_q] D] $ready $pop
    subset reverse.allocate [bank $v/count_q] [pin [bank $ctx/valid_q] D] $pop
    foreach f {tag context snapshot group offset laneStall orderedSum flags \
               overlap cancel lastWrite zeroWrite wrap finalWrite registeredHazard \
               phaseToWrite phaseToRetire activeCSR} {route fp.$f}
    foreach lane {0 1} {route fp.lane.$lane.input fp.lane.$lane.return}
}
