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


# X3 reference pairs (CPU line, FI_D0 failing word 0 with row, column,
# group and bank). Compare BOTH paths with constants, never derive one
# observation from the other. The two timing probes differ in both halves.
namespace eval x3 {
    variable a 0x80000040
    variable b 0xbfffffc0
    variable lines {
        0x80000040 0x0100000000000004
        0x80000000 0x0100000000000000
        0x80000080 0x0100000000000001
        0x80000100 0x0100000000000002
        0x800001c0 0x0100000000000007
        0x80000200 0x0100000000000800
        0x8000ffc0 0x010000000003f807
        0x80010000 0x0100000001000000
        0x81000000 0x0100000100000000
        0xbfffffc0 0x0100003fff03f807
    }
}

proc x3::expect {field got want} {
    if {$got != $want} {
        error [format "%s got=0x%x expected=0x%x" $field $got $want]
    }
}

# A JTAG clear separates these host reads. Either half may come from
# either injected line or from an empty capture. Check each in isolation.
proc x3::check_split {hi lo} {
    variable a
    variable b
    variable lines
    set first [dict get $lines $a]
    set last [dict get $lines $b]
    if {($hi && $hi != ($first >> 32) && $hi != ($last >> 32)) ||
        ($lo && $lo != ($first & 0xffffffff) && $lo != ($last & 0xffffffff))} {
        error "Unexpected split sample"
    }
}

proc x3::decode {line op arg} {
    set fields {arg reads traps tval status ce ue rd wr axi ca ua polls delay}
    set parts [::split [string trim $line]]
    if {[llength $parts] != [llength $fields] + 2 || [lrange $parts 0 1] ne [list X3ECC $op]} {
        error "Bad X3ECC response: $line"
    }
    set result {}
    foreach key $fields hex [lrange $parts 2 end] {
        if {![regexp {^[0-9a-fA-F]{1,16}$} $hex]} {error "Invalid $key: $hex"}
        dict set result $key [expr {0 + "0x$hex"}]
    }
    expect command [dict get $result arg] $arg
    return $result
}

# Check a quiescent controller snapshot against deltas from the BRAM app.
# No ambiguity is allowed on single-line tests or the outside sweep guards.
# The two exceptional UE signatures still require the CPU SLVERR and trap.
proc x3::verify {kind pa before after ctrl prior {inside 0}} {
    variable lines
    variable a
    variable b
    dict with after {}
    if {$polls <= [dict get $before polls]} {error "ECC polls stopped"}
    set dce [expr {$ce - [dict get $before ce]}]
    set due [expr {$ue - [dict get $before ue]}]
    set drd [expr {$rd - [dict get $before rd]}]
    set fault [expr {$kind in {ue ce_ue}}]
    expect traps $traps $fault
    expect mtval $tval [expr {$fault ? $pa : 0}]
    expect AXI_RD_ERRS $drd $fault
    expect AXI_WR_ERRS $wr [dict get $before wr]
    if {$fault} {
        expect AXI_ERR [expr {$axi & ~0x1f00}] 4
    } else {
        expect AXI_ERR $axi [dict get $before axi]
    }

    set outcome normal
    set flags 0
    set nce 0
    set nue $fault
    set want_ca [dict get $before ca]
    set want_ua [dict get $before ua]
    set want_ffa 0
    set count $prior
    set nreads 1
    if {$kind in {ce stream split train ce_ue ce_ce}} {
        set flags 0x11
        set want_ca $pa
        set nce 1
        if {$kind in {ce_ue ce_ce}} {
            set want_ca $a
            set nreads 2
        } elseif {$kind eq "train"} {
            set nreads 127
            set nce 127
        } elseif {$kind in {stream split}} {
            if {$reads < 2} {error "Short stream"}
            set nreads $reads
            set nce $reads
            if {$kind eq "split"} {
                # The BRAM app also checks the address after each poll,
                # including retention when a JTAG clear suppresses NEW.
                if {$ca != $a && $ca != $b} {error "Mixed CE address"}
                set want_ca $ca
            }
        }
        set count [expr {1 + ($prior + $nce - 1) % 127}]
    } elseif {$kind ni {clean ue}} {
        error "Unknown case $kind"
    }

    if {$kind eq "ce_ce"} {
        expect prime $prior 127
        set nce 2
        set count [dict get $ctrl count]
        if {$count == 1 && $dce == 2} {
            set outcome before
        } elseif {$count == 2 && $dce == 2} {
            set outcome after
            set want_ca $b
        } elseif {$inside && $count == 1 && $dce == 1} {
            set outcome rewrite_candidate
            set nce 1
            # The second capture can be on either side of CE W1C.
            if {$ca == $b} {set want_ca $b}
        } else {
            error "Unexpected CE rewrite count=$count delta=$dce"
        }
    }
    if {$fault} {
        set flags [expr {$flags | 4}]
        set raw [dict get $ctrl ufa]
        if {$inside && $kind eq "ce_ue" && !$raw} {
            if {![dict get $ctrl status]} {
                set outcome same_candidate
                set nue 0
            } else {
                set outcome next_candidate
                set flags [expr {$flags | 2}]
            }
        } else {
            set want_ffa [dict get $lines $pa]
            set want_ua $pa
            set flags [expr {$flags | 0x22}]
        }
    }

    expect reads $reads $nreads
    expect STATUS $status $flags
    expect CE_COUNT $dce $nce
    expect UE_COUNT $due $nue
    expect CE_ADDR $ca $want_ca
    expect UE_ADDR $ua $want_ua
    expect ECC_STATUS [dict get $ctrl status] $nue
    expect CE_CNT [dict get $ctrl count] $count
    expect CE_FFA [dict get $ctrl cfa] 0
    expect UE_FFA [dict get $ctrl ufa] $want_ffa
    return $outcome
}
