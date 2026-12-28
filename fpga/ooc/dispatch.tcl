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

proc oq::dispatch {cpu} {
    set gen $cpu/gen_decoded_queue
    set queue $gen[format {[./]u_queue}]
    set head [bank $queue/head_packet_q]
    set packet [pin $head CE]
    set shadow [pin [bank $queue/out_shadow_q] D]
    set copies {}
    # Match decoded_bundle_queue's per-group occupancy copies, including
    # the short group at the top of the two-packet bus.
    set packetBits 1588
    set groupBits 64
    for {set g 0} {$g * $groupBits < $packetBits} {incr g} {
        set c [reg [format {%s/gen_head_mirror\[%d\][./]nonempty_copy_q} $queue $g]]
        set d [pin $c D]
        any dispatch.mirror.$g $d
        lappend copies {*}$d
        set group {}
        foreach ep $packet {
            if {![regexp {head_packet_q_reg\[([0-9]+)\]} [get_property NAME $ep] -> b] ||
                $b >= $packetBits} {error "packet index $ep"}
            if {$b/$groupBits == $g} {lappend group $ep}
        }
        any dispatch.packet.$g $group
        q dispatch.copyToEnable.$g $c $group
    }
    any dispatch.shadow $shadow
    set select [bits dispatch.select [format {%s[./]gen_slot1_rs_select[./]select_q} $gen] D 4]
    distinct $packet $copies $shadow $select
    set tom $cpu/u_tomasulo
    set rat $tom/u_rat
    set rob $tom/u_rob
    foreach f {checkpoint_valid o_checkpoint_available o_checkpoint_alloc_id} {
        any rat.$f [pin [bank $rat/$f] D]
    }
    foreach f {head_ptr head_next_idx_q tail_ptr dispatch_full_q dispatch_full_for_2_q} {
        any rob.$f [pin [bank $rob/$f] D]
    }
    set legality [reg [format {%s/gen_vector_unit[./]u_dispatch_legality/o_illegal} $cpu]]
    any legality.register [pin $legality D]
    q legality.allocate $legality [M legality.allocation]
    foreach b {0 1} {
        set ram [format {%s/gen_full_flush_ras[./]u_ras_flush_checkpoint/gen_bank\[%d\][./]u_snapshot/.*} $cpu $b]
        foreach f {we wa wd} {
            set ep [M ras.$b.$f]
            foreach p $ep {
                if {![regexp [format {^%s$} $ram] [get_property NAME $p]]} {error "$b $p"}
            }
            set ras($b,$f) $ep
            any ras.$b.$f $ep
        }
        route ras.$b.first ras.$b.second ras.$b.restore
    }
    distinct {*}[dict values [array get ras]]
    set front $cpu/if_stage_inst
    set ctr $front/pc_controller_inst
    set span [reg $front/span_btb_valid_q]
    set fresh [pin [bank $front/u_tage_predictor/lookup_fresh_q] D]
    any fresh.all $fresh
    foreach slot {1 2} {
        route dispatch.slot$slot.accept dispatch.slot$slot.bypass rat.save$slot \
            rat.tag$slot rat.free$slot commit.lane$slot branch.outcome$slot
        foreach rs {int mul mem fp} {route dispatch.slot$slot.$rs}
        trial fresh.slot$slot [M pd.inject_nop.$slot] $fresh
    }
    distinct [M pd.inject_nop.1] [M pd.inject_nop.2]
    foreach bank {pc_q pc_tage_lookup_q} {
        set dst [pin [bank $ctr/$bank] D]
        any recover.$bank $dst
        subset span.$bank $span $dst
    }
    foreach f {call_recovery_q return_recovery_q} {
        any recover.$f [pin [reg $front/$f] D]
    }
    foreach f {pc_page_cross_q o_realign_allowed} {
        any recover.$f [pin [reg $ctr/$f] D]
    }
    route rat.restore rat.reclaim rat.alloc rat.snapshot rat.metadata rat.slot2Overlay \
        rob.capacity rob.alloc1 rob.alloc2 rob.count dispatch.queuePressure \
        dispatch.stationPressure dispatch.checkpointPressure dispatch.robPressure \
        recover.history recover.killPC recover.killSQ recover.killVIQ \
        csr.timerCompare csr.pendingRefresh csr.interrupt csr.trap csr.commit \
        csr.fpFlags csr.vectorFlags csr.vectorCommit csr.vstart csr.vxsat
}
