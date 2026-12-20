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

# Each snapshot and reopen owns a fresh directory and fresh object collections.
proc take_snapshot {phase stage verify} {
    global root cfg spec
    file mkdir $phase
    cd $phase
    try {
        set h [dict get $cfg h]
        set split [dict get $cfg split]
        set ::oq::bindings {}
        set ::oq::routes {}
        set ::oq::phase $stage
        set ::oq::cpuClock [expr {$split ? "core" : "sys"}]
        if {$verify} {
            foreach path [glob $root/maps/$stage/*.tsv] {file copy $path .}
        }
        oq::snapshot $cfg $spec
        oq::discover $h
        if {$verify} {
            oq::verify $h $split [dict keys $spec] [dict get $cfg effective_keys] \
                [dict get $cfg width] [dict get $cfg misses] [dict get $cfg beat] [dict get $cfg trap]
        }
    } finally {cd $root}
}

if {[dict get $cfg action] eq "discover"} {
    if {[dict get $cfg h] == 7} {oq::boundary $cfg 1}
    take_snapshot synth synth 0
    write_checkpoint synth.dcp
    opt_design -directive Explore
    take_snapshot mapped mapped 0
    write_checkpoint mapped.dcp
    close_project
    open_checkpoint mapped.dcp
    take_snapshot reopened mapped 0
    close_project
    close [open DISCOVERED {WRONLY CREAT EXCL}]
} else {
    foreach stage {synth mapped} {
        open_checkpoint $stage.dcp
        take_snapshot $stage $stage 1
        close_project
    }
    close [open COMPLETE {WRONLY CREAT EXCL}]
}
