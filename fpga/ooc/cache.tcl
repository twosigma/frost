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

proc oq::home {cluster} {
    variable cpuClock
    set tier [format {%s/gen_coherent_tier[./]} $cluster]
    set home ${tier}home
    set arb $home/read_arbiter
    set sel [pin [bank $arb/selected_ports_q] D]
    set later [pin [bank $arb/later_q] D]
    any selected.all $sel
    any later.all $later
    subset later.held [bank $arb/selected_port_q] $later
    for {set e 0} {$e < 8} {incr e} {
        set base [format {%s/gen_engine\[%d\][./]service/(FSM_onehot_)?phase_q} $home $e]
        set src [bank $base]
        set target [pin [reg $arb/selected_ports_q $e] D]
        q service.$e.selected $src $target
        trial service.$e.directLater $src $later
        trial service.$e.held $src [pin [bank $arb/selected_port_q] D]
        set via [M service.$e.offer]
        subset service.$e.offerPath $src $sel $via
        route service.$e.later
    }
    foreach group {selected_ports_q later_q} {
        foreach term {CE R S} {
            set live [get_pins -quiet -of_objects [bank $arb/$group] -filter "REF_PIN_NAME == $term"]
            set active {}
            foreach pin $live {
                set cell [single $pin [get_cells -of_objects [driver $pin]]]
                if {[get_property REF_NAME $cell] in {GND VCC}} {
                    puts "CONSTANT $group $pin $cell"
                } else {lappend active $pin}
            }
            if {[llength $active]} {
                any home.$group.$term.all $active
                route home.$group.$term
            }
        }
    }
    any open.all [pin [bank [format {%sdemands/gen_reserve[./]open_q} $tier]] D]
    foreach block [list $home/completions/release_arbiter $home/tag_arbiter \
                       [format {%sgen_prefetch[./]agent} $tier]] {
        need $block [find C $block/.*]
    }
    if {[dict get $::cfg has_vector]} {
        route home.agentIDs home.chargedFills home.reserveTwo home.returnWindow \
            home.interval home.pageGuard home.returnPointer
    }
    route home.demand home.claim home.reserve home.fastTag home.tagArbiter \
        home.release home.prefetch home.training home.victim home.writePressure \
        home.credit home.return home.fill home.completions
}
proc oq::history {misses beat} {
    set expected {}
    foreach {setname spec} {
        H137 {look 27 phase 17 ready 8 valid 8 kind 16 arrayPhase 6 count 3
              nruWE 8 nruWA 40 nruWD 4}
        H75 {ready 8 arrayPhase 6 count 3 controller 3 grant 11 free 1
             look 27 wait 8 seen 8}
    } {
        set total 0
        foreach {name n} $spec {
            for {set i 0} {$i < $n} {incr i} {
                dict set expected $setname.$name.$i $setname
                incr total
            }
        }
        if {$total != [string range $setname 1 end]} {error $setname}
    }
    set f [open history_checked.tsv w]
    foreach row [::rows cache_history.tsv] {
        lassign [split $row "\t"] id m b state evidence
        if {[llength [split $row "\t"]] != 5 || $m != $misses || $b != $beat ||
            $evidence eq "" || ![dict exists $expected $id]} {error $row}
        set setname [dict get $expected $id]
        dict unset expected $id
        switch -- $state {
            original - successor {
                set dst [M $id]
                if {$state eq "original"} {single $id $dst}
                any $id.all $dst
                q $id.from [M $id.launch] $dst
                lappend groups($setname) $dst
                if {$state eq "successor"} {route $id.equivalent}
                puts $f "$row\t[names $dst]"
            }
            constant - eliminated {
                if {[dict exists $::oq::bindings $id]} {error "live $id"}
                puts $f "$row\t-"
            }
            default {error $row}
        }
    }
    close $f
    if {[dict size $expected]} {error "missing historical identities $expected"}
    foreach n {H137 H75} {distinct {*}$groups($n)}
    foreach field {ready arrayPhase count look} size {8 6 3 27} {
        for {set i 0} {$i < $size} {incr i} {
            set a H137.$field.$i
            set b H75.$field.$i
            set exists [dict exists $::oq::bindings $a]
            if {$exists != [dict exists $::oq::bindings $b]} {error "$a $b"}
            if {$exists} {same $a [names [M $a]] [names [M $b]]}
        }
    }
}
proc oq::cache {hart misses beat} {
    set l1 [format {%s/gen_coherent_tier[./]hart_cache/l1d} $hart]
    if {$beat ni {32 64}} {error "line size"}
    lassign [dict get {1 {0 0} 2 {0 0} 3 {1 1} 4 {2 2} 8 {4 3}} $misses] eligible borrow
    set ready [bits ready $l1/rd_ready_q D 8]
    bits flags.valid $l1/rd_valid_q D 8
    set phase [bank $l1/(FSM_onehot_)?phase_q]
    subset phaseReady $phase $ready
    any control.phase [pin $phase D]
    any look.all [pin [bank $l1/look_addr_q] D]
    any lookup.all [pin [bank $l1/lookup_addr_q] D]
    set array $l1/array
    foreach w {0 1 2 3} {
        set ram [format {%s/gen_nru_replacement[./]gen_nru\[%d\][./]replacement/.*} $array $w]
        foreach f {we wa wd} n {2 10 1} {
            set dest [M nru.$w.$f]
            if {$misses == 8 && $beat == 64} {countIs nru.$w.$f $dest $n}
            foreach p $dest {
                if {![regexp [format {^%s$} $ram] [get_property NAME $p]]} {error $p}
            }
            any nru.$w.$f $dest
        }
        route array.$w.tag array.$w.data array.$w.replacementRead
    }
    foreach b {0 1} {
        set src [bank [format {%s/gen_put\[%d\][./]put/(FSM_onehot_)?phase_q} $l1 $b]]
        trial put.$b.ready $src $ready
        foreach role {phase array replacement} {
            trial put.$b.$role $src [M put.$b.$role.dest]
        }
    }
    for {set ep 0} {$ep < $misses} {incr ep} {
        set src [bank [format {%s/gen_request\[%d\][./]request/(FSM_onehot_)?phase_q} $l1 $ep]]
        if {$misses == 1} {
            subset grant.0.sole $src [M grant.0.targets]
            route cache.soleGrant
        } else {
            subset grant.$ep.pick $src [M grant.$ep.targets] [M grant.$ep.select]
        }
        if {$ep == 0} {route cache.atomicZero} else {route cache.load.$ep}
        if {$ep >= $misses-$eligible} {route cache.stream.$ep}
    }
    if {$misses > 1} {route cache.multi cache.nonzeroFirst cache.free cache.attach}
    if {$borrow} {route cache.borrow cache.borrowRelease}
    if {$borrow >= 2} {route cache.headBorrow}
    history $misses $beat
    if {[dict get $::cfg has_overlap] && [dict get $::cfg effective_overlap] && $misses > 1} {
        route cache.updateFire cache.updateDone cache.firstOffer cache.acceptBypass \
            cache.retirement cache.arrayReady cache.lookupReady cache.onceOnly
    }
    if {[dict get $::cfg has_filter] && [dict get $::cfg effective_probe] != 0} {
        if {[dict get $::cfg effective_probe] == 2} {
            route filter.shadow filter.qualifiedClear filter.resident filter.pending \
                filter.saturation filter.earlyReply filter.turn filter.successor
            for {set owner 0} {$owner < 18} {incr owner} {route filter.owner.$owner}
        } else {route filter.observation}
    }
    if {$misses != 8 || $beat != 64} {
        route geometry.$misses.$beat.first geometry.$misses.$beat.second
    }
    route cache.waiting cache.waitRelease cache.grantOnly cache.addressOnly \
        cache.sq cache.guard cache.conflict cache.index cache.seal cache.payload \
        cache.invalidation cache.response cache.release cache.lookahead cache.allocation
}
