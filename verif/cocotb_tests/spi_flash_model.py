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

#    Copyright (c) 2026 John Goodacre.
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

"""A behavioural SPI NOR flash for the boot lanes.

It answers the commands the boot ROM and the FSBL send (sw/apps/bootrom,
sw/apps/fsbl) on the SPI pins of the frost top, and nothing else: read
identifier (0x9F), enter four-byte addressing (0xB7) and read with a four-byte
address (0x13). Other commands, and clocks while chip select is high, are
ignored. There is no timing check, no status register, no write and no erase.

SPI mode 0, most significant bit first, as soc_top's boot controller drives it:
MOSI is sampled on the rising edge of SCK and MISO changes on the falling edge,
so the controller's synchroniser sees a settled level at the next rising edge.

The contents are the boot partition written by fpga/flash/make_flash_image.py,
placed at FLASH_BOOT_BASE; every other byte reads 0xFF, as erased flash does.
"""

from pathlib import Path
from typing import Any

import cocotb
from cocotb.triggers import FallingEdge, RisingEdge

# sw/lib/include/flash_boot.h, fpga/flash/make_flash_image.py
FLASH_BOOT_BASE = 0x04000000

COMMAND_READ_IDENTIFIER = 0x9F
COMMAND_ENTER_4BYTE = 0xB7
COMMAND_READ_4BYTE = 0x13

# Any identifier: the boot ROM prints it and does not compare it.
IDENTIFIER = (0x20, 0xBB, 0x21)


class SpiFlashModel:
    """Serve one flash image on the dut's SPI pins until the test ends."""

    def __init__(
        self, dut: Any, image: bytes, base_address: int = FLASH_BOOT_BASE
    ) -> None:
        """Keep the pins and the image; start() begins serving."""
        self.chip_select_n = dut.o_spi_cs_n
        self.clock = dut.o_spi_sck
        self.data_in = dut.o_spi_mosi
        self.data_out = dut.i_spi_miso
        self.image = image
        self.base_address = base_address
        self.four_byte_addressing = False
        self.commands: dict[int, int] = {}
        self.bytes_read = 0
        # Start address and byte count of the read in the current session.
        self.session_read: tuple[int, int] | None = None

    @classmethod
    def from_file(cls, dut: Any, path: Path) -> "SpiFlashModel":
        """Make a model whose boot partition is the file's bytes."""
        return cls(dut, path.read_bytes())

    def start(self) -> None:
        """Idle the data line and serve every chip-select session."""
        self.data_out.value = 1
        cocotb.start_soon(self._serve())

    def byte_at(self, address: int) -> int:
        """Return the byte at a flash address; erased flash outside the image."""
        offset = address - self.base_address
        if 0 <= offset < len(self.image):
            return self.image[offset]
        return 0xFF

    async def _serve(self) -> None:
        """Run one session per chip-select low period."""
        while True:
            if int(self.chip_select_n.value):
                await FallingEdge(self.chip_select_n)
            session = cocotb.start_soon(self._session())
            await RisingEdge(self.chip_select_n)
            if not session.done():
                session.cancel()
            self.data_out.value = 1
            if self.session_read is not None:
                address, count = self.session_read
                cocotb.log.info(
                    f"SPI flash: read of {count} bytes from 0x{address:08X} ended"
                )
                self.session_read = None

    async def _receive_byte(self) -> int:
        """Take eight bits from MOSI, one per rising clock edge."""
        value = 0
        for _ in range(8):
            await RisingEdge(self.clock)
            value = (value << 1) | int(self.data_in.value)
        return value

    async def _send_byte(self, value: int) -> None:
        """Put eight bits on MISO, each from the falling edge before its sample."""
        for bit in range(7, -1, -1):
            await FallingEdge(self.clock)
            self.data_out.value = (value >> bit) & 1
        # The last bit is sampled at the next rising edge.
        await RisingEdge(self.clock)

    async def _session(self) -> None:
        """Decode one command and answer it until chip select rises."""
        command = await self._receive_byte()
        self.commands[command] = self.commands.get(command, 0) + 1
        if command == COMMAND_READ_IDENTIFIER:
            for value in IDENTIFIER:
                await self._send_byte(value)
        elif command == COMMAND_ENTER_4BYTE:
            self.four_byte_addressing = True
        elif command == COMMAND_READ_4BYTE:
            address = 0
            for _ in range(4):
                address = (address << 8) | await self._receive_byte()
            start = address
            self.session_read = (start, 0)
            while True:
                await self._send_byte(self.byte_at(address))
                self.bytes_read += 1
                self.session_read = (start, self.session_read[1] + 1)
                address = (address + 1) & 0xFFFFFFFF
        # Anything else (the 0xFF wake-up byte): no answer; MISO stays high.
