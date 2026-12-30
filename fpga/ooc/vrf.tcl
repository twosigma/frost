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

proc oq::ramPins {key scope role} {
    set pins [M $key]
    set rx [dict get {
        we {^(ENBWREN|(WEA|WEBWE|WE|WREN)(\[[0-9]+\])?)$}
        be {^(WEA|WEBWE|WE|WREN)(\[[0-9]+\])?$}
        wa {^(ADDRARDADDR|ADDRBWRADDR|WADR|WADDR|ADDR[A-D]|A)(\[[0-9]+\]|[0-9]+)?$}
        wd {^(DINADIN|DINBDIN|DINPADINP|DINPBDINP|DI[A-D]?|D)(\[[0-9]+\]|[0-9]+)?$}
        ra {^(ADDRARDADDR|ADDRBWRADDR|RADR|DPRA|ADDR[A-D]|A)(\[[0-9]+\]|[0-9]+)?$}
        rd {^(DOUTADOUT|DOUTBDOUT|DOUTPADOUTP|DOUTPBDOUTP|DO[A-D]?|O|DPO|SPO)(\[[0-9]+\]|[0-9]+)?$}
    } $role]
    foreach p $pins {
        set c [single $key [get_cells -of_objects $p]]
        if {![regexp [format {^%s} $scope] [get_property NAME $c]] ||
            ![regexp {^(RAM|URAM)} [get_property REF_NAME $c]] ||
            ![regexp $rx [get_property REF_PIN_NAME $p]]} {error "$key $p"}
    }
    return $pins
}
proc oq::vrfByteUnion {key enables bytes} {
    # A separate write-port enable gates all byte strobes on its RAM.
    # For combined enables each byte must match the exact pin as well.
    set refs [get_property REF_PIN_NAME $enables]
    if {"ENBWREN" in $refs} {
        if {[lsort -unique $refs] ne "ENBWREN" ||
            [lsearch -not -regexp [get_property REF_PIN_NAME $bytes] {^WEBWE(\[[0-9]+\])?$}] >= 0} {
            error "$key inconsistent port B enables"
        }
        set enables [get_cells -of_objects $enables]
        set bytes [get_cells -of_objects $bytes]
    }
    same $key.byteUnion [names $enables] [names $bytes]
}
proc oq::vrf {v width} {
    variable cpuClock
    set e $v/u_engine
    set root $e/u_vrf
    set bytes [expr {$width/8}]
    foreach banned [list {gen_w\[2\]} {gen_r\[5\]}] {
        if {[llength [find C $root/.*$banned.*]]} {error "unexpected port $banned"}
    }
    set storage {}
    foreach w {0 1} {
        foreach r {0 1 2 3 4} {
            set key vrf.w$w.r$r
            # One memory hierarchy per writer. Reader identity comes from
            # the distinct RAMs and the checked address and return paths.
            set scope [format {%s/gen_w\[%d\][./]} $root $w]
            foreach f {we wa wd ra rd} {set p($f) [ramPins $key.$f $scope $f]}
            distinct $p(we) $p(wa) $p(wd) $p(ra) $p(rd)
            lappend storage [get_cells -of_objects $p(we)]
            foreach f {we wa wd} {any $key.$f $p($f)}
            if {$w == 1} {
                set vm $v/u_vmu
                q vmuW1.$r.we [reg $vm/xw_en_q] $p(we)
                q vmuW1.$r.wa [bank $vm/xw_addr_q] $p(wa)
                q vmuW1.$r.wd [bank $vm/xw_data_q] $p(wd)
                foreach f {we wa wd} {
                    q headW1.$r.$f [M headW1.$f.src] $p($f) [M headW1.$f.via]
                }
            } else {
                foreach owner {integer fp auxiliary crypto} {
                    foreach f {we wa wd} {
                        subset writer0.$r.$owner.$f [M w0.$owner.$f.src] $p($f) [M w0.$owner.$f.via]
                    }
                }
            }
            set lanes {}
            for {set b 0} {$b < $bytes} {incr b} {
                set pins [ramPins $key.byte.$b $scope be]
                lappend lanes $pins
                if {$w == 1} {
                    q vmuW1.$r.byte.$b [reg $v/u_vmu/xw_be_q $b] $pins
                    q headW1.$r.byte.$b [M headW1.be.$b] $pins [M headW1.be.$b.via]
                } else {
                    q writer0.$r.byte.$b [M w0.be.$b] $pins
                }
            }
            distinct {*}$lanes
            vrfByteUnion $key $p(we) [concat {*}$lanes]
            route $key.readAddress $key.readCapture
            set ra [M $key.raLaunch]
            set out [M $key.returnD]
            if {[string match RAMB* [get_property REF_NAME [lindex [get_cells -of_objects $p(we)] 0]]]} {
                q $key.ramRead $ra $p(ra)
                subset $key.ramReturn [M $key.readClockPin] $out $p(rd)
            } else {
                subset $key.distributed $ra $out $p(ra) $p(rd)
            }
            if {$r == 4} {
                subset $key.arb [M p4.grantFF] [M $key.addressSinks] [M p4.grant]
                foreach owner {vmu head overlap} {route $key.return.$owner}
            } else {
                q $key.output [M $key.readLaunch] [M p$r.fabricD] [M $key.readOutput]
            }
        }
    }
    distinct {*}$storage
    for {set b 0} {$b < $bytes} {incr b} {
        set lvt [format {%s/gen_lvt[./]gen_b\[%d\][./]} $root $b]
        set table {}
        for {set i 0} {$i < 32} {incr i} {
            set cell [ff [format {%slvt_reg\[%d\](\[0\])?(_rep(__[0-9]+)?)?} $lvt $i]]
            any lvt.$b.entry.$i [pin $cell D]
            lappend table {*}$cell
        }
        foreach r {0 1 2 3 4} {
            set sel [ff [format {%sgen_r\[%d\][./]sel_q_reg(\[0\])?(_rep(__[0-9]+)?)?} $lvt $r]]
            distinct $table $sel
            q lvt.$b.r$r $table [pin $sel D]
            route lvt.$b.r$r.consumer
        }
        foreach w {0 1} {route lvt.$b.w$w.address lvt.$b.w$w.enable}
    }
    route p2.accumulate p4.vmuRequest p4.headRequest p4.overlapRequest \
        p4.retain p4.gather p4.headData p4.overlapData
}
