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

# Write the 32-bit words of sw_ddr.txt, one per line, to consecutive DDR
# addresses from region offset zero through the DDR JTAG-AXI master, in AXI4
# INCR bursts. Each burst is limited by burst_words, the AXI4 maximum of
# 256 beats and the next 4 KiB boundary.
#
# Addresses are region-relative: zero maps to CPU address 0x8000_0000.
# Call hold_image_load (file_to_bram.tcl) first. Its reset clears the caches
# so no stale line hides the new DDR data.
# An FPGA image with the command word keeps the CPU in reset however long the
# DDR load takes. An older image with only a release timer can release it onto
# the parked jump during the transfer, which writes no BRAM to restart the
# timer.
#
# A capability design takes a limit_bytes: the region offset of its tag table,
# which the image must end below. It takes DDR writes only while the CPU is
# held, and a refused write ends the load.

# Share read_image_word from file_to_bram.tcl (already sourced by
# load_software.tcl, and sourced here if file_to_ddr.tcl is used standalone).
if {[info procs read_image_word] eq ""} {
    source [file join [file dirname [file normalize [info script]]] file_to_bram.tcl]
}
source [file join [file dirname [file normalize [info script]]] .. .. sw common ddr_layout.tcl]

# Count every nonblank word in the DDR image file.
proc count_ddr_words {firmware_filename} {
    set file_descriptor [open $firmware_filename r]
    set line_num 0
    set words 0
    try {
        while {[read_image_word $file_descriptor $firmware_filename line_num] ne ""} { incr words }
    } finally {
        close $file_descriptor
    }
    return $words
}

# Run the queued DDR write bursts and delete them. A capability design's
# responses are checked: a refused write ends the load before the CPU is
# released.
proc run_ddr_write_batch {axi checked} {
    if {$checked} {
        set refused [frost_run_ddr_txns $axi ddrwr* STATUS.BRESP]
        if {$refused ne ""} {
            # The master keeps only the last response: repeat the writes one
            # by one to name the first that fails.
            foreach txn [get_hw_axi_txns ddrwr*] {
                set one [frost_run_ddr_txns $axi $txn STATUS.BRESP]
                if {$one ne ""} {
                    set refused "$one (transfer $txn)"
                    break
                }
            }
            error "DDR write refused: $refused. STATUS: [frost_axi_status $axi]"
        }
    } else {
        run_hw_axi [get_hw_axi_txns ddrwr*]
    }
    delete_hw_axi_txn [get_hw_axi_txns ddrwr*]
}

proc file2ddr {firmware_filename {axi_interface_name hw_axi_2} {burst_words 256} {limit_bytes ""}} {
    if {![string is integer -strict $burst_words] || $burst_words <= 0} {
        error "DDR burst_words must be a positive integer: $burst_words"
    }

    set expected_words [count_ddr_words $firmware_filename]
    # The JTAG memory segment ends where the controller registers begin
    # (fpga/build/*_ddr_bd.tcl). Only the VCU118 maps a second GiB. Check
    # the device for a larger image even if the caller omitted the board.
    set capacity [expr {0x40000000 / 4}]
    if {$expected_words > $capacity} {
        set devices [get_hw_devices]
        if {[llength $devices] == 1 &&
            [string match xcvu9p* [get_property PART [lindex $devices 0]]]} {
            set capacity [expr {0x80000000 / 4}]
        }
        if {$expected_words > $capacity} {
            error "DDR image exceeds $capacity words: $expected_words in $firmware_filename"
        }
    }
    set checked [expr {$limit_bytes ne ""}]
    if {$checked} {
        if {![info exists ::image_load_held] || !$::image_load_held} {
            error "A capability design takes DDR writes only after hold_image_load"
        }
        if {$expected_words > $limit_bytes / 4} {
            error "DDR image reaches the capability tag table at offset [format 0x%08x $limit_bytes]: $expected_words words in $firmware_filename"
        }
    }
    set file_descriptor [open $firmware_filename r]

    # Read one burst of words at a time: indexing word by word into a list of
    # the whole multi-MB file is far slower. Running and deleting transactions
    # in batches also bounds how many exist at once.
    set axi [get_hw_axis $axi_interface_name]
    set current_address 0
    set transaction_number 0
    set total_words 0
    set batch 0
    set batch_limit 128

    try {
        set line_num 0
        set eof_reached 0
        while {!$eof_reached} {
            # A caller's burst limit need not divide a 4 KiB page. Count only
            # data words so blank lines consume no space in the burst.
            set page_words [expr {(4096 - ($current_address & 4095)) / 4}]
            set limit [expr {min($burst_words, 256, $page_words)}]
            set chunk [list]
            while {[llength $chunk] < $limit} {
                set word [read_image_word $file_descriptor $firmware_filename line_num]
                if {$word eq ""} {
                    set eof_reached 1
                    break
                }
                lappend chunk $word
            }
            set beats [llength $chunk]
            if {$beats == 0} { break }
            # Refuse growth between passes before scheduling an out-of-range write.
            if {$total_words + $beats > $expected_words} {
                error "DDR image word count mismatch: more than $expected_words words in $firmware_filename"
            }

            # hw_axi puts beat zero in the least-significant word.
            set data ""
            for {set b [expr {$beats - 1}]} {$b >= 0} {incr b -1} {
                append data [lindex $chunk $b]
            }
            create_hw_axi_txn ddrwr$batch $axi \
                -type write -address [format 0x%08x $current_address] -len $beats -data $data
            incr batch
            incr transaction_number
            incr total_words $beats
            incr current_address [expr {4 * $beats}]
            if {$batch >= $batch_limit} {
                run_ddr_write_batch $axi_interface_name $checked
                set batch 0
                puts "  DDR load progress: $total_words words"
                flush stdout
            }
        }
        if {![eof $file_descriptor]} {
            error "Stopped before end of DDR image: $firmware_filename"
        }
    } finally {
        close $file_descriptor
    }

    if {$batch > 0} {
        run_ddr_write_batch $axi_interface_name $checked
    }

    if {$total_words != $expected_words} {
        error "DDR image word count mismatch: wrote $total_words of $expected_words words from $firmware_filename"
    }

    puts "Loaded $total_words DDR words in $transaction_number burst transaction(s)"
}
