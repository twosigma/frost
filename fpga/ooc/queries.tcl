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

namespace eval oq {
    variable bindings {}
    variable routes {}
    variable used {}
    variable exceptions {}
    variable serial 0
    variable cpuClock sys
    variable out
    variable inv
    variable copies {(_rep(__[0-9]+)?)?}
}
proc oq::need {id xs} {
    if {![llength $xs]} {error "missing $id"}
    return $xs
}
proc oq::countIs {id xs n} {
    if {[llength $xs] != $n} {error "$id expected $n got [llength $xs]"}
    return $xs
}
proc oq::single {id xs} {return [lindex [countIs $id $xs 1] 0]}
proc oq::names {xs} {
    if {![llength $xs]} {return {}}
    return [lsort -unique [get_property NAME $xs]]
}
proc oq::same {id a b} {
    if {[lsort $a] ne [lsort $b]} {error "$id membership differs: $a / $b"}
}
proc oq::quote {s} {return [regsub -all {[][(){}.*+?^$|\\]} $s {\\&}]}
proc oq::find {kind re} {
    set cmd [dict get {P get_pins C get_cells N get_nets} $kind]
    return [$cmd -quiet -hierarchical -regexp [format {^(%s)$} $re]]
}
proc oq::P {re} {return [need "pin $re" [find P $re]]}
proc oq::C {re} {return [need "cell $re" [find C $re]]}
proc oq::N {re} {return [need "net $re" [find N $re]]}
proc oq::K {name} {return [single $name [get_clocks -quiet $name]]}
proc oq::pin {cells ref} {
    return [need $ref [get_pins -quiet -of_objects $cells -filter "REF_PIN_NAME == $ref"]]
}
proc oq::clockOf {pin} {
    return [get_property NAME [single "clock of $pin" [get_clocks -quiet -of_objects $pin]]]
}
proc oq::on {pins clk} {
    foreach p $pins {
        if {[clockOf $p] ne $clk} {error "wrong clock on $p, expected $clk"}
    }
}
proc oq::ff {re} {
    set cells [C $re]
    foreach c $cells {
        if {![string match FD* [get_property REF_NAME $c]]} {error "not a flop $c"}
    }
    return $cells
}
proc oq::reg {base {i -}} {
    variable copies
    set bit ""
    if {$i ne "-"} {set bit [format {\[%d\]} $i]}
    return [ff [format {%s_reg%s%s} $base $bit $copies]]
}
proc oq::bank {base} {
    variable copies
    return [ff [format {%s_reg(\[[0-9]+\])*%s} $base $copies]]
}
proc oq::loadTables {} {
    variable bindings
    variable routes
    set bindings {}
    set routes {}
    foreach line [::rows objects.tsv] {
        lassign [split $line "\t"] id kind name
        if {[llength [split $line "\t"]] != 3 || $name eq ""} {error $line}
        set obj [single $line [find $kind [quote $name]]]
        if {[dict exists $bindings $id] && $obj in [dict get $bindings $id]} {error $line}
        dict lappend bindings $id $obj
    }
    foreach line [::rows routes.tsv] {
        set row [split $line "\t"]
        if {[llength $row] != 7} {error $line}
        lassign $row key i
        if {[dict exists $routes $key $i]} {error "duplicate $line"}
        dict set routes $key $i [lrange $row 2 end]
    }
}
proc oq::M {key} {
    variable bindings
    if {![dict exists $bindings $key]} {error "unmapped object $key"}
    return [need $key [dict get $bindings $key]]
}
proc oq::begin {clk} {
    variable out
    variable inv
    variable cpuClock
    variable exceptions
    variable used
    variable serial
    set used {}
    set serial 0
    set exceptions {}
    foreach line [::rows absence.tsv] {
        set fields [split $line "\t"]
        lassign $fields id reason proof
        if {[llength $fields] != 3 || $reason ni {NO_PATH PRUNED} || $proof eq "" ||
            [dict exists $exceptions $id]} {error $line}
        dict set exceptions $id $reason
    }
    set cpuClock $clk
    file mkdir probes
    set out [open watches.tsv w]
    set inv [open inventory.tsv w]
    ::header $out
    puts $inv "group\tminimum\tmatched\ttimed\tsynchronous"
    loadTables
}
proc oq::absent {id why} {
    variable exceptions
    if {![dict exists $exceptions $id] || [dict get $exceptions $id] ne $why} {
        error "unapproved $why $id"
    }
    dict unset exceptions $id
    puts "ABSENCE $why $id"
}
proc oq::any {id dst args} {
    variable cpuClock
    q $id [K $cpuClock] $dst {*}$args
}
proc oq::bits {id base term n {src {}}} {
    set result {}
    for {set i 0} {$i < $n} {incr i} {
        set d [pin [reg $base $i] $term]
        any $id.$i.all $d
        if {[llength $src]} {q $id.$i.from $src $d}
        lappend result {*}$d
    }
    return $result
}
proc oq::route {args} {
    variable routes
    foreach key $args {
        if {![dict exists $routes $key]} {error "unreviewed route $key"}
        set i 0
        foreach k [lsort -integer [dict keys [dict get $routes $key]]] {
            if {$k != $i} {error "$key missing segment $i"}
            lassign [dict get $routes $key $k] from through to a b
            set v {}
            if {$through ne "-"} {
                foreach name [split $through ,] {lappend v [M $name]}
            }
            check $key.$i [M $from] [M $to] all $a $b {*}$v
            incr i
        }
    }
}
proc oq::distinct {args} {
    set seen {}
    foreach group $args {
        foreach name [names [need disjoint $group]] {
            if {[dict exists $seen $name]} {error "overlap $name"}
            dict set seen $name 1
        }
    }
}
proc oq::end {} {
    variable out
    variable inv
    variable exceptions
    close $out
    close $inv
    if {[dict size $exceptions]} {error "stale absence rows $exceptions"}
}

proc oq::finite {label value} {
    if {![regexp {^[+-]?([0-9]+(\.[0-9]*)?|\.[0-9]+)([Ee][+-]?[0-9]+)?$} $value] ||
        abs(double($value)) >= Inf} {error "$label non-finite '$value'"}
    return $value
}

proc oq::related {a b} {
    return [expr {$a eq $b || ($a in {sys prog} && $b in {sys prog})}]
}

# Include the timing point's net aliases as well as the actual leaf pin. The
# exact field order is significant, including the input to each LUT.
proc oq::trace {report} {
    set points {}
    foreach line [split $report "\n"] {
        if {[regexp {(?:\s[rf]\s+|[0-9]\s{3,})(\S+)\s*$} $line -> item]} {
            lappend points $item
        }
    }
    return $points
}

proc oq::ordered {id points selectors} {
    set index -1
    foreach choices $selectors {
        set next [llength $points]
        foreach choice [need "through $id" $choices] {
            set pos [lsearch -exact -start [expr {$index+1}] $points $choice]
            if {$pos >= 0 && $pos < $next} {set next $pos}
        }
        if {$next == [llength $points]} {error "WRONG_ORDERED_ARC $id $choices after $index"}
        set index $next
    }
}

proc oq::measure {id kind from vias dst} {
    set n [llength $dst]
    if {!$n || $n > 256 || $kind ni {max min} || [llength [names $dst]] != $n} {
        error "invalid chunk $id"
    }
    set opts [list -delay_type $kind -nworst 1 -max_paths [expr {$n+1}] \
        -sort_by slack -no_report_unconstrained]
    if {$from ne "*"} {lappend opts -from [need "launch $id" $from]}
    foreach v $vias {lappend opts -through [need "through $id" $v]}
    set paths [get_timing_paths {*}$opts -to $dst]
    if {[llength $paths] != $n} {error "missing or saturated $kind $id"}
    set seen {}
    foreach p $paths {
        foreach field {SLACK REQUIREMENT} {finite "$id $field" [get_property $field $p]}
        lappend seen [get_property ENDPOINT_PIN $p]
    }
    same "$id $kind" [names $dst] $seen
    return $paths
}

proc oq::check {id src dst scope a b args} {
    variable inv
    variable out
    variable used
    variable serial
    variable exceptions
    need "source $id" $src
    need "destination $id" $dst
    if {[dict exists $used $id]} {error "duplicate $id"}
    dict set used $id 1
    if {$scope eq "trial" && [dict exists $exceptions $id]} {
        set opts [list -setup -from $src -to $dst -max_paths 1 -no_report_unconstrained]
        foreach via $args {lappend opts -through [need $id $via]}
        if {[llength [get_timing_paths {*}$opts]]} {error "unexpected reachable $id"}
        absent $id NO_PATH
        route $id.adjacent
        return
    }
    if {$scope in {trial subset}} {
        # The independently reviewed connected subset is mandatory. A single
        # winning point may never stand in for a partially connected bank.
        set available [names $dst]
        set dst [M $id.connected]
        foreach d [names $dst] {if {$d ni $available} {error "$id $d"}}
    } elseif {$scope ne "all"} {error "scope $scope"}
    set selectors {}
    foreach v $args {lappend selectors [names [need $id $v]]}
    set kinds {max}
    if {[related $a $b]} {lappend kinds min}
    foreach kind $kinds {
        set seen {}
        for {set i 0} {$i < [llength $dst]} {incr i 256} {
            set chunk [lrange $dst $i [expr {$i+255}]]
            foreach p [measure $id $kind $src $args $chunk] {
                set ep [get_property ENDPOINT_PIN $p]
                lappend seen $ep
                if {[get_property STARTPOINT_CLOCK $p] ne $a ||
                    [get_property ENDPOINT_CLOCK $p] ne $b} {error "wrong clocks $id $ep"}
                set file [format {probes/%09d.rpt} [incr serial]]
                set report [report_timing -of_objects $p -input_pins -path_type full_clock_expanded -return_string]
                ordered $id [trace $report] [list {*}$selectors [list $ep]]
                set ch [open $file w]
                puts $ch $report
                close $ch
                ::savepath $out $id.$kind $p 1
            }
        }
        same $id [names $dst] $seen
        set n [llength $seen]
        puts $inv [join [list $id.$kind $n $n $n [expr {[related $a $b] ? $n : 0}]] "\t"]
    }
}
proc oq::q {id src dst args} {
    variable cpuClock
    check $id $src $dst all $cpuClock $cpuClock {*}$args
}
proc oq::trial {id src dst args} {
    variable cpuClock
    check $id $src $dst trial $cpuClock $cpuClock {*}$args
}
proc oq::subset {id src dst args} {
    variable cpuClock
    check $id $src $dst subset $cpuClock $cpuClock {*}$args
}
