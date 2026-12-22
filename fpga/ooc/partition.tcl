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

proc oq::discover {h} {
    set f [open cells.tsv w]
    set g [open primitive_pins.tsv w]
    set regs [all_registers]
    set hard [get_cells -quiet -hierarchical -filter \
        {IS_PRIMITIVE == 1 && (REF_NAME =~ RAM* || REF_NAME =~ URAM* || REF_NAME =~ DSP* || REF_NAME =~ SRL*)}]
    set cells [lsort -unique [concat $regs $hard]]
    set resetModel {}
    if {[llength $cells]} {
        set cnames [get_property NAME $cells]
        set crefs [get_property REF_NAME $cells]
        foreach c $cells name $cnames ref $crefs {
            set kind DUT
            if {$h == 5 && [regexp {^rst_line_q_reg(_rep(__[0-9]+)?)?$} $name]} {
                lappend resetModel $c
                puts $f [join [list $name $ref RESET] "\t"]
                continue
            }
            if {[regexp {^i_[^/]+_q_reg[^/]*$} $name]} {set kind IN}
            if {[regexp {^o_[^/]+_q_reg[^/]*$} $name]} {set kind OUT}
            if {$h == 1 && [regexp {^(pc_|provider|split_retarget|fetch_fatal)[^/]*$} $name]} {
                set kind MODEL
            }
            if {$h == 8 && [regexp {^fetch_fatal_q_reg[^/]*$} $name]} {set kind MODEL}
            if {$kind eq "DUT" && [string first / $name] < 0} {set kind UNCLASSIFIED}
            puts $f [join [list $name $ref $kind] "\t"]
        }
    }
    if {$h == 5} {need resetModel $resetModel}
    if {[llength $cells]} {
        set allPins [get_pins -of_objects $cells]
        if {[llength $allPins]} {
            set pnames [get_property NAME $allPins]
            set prefs [get_property REF_PIN_NAME $allPins]
            set pdirs [get_property DIRECTION $allPins]
            # Resolve each pin to its single direct net, then map to the canonical
            # PARENT net in bulk so discovery stays O(N) instead of expanding every
            # hierarchical net segment on global nets such as clocks and resets.
            array set pmap {}
            set unets [get_nets -quiet -of_objects $allPins]
            if {[llength $unets]} {
                set unames [get_property NAME $unets]
                set uparents [get_property PARENT $unets]
                foreach un $unames up $uparents {
                    set pmap($un) [expr {$up ne "" ? $up : $un}]
                }
                foreach un $unames {
                    set cur $pmap($un)
                    set seen [list $un]
                    while {[info exists pmap($cur)] && $pmap($cur) ne $cur && $cur ni $seen} {
                        lappend seen $cur
                        set cur $pmap($cur)
                    }
                    set pmap($un) $cur
                }
            }
            set rows {}
            foreach p $allPins pn $pnames pr $prefs pd $pdirs {
                set nets [get_nets -quiet -of_objects $p]
                set ncount [llength $nets]
                if {$ncount == 0} {
                    set netName ""
                } elseif {$ncount == 1} {
                    set net [lindex $nets 0]
                    if {[info exists pmap($net)]} {
                        set netName $pmap($net)
                    } else {
                        set parent [get_property PARENT $net]
                        set netName [expr {$parent ne "" ? $parent : [get_property NAME $net]}]
                    }
                } else {
                    set resolved {}
                    foreach net $nets {
                        if {[info exists pmap($net)]} {
                            lappend resolved $pmap($net)
                        } else {
                            set parent [get_property PARENT $net]
                            lappend resolved [expr {$parent ne "" ? $parent : [get_property NAME $net]}]
                        }
                    }
                    set netName [join [lsort -unique $resolved] " "]
                }
                lappend rows "$pn\t$pr\t$pd\t$netName"
            }
            puts -nonewline $g "[join [lsort $rows] \n]\n"
        }
    }
    close $g
    close $f
}
proc oq::resolve {kind n} {
    if {$kind eq "T"} {
        return [single $n [get_ports -quiet -regexp [format {^%s$} [quote $n]]]]
    }
    if {$kind ne "P"} {error $kind}
    return [single $n [P [quote $n]]]
}

# A reviewed role describes one connected source, output, ordered alternative
# and capture. Re-resolve each literal independently in the open checkpoint.
proc oq::literal {name} {
    set p [find P [quote $name]]
    if {![llength $p]} {set p [find N [quote $name]]}
    return [single $name $p]
}

proc oq::uses {} {
    set f [open consumers.tsv w]
    foreach row [need uses [::rows uses.tsv]] {
        lassign [countIs use [split $row "\t"] 4] capture out branch sink
        set d [literal $capture]
        set q [literal $out]
        set arc [literal $branch]
        set load [literal $sink]
        set cell [single $d [get_cells -of_objects $d]]
        set next [single $load [get_cells -of_objects $load]]
        if {[get_cells -of_objects $q] ne $cell || [get_property DIRECTION $q] ne "OUT" ||
            [get_property DIRECTION $arc] ne "OUT" || [get_property DIRECTION $load] ne "IN" ||
            [regexp {^o_[^/]+_q_reg} $next]} {error "invalid consumer $row"}
        set fwd [names [all_fanout -flat -from $q -through $arc -endpoints_only]]
        set rev [names [all_fanin -flat -to $load -through $arc -startpoints_only]]
        if {$sink ni $fwd || ($out ni $rev && $cell ni [names [get_cells -quiet -of_objects \
                [all_fanin -flat -to $load -through $arc -startpoints_only]]])} {
            error "DEAD_CONSUMER $capture $branch $sink"
        }
        puts $f $row
    }
    close $f
}

proc oq::roles {} {
    variable phase
    file mkdir paths
    set f [open paths.tsv w]
    set expected {}
    set serial 0
    foreach row [need roles [::rows roles.tsv]] {
        lassign [countIs route [split $row "\t"] 11] key start q via sink a b group kind edge req
        if {$kind ni {min max} || [dict exists $expected $key]} {error "role $row"}
        set sp [literal $start]
        set op [literal $q]
        set ep [literal $sink]
        set cell [single $sp [get_cells -of_objects $sp]]
        on $sp $a
        if {[get_cells -of_objects $op] ne $cell || [get_property DIRECTION $op] ne "OUT"} {
            error "WRONG_LAUNCH $key $start $q"
        }
        set through {}
        if {$via ne "-"} {
            foreach v [split $via ,] {lappend through [literal $v]}
        }
        set p [single $key [measure $key $kind $cell [linsert $through 0 $op] $ep]]
        set actual [get_property STARTPOINT_PIN $p]
        if {$actual ne $start || [get_property STARTPOINT_CLOCK $p] ne $a ||
            [get_property ENDPOINT_CLOCK $p] ne $b || [get_property GROUP $p] ne $group} {
            error "WRONG_LAUNCH $key $start $actual"
        }
        set required [get_property REQUIREMENT $p]
        if {abs($required-[finite $key $req])>0.0006} {error "REQUIREMENT $key"}
        set report [report_timing -of_objects $p -input_pins -path_type full_clock_expanded -return_string]
        if {![regexp {Requirement:\s+\S+\s+\(\S+ (rise|fall)@\S+ - \S+ (rise|fall)@} $report -> to from] ||
            "$from-$to" ne $edge} {error "edge $key"}
        set points [trace $report]
        ordered $key $points [list [list $start] [list $q] {*}$through [list $sink]]
        set file [format {paths/%09d.rpt} [incr serial]]
        set ch [open $file w]
        puts $ch $report
        close $ch
        puts $f [join [list $key $actual $q $via $sink $a $b $group $kind $edge $required \
            [get_property SLACK $p] $file] "\t"]
        dict set expected $key 1
    }
    close $f
    uses
}

proc oq::partition {h clocks} {
    set types {}
    foreach row [need blocks [::rows blocks.tsv]] {
        lassign [countIs block [split $row "\t"] 2] k type
        if {$type ni {DUT IN OUT MODEL RESET} || [dict exists $types $k]} {error $row}
        dict set types $k $type
    }
    set sources {}
    set targets {}
    set owner {}
    foreach row [need pins [::rows pins.tsv]] {
        lassign [countIs pin [split $row "\t"] 6] block role clk kind name logical
        set type [dict get $types $block]
        if {$role ni {S D} || $clk ni $clocks || $logical eq "" || [dict exists $owner $role $name]} {
            error "partition $row"
        }
        set obj [resolve $kind $name]
        dict set owner $role $name [list $block $clk $logical $type]
        if {$role eq "S"} {
            if {$kind eq "P"} {on $obj $clk; set obj [single $name [get_cells -of_objects $obj]]}
            dict set sources $name $obj
        } else {
            dict set targets $name $obj
        }
    }
    set f [open population.tsv w]
    set paths [open by_source.tsv w]
    ::header $paths
    # Physical membership precedes any ranking. Resolve every connected
    # start, then query each copy, source block, pair and unrestricted sink.
    dict for {name d} $targets {
        lassign [dict get $owner D $name] target b logical dtype
        set banks {}
        set pairs {}
        set incoming [all_fanin -flat -startpoints_only -to $d]
        foreach sp [need "fanin $name" $incoming] {
            set start [get_property NAME $sp]
            if {![dict exists $sources $start]} {
                set cell [single $sp [get_cells -of_objects $sp]]
                set start [single "clock for $sp" [names [get_pins -of_objects $cell -filter {IS_CLOCK == 1}]]]
            }
            lassign [dict get $owner S $start] block a bit stype
            set cell [dict get $sources $start]
            set kinds {max}
            if {[related $a $b]} {lappend kinds min}
            foreach kind $kinds {
                set key [list $block $a $kind]
                set pair [list $a $kind]
                set p [single $name [measure $name $kind $cell {} $d]]
                if {[get_property STARTPOINT_PIN $p] ne $start} {error "WRONG_LAUNCH $start $name"}
                if {[get_property STARTPOINT_CLOCK $p] ne $a || [get_property ENDPOINT_CLOCK $p] ne $b} {
                    error "wrong pair $start $name"
                }
                ::savepath $paths $block.$kind $p 1
                set v [get_property SLACK $p]
                dict lappend banks $key $cell
                dict lappend pairs $pair $v
                puts $f [join [list copy $block $target $a $b $stype $dtype $name $logical $kind $v $start] "\t"]
            }
        }
        dict for {key src} $banks {
            lassign $key block a kind
            set p [single $name [measure $name $kind [lsort -unique $src] {} $d]]
            puts $f [join [list bank $block $target $a $b [dict get $types $block] $dtype \
                $name $logical $kind [get_property SLACK $p] [get_property STARTPOINT_PIN $p]] "\t"]
        }
        set global {}
        dict for {key values} $pairs {
            lassign $key a kind
            set p [single $name [measure $name $kind [K $a] {} $d]]
            set v [get_property SLACK $p]
            if {$v != [lindex [lsort -real $values] 0]} {error "pair membership $name $key"}
            dict lappend global $kind $v
            puts $f [join [list pair - $target $a $b - $dtype $name $logical $kind $v [get_property STARTPOINT_PIN $p]] "\t"]
        }
        dict for {kind values} $global {
            set p [single $name [measure $name $kind * {} $d]]
            set v [get_property SLACK $p]
            if {$v != [lindex [lsort -real $values] 0]} {error "global membership $name $kind"}
            puts $f [join [list global - $target [get_property STARTPOINT_CLOCK $p] $b - $dtype \
                $name $logical $kind $v [get_property STARTPOINT_PIN $p]] "\t"]
        }
    }
    close $paths
    close $f
    roles
}
