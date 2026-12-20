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

proc oq::vectorMemory {cpu client cluster} {
    set v [format {%s/gen_vector_unit[./]u_vec_unit} $cpu]
    set vm $v/u_vmu
    set mm $v/u_head_mmu
    set addr [bank $v/fp_read_addr_q]
    set bit1 [reg $v/fp_read_addr_q 1]
    set intData [M int.readData]
    distinct $intData [M fp.readData]
    foreach which {int fp} {
        set scope [format {^%s/ooo_register_files_inst/gen_extra_read[./]extra_%s_regfile_inst/} $cpu $which]
        foreach p [M $which.readData] {
            if {![regexp $scope [get_property NAME $p]] ||
                [get_property DIRECTION $p] ne "OUT"} {error "file data $p"}
        }
    }
    set high {}
    for {set i 48} {$i < 64} {incr i} {
        set d [pin [reg $mm/va_last_end_q $i] D]
        any va.high.$i $d
        q scalarVA.$i $addr $d
        q scalarVA.bit1.int.$i $bit1 $d $intData
        lappend high $d
    }
    distinct {*}$high
    countIs va.high $high 16
    q bit56 $bit1 [lindex $high 8] $intData
    for {set i 0} {$i < 48} {incr i} {
        set re [format {%s/va_last_end_q_reg\[%d\](_rep(__[0-9]+)?)?} $mm $i]
        if {[llength [find C $re]]} {
            any va.low.$i [pin [reg $mm/va_last_end_q $i] D]
        } else {
            absent va.low.$i PRUNED
        }
    }
    set all [pin [bank $mm/va_last_end_q] D]
    any va.all $all
    subset va.address $addr $all
    subset scalarVA.integer $addr $all $intData
    subset scalarVA.fp $addr [pin [bank $v/xres_q] D] [M fp.readData]
    route va.x0 va.assist va.stride va.mask va.first va.run va.sector
    set rob $cpu/u_tomasulo/u_rob
    set ce [pin [bank $v/(FSM_onehot_)?ov_state_q] CE]
    any overlap.all $ce
    subset robOverlap [bank $rob/head_ptr] $ce [M overlap.emptyAdmission]
    foreach role {age kill selection} {
        subset overlap.$role [bank $v/head_tag_q] [M overlap.$role.sinks] [M overlap.$role.choice]
    }
    route overlap.toGrant overlap.toROB overlap.copy vmt.alloc vmt.range vmt.done \
        vmt.cancel vmt.lookup vmt.descriptor vmt.concurrent vmt.backpressure
    bits payReady $vm/buf_ready_q D 6 [reg $vm/pay_rd_q]
    foreach c {0 1} {
        foreach f {live done cancel error store} {route vmu.ctx.$c.$f}
    }
    route vmu.cancel vmu.demux vmu.discard vmu.progress vmu.error vmu.credit
    if {$client eq ""} {route vmu.requestCut vmu.returnCut; return}
    foreach f {valid write address data mask id} {
        subset client.request.$f [M client.$f.source] [M client.$f.capture] [M client.$f.bus]
    }
    subset client.ready [M client.ready.source] [M client.ready.capture] [M client.ready.bus]
    foreach f {valid id data error} {route client.response.$f}
    foreach ch {D C} {
        route client.$ch.valid client.$ch.payload client.$ch.ready client.$ch.credit
    }
    foreach ch {G U} {route client.$ch.valid client.$ch.match client.$ch.owner}
    foreach s {0 1 2 3 4 5 6 7} {route client.slot.$s}
    route client.assist client.vector client.toVMU
    need client [find C $client/.*]
    if {$cluster ne ""} {
        need cluster [find C $cluster/.*]
        route client.toHome client.fromHome
    } else {route client.inboundCut client.outboundCut}
}
