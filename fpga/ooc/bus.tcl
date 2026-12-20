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

proc oq::ramClock {p} {
    set cell [single memory [get_cells -of_objects $p]]
    if {![regexp {^RAMB(18|36)} [get_property REF_NAME $cell]]} {error $cell}
    set ref [get_property REF_PIN_NAME $p]
    if {[regexp {^WEA(\[[0-9]+\])?$} $ref]} {
        set clock CLKARDCLK
    } elseif {[regexp {^WEBWE(\[[0-9]+\])?$} $ref]} {
        set clock CLKBWRCLK
    } else {error "write pin $ref"}
    return [clockOf [single $clock [pin $cell $clock]]]
}
proc oq::bus {split} {
    variable master
    variable soc
    variable cpuClock
    set slave $soc/bus_slave
    set ram $soc/data_memory
    foreach f {w_data w_strb} n {512 64} {
        bits bus.$f.enable $master/${f}_q CE $n
        bits bus.$f.data $master/${f}_q D $n
    }
    foreach ch {AW W B AR R} {
        foreach f {valid ready payload owner} {route bus.$ch.$f}
        if {$split} {
            foreach link {memory_cdc dma_cdc} {
                foreach f {write read ready valid reset} {route bus.$link.$ch.$f}
            }
        }
    }
    foreach f {adapter request response arID awID busy pending stale staleAny writeID
               cacheGuard localData localFetch fetchSlots discard error fence serial} {
        route bus.$f
    }
    set by(sys) {}
    set by(prog) {}
    set we [P [format {%s/.*/(WEA|WEBWE)(\[[0-9]+\])?} $ram]]
    foreach p $we {
        set clk [ramClock $p]
        if {$clk ni {sys prog}} {error "unexpected RAM clock on $p"}
        set src [get_cells -of_objects [driver $p]]
        if {[get_property REF_NAME $src] in {GND VCC}} {
            puts "CONSTANT $clk $p $src"
            continue
        }
        lappend by($clk) $p
    }
    countIs runtimeWE [names $by(sys)] 64
    distinct $by(sys) $by(prog)
    foreach clock {sys prog} {
        set lanes {}
        for {set i 0} {$i < 8} {incr i} {
            set d [M bram.$clock.byte.$i]
            foreach p $d {if {[ramClock $p] ne $clock} {error $p}}
            lappend lanes $d
            check bram.$clock.lane.$i [K $clock] $d all $clock $clock [M bram.$clock.enable.$i]
        }
        distinct {*}$lanes
        same $clock [names [concat {*}$lanes]] [names $by($clock)]
        foreach part {address data enable return} {route bram.$clock.$part}
    }
    foreach skid {ar_skid w_skid} {
        check bram.$skid.full [reg $slave/$skid/full_q] $by(sys) subset sys sys [M bram.$skid.select]
    }
    check bram.aw [bank $slave/aw_addr_q] $by(sys) subset sys sys [M bram.writeDecode]
    check bram.wStrb [M bram.skidStrobe] $by(sys) all sys sys [M bram.fastStrobe]
    check bram.wData [M bram.skidData] [M bram.runtimeDIN] all sys sys [M bram.fastData]
    foreach path {fast staged} {
        check bram.$path [M bram.$path.src] $by(sys) all sys sys [M bram.$path.store]
    }
    route bram.arPayload bram.awAddress bram.stagedPayload bram.stagedStrobe \
        bram.turn bram.returnOwner bram.programMirror bram.debugStore \
        dma.writeID dma.readID dma.requestData dma.requestStrobe dma.actualWrite \
        dma.reset dma.credit dma.return dma.stale dma.fence
    foreach ch {AW W B AR R} {
        foreach link {memory dma} {
            foreach use {accept return pressure skid fence restart} {route bus.$link.$ch.$use}
        }
    }
    if {!$split} {route bus.memoryBypass bus.dmaBypass bus.msiDirect bus.debugDirect}
    if {[dict get $::cfg dual]} {
        route nic.lock nic.loop nic.diagToggle nic.diagData nic.diagAck nic.status nic.spi
        foreach fifo {u_tx_fifo u_tx_csum_fifo u_rx_fifo} {
            foreach part {data we address reset return} {route nic.dual.$fifo.$part}
        }
    }
    route bus.idCheck bus.idTruncate bus.malformed bus.ddr bus.ecc bus.uart \
        dma.ingress dma.bridge dma.interconnect dma.alias dma.test dma.nic
    foreach fifo {u_tx_fifo u_tx_csum_fifo u_rx_fifo} {
        foreach part {data we address reset return} {route nic.$fifo.$part}
    }
}
