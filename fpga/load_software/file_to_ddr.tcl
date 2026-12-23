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
# INCR bursts of up to burst_words words rather than one transaction per word.
#
# Addresses are region-relative: zero maps to CPU address 0x8000_0000, the
# 1 GiB cached-region base. Call hold_image_load (file_to_bram.tcl) first. The
# reset it starts clears the caches, so no stale line hides the new DDR data.
# An FPGA image with the command word keeps the CPU in reset however long the
# DDR load takes. An older image with only a release timer can release it onto
# the parked jump during the transfer, which writes no BRAM to restart the
# timer.
proc file2ddr {firmware_filename {axi_interface_name hw_axi_2} {burst_words 256}} {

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

    while {1} {
        # Skip blanks so nonblank word N remains at offset N.
        set chunk [list]
        for {set i 0} {$i < $burst_words} {incr i} {
            if {[gets $file_descriptor word_hex_value] < 0} { break }
            set trimmed [string trim $word_hex_value]
            if {$trimmed ne ""} { lappend chunk $trimmed }
        }
        set beats [llength $chunk]
        if {$beats == 0} { break }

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
            run_hw_axi [get_hw_axi_txns ddrwr*]
            delete_hw_axi_txn [get_hw_axi_txns ddrwr*]
            set batch 0
            puts "  DDR load progress: $total_words words"
            flush stdout
        }
    }
    close $file_descriptor

    if {$batch > 0} {
        run_hw_axi [get_hw_axi_txns ddrwr*]
        delete_hw_axi_txn [get_hw_axi_txns ddrwr*]
    }

    puts "Loaded $total_words DDR words in $transaction_number burst transaction(s)"
}
