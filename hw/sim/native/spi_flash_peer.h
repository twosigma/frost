/*
 *    Copyright 2026 Two Sigma Open Source, LLC
 *
 *    Licensed under the Apache License, Version 2.0 (the "License");
 *    you may not use this file except in compliance with the License.
 *    You may obtain a copy of the License at
 *
 *        http://www.apache.org/licenses/LICENSE-2.0
 *
 *    Unless required by applicable law or agreed to in writing, software
 *    distributed under the License is distributed on an "AS IS" BASIS,
 *    WITHOUT WARRANTIES OR CONDITIONS OF ANY KIND, either express or implied.
 *    See the License for the specific language governing permissions and
 *    limitations under the License.
 */

// Copyright (c) 2026 John Goodacre.
//
// Licensed under the Apache License, Version 2.0 (the "License");
// you may not use this file except in compliance with the License.
// You may obtain a copy of the License at
//
//     http://www.apache.org/licenses/LICENSE-2.0
//
// Unless required by applicable law or agreed to in writing, software
// distributed under the License is distributed on an "AS IS" BASIS,
// WITHOUT WARRANTIES OR CONDITIONS OF ANY KIND, either express or implied.
// See the License for the specific language governing permissions and
// limitations under the License.

// A behavioural SPI NOR flash on the frost top's SPI pins, for frost-native's
// --spi-flash option: the C++ counterpart of
// verif/cocotb_tests/spi_flash_model.py, with the same commands and the same
// wire order, so the boot ROM and the FSBL can load from flash at native speed.
//
// SPI mode 0, most significant bit first: MOSI is sampled on the rising edge
// of SCK and MISO changes on the falling edge. Commands: read identifier
// (0x9F, three bytes), enter four-byte addressing (0xB7, no answer) and read
// with a four-byte address (0x13, data until chip select rises). Anything
// else, and clocks while chip select is high, are ignored; MISO idles high.
// The image is the boot partition fpga/flash/make_flash_image.py writes,
// placed at kFlashBootBase; every other byte reads 0xFF.

#ifndef FROST_NATIVE_SPI_FLASH_PEER_H
#define FROST_NATIVE_SPI_FLASH_PEER_H

#include <cstdint>
#include <cstdio>
#include <utility>
#include <vector>

class SpiFlashPeer
{
  public:
    // sw/lib/include/flash_boot.h, fpga/flash/make_flash_image.py
    static constexpr uint32_t kFlashBootBase = 0x04000000U;

    explicit SpiFlashPeer(std::vector<uint8_t> image) : image_(std::move(image)) {}

    // Call once per clock with the pins as they are after the rising edge;
    // returns the level to drive on MISO.
    uint8_t step(bool cs_n, bool sck, bool mosi)
    {
        if (cs_n) {
            if (in_session_) {
                end_session();
            }
            sck_prev_ = sck;
            return miso_ = 1;
        }
        if (!in_session_) {
            in_session_ = true;
            rising_ = 0;
            falling_in_data_ = 0;
            command_ = 0;
            address_ = 0;
            data_start_ = 0;
        }
        if (sck && !sck_prev_) {
            on_rising(mosi);
        } else if (!sck && sck_prev_) {
            on_falling();
        }
        sck_prev_ = sck;
        return miso_;
    }

    uint64_t bytes_read() const { return total_bytes_; }

  private:
    void on_rising(bool mosi)
    {
        if (rising_ < 8) {
            command_ = static_cast<uint8_t>((command_ << 1) | (mosi ? 1 : 0));
            if (rising_ == 7) {
                if (command_ == 0x9F) {
                    data_start_ = 8;
                } else if (command_ == 0x13) {
                    data_start_ = 40;
                }
            }
        } else if (command_ == 0x13 && rising_ < 40) {
            address_ = (address_ << 1) | (mosi ? 1U : 0U);
        }
        ++rising_;
    }

    void on_falling()
    {
        if (data_start_ == 0 || rising_ < data_start_) {
            return;
        }
        const uint64_t f = falling_in_data_++;
        const uint64_t index = f / 8;
        const unsigned bit = 7U - static_cast<unsigned>(f % 8);
        uint8_t value = 0xFF;
        if (command_ == 0x9F) {
            static constexpr uint8_t kIdentifier[3] = {0x20, 0xBB, 0x21};
            value = index < 3 ? kIdentifier[index] : 0xFF;
        } else {
            value = byte_at(static_cast<uint32_t>(address_ + index));
        }
        miso_ = static_cast<uint8_t>((value >> bit) & 1U);
    }

    void end_session()
    {
        in_session_ = false;
        if (command_ == 0x13 && rising_ >= 40) {
            // Count whole bytes the controller clocked in.
            const uint64_t whole = (rising_ - 40) / 8;
            total_bytes_ += whole;
            std::fprintf(stderr,
                         "[spi-flash] read of %llu bytes from 0x%08X ended\n",
                         static_cast<unsigned long long>(whole),
                         static_cast<unsigned>(address_));
        }
    }

    uint8_t byte_at(uint32_t address) const
    {
        const uint64_t offset = static_cast<uint64_t>(address) - kFlashBootBase;
        if (address >= kFlashBootBase && offset < image_.size()) {
            return image_[offset];
        }
        return 0xFF;
    }

    std::vector<uint8_t> image_;
    bool in_session_ = false;
    bool sck_prev_ = false;
    uint8_t miso_ = 1;
    uint64_t rising_ = 0;
    uint64_t falling_in_data_ = 0;
    uint8_t command_ = 0;
    uint32_t address_ = 0;
    uint64_t data_start_ = 0;
    uint64_t total_bytes_ = 0;
};

#endif // FROST_NATIVE_SPI_FLASH_PEER_H
