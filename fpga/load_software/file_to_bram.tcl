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

# Write low-BRAM images, one 32-bit hex word per line, and the image-load
# commands through the JTAG AXI4-Lite master.
#
# The master's 512 KiB window holds the 256 KiB low BRAM in its lower half. The
# last word of the window takes commands and never reaches the BRAM. Any write
# in the window puts the CPU in reset, and only load_complete_key written to
# load_command_address lets it run. The address and key must match
# boards/xilinx_bram_loader.sv.
#
# In an FPGA image whose window is only 256 KiB, a timer releases the CPU 2^27
# CPU/4 cycles after the last write. The command address then selects the last
# BRAM word, which the linker scripts leave to the stack, and the parked word
# keeps the CPU from running a partial image if the timer expires during a load.
set ::bram_words 65536
set ::load_command_address 0x0007fffc
set ::load_hold_command 484F4C44  ;# "HOLD": any value except the key
set ::load_complete_key 444F4E45  ;# "DONE"
set ::parked_word 0000006F        ;# jal x0, 0
# 1 between hold_image_load and release_image_load.
set ::image_load_held 0

# Return the next nonblank 32-bit hex word, or an empty string at EOF.
# Advances line_var for each line read and aborts with filename and line number
# if a nonblank line is not exactly eight hexadecimal digits.
proc read_image_word {channel filename line_var} {
    upvar 1 $line_var line_num
    while {[gets $channel line] >= 0} {
        incr line_num
        set word [string trim $line " \t\r"]
        if {$word eq ""} {continue}
        if {[string length $word] != 8 || ![regexp {^[0-9A-Fa-f]{8}$} $word]} {
            set display [string map [list "\x00" "\\x00"] $word]
            error "Invalid 32-bit hex word at ${filename}:${line_num}: '$display'"
        }
        return $word
    }
    return ""
}

proc count_bram_words {firmware_filename} {
    set file_descriptor [open $firmware_filename r]
    set line_num 0
    set words 0
    try {
        while {[read_image_word $file_descriptor $firmware_filename line_num] ne ""} {incr words}
    } finally {
        close $file_descriptor
    }
    return $words
}

# Write one word in a transaction of its own and wait for it to finish.
proc write_bram_word {axi_interface_name transaction_name address word} {
    create_hw_axi_txn $transaction_name [get_hw_axis $axi_interface_name] \
        -type write -address [format 0x%08x $address] -len 1 -data $word
    run_hw_axi [get_hw_axi_txns $transaction_name]
    delete_hw_axi_txn [get_hw_axi_txns $transaction_name]
}

# Put the CPU in reset, then park its reset entry. The command comes first
# because an FPGA image with the command word requests reset without touching
# BRAM. With only a release timer, the command write lands at 0x3fffc, in the
# stack region, so the running program's memory can change as reset begins.
proc hold_image_load {axi_interface_name} {
    write_bram_word $axi_interface_name loadhold $::load_command_address $::load_hold_command
    write_bram_word $axi_interface_name loadpark 0 $::parked_word
    set ::image_load_held 1
}

# Write the image's first word over the parked one, then let the CPU run. Call
# this only after every other image write has succeeded. An FPGA image with a
# release timer may have started the CPU on the parked word by then, so the hold
# command comes first. The key follows the first word directly: if that timer
# expired between them, the program would start and the key would restart it.
proc release_image_load {axi_interface_name first_word} {
    write_bram_word $axi_interface_name loadhold $::load_command_address $::load_hold_command
    write_bram_word $axi_interface_name loadfirst 0 $first_word
    write_bram_word $axi_interface_name loaddone $::load_command_address $::load_complete_key
    set ::image_load_held 0
}

# Write the image except its first word, and return that word for
# release_image_load. The reset entry stays parked until then. The words go in
# ascending order, in batches that bound how many transactions exist at once.
proc file2bram {base_memory_address firmware_filename {axi_interface_name hw_axi_1} {batch_limit 64}} {

    set file_descriptor [open $firmware_filename r]
    set line_num 0
    set current_address $base_memory_address
    set batch_word_count 0
    set total_words 1

    try {
        set first_word [read_image_word $file_descriptor $firmware_filename line_num]
        if {$first_word eq ""} {
            error "BRAM image contains no data words: $firmware_filename"
        }

        while {[set word_hex_value [read_image_word $file_descriptor $firmware_filename line_num]] ne ""} {
            incr current_address 4
            create_hw_axi_txn bramwr$batch_word_count [get_hw_axis $axi_interface_name] \
                -type write -address [format 0x%08x $current_address] -len 1 -data $word_hex_value
            incr batch_word_count
            incr total_words

            if {$batch_word_count >= $batch_limit} {
                run_hw_axi [get_hw_axi_txns bramwr*]
                delete_hw_axi_txn [get_hw_axi_txns bramwr*]
                set batch_word_count 0
            }
        }
    } finally {
        close $file_descriptor
    }

    if {$batch_word_count > 0} {
        run_hw_axi [get_hw_axi_txns bramwr*]
        delete_hw_axi_txn [get_hw_axi_txns bramwr*]
    }

    puts "Loaded [expr {$total_words - 1}] of $total_words BRAM words. The first follows at release."
    return $first_word
}
