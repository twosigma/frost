# Scalar B, pack, byte reversal, crossbar permutations and Zicond.
# Compare every write with a fixed value as well as the other endpoint.
# Keep all producers when replaying a failing assertion.
.noshrink

# Keep the high half distinct from the zero-extended low word.
.4byte 0x812302b7 # lui x5, 0x81230
.assert rd_wdata == 0xffffffff81230000 "lui x5, 0x81230"
.4byte 0x38528293 # addi x5, x5, 0x385
.assert rd_wdata == 0xffffffff81230385 "addi x5, x5, 0x385"
.4byte 0x00100313 # addi x6, x0, 1
.assert rd_wdata == 0x1 "addi x6, x0, 1"
.4byte 0x03f31313 # slli x6, x6, 63
.assert rd_wdata == 0x8000000000000000 "slli x6, x6, 63"
.4byte 0x0062c2b3 # xor x5, x5, x6
.assert rd_wdata == 0x7fffffff81230385 "xor x5, x5, x6"
.4byte 0x01f35393 # srli x7, x6, 31
.assert rd_wdata == 0x100000000 "srli x7, x6, 31"
.4byte 0xfff00413 # addi x8, x0, -1
.assert rd_wdata == 0xffffffffffffffff "addi x8, x0, -1"
.4byte 0x03f38493 # addi x9, x7, 63
.assert rd_wdata == 0x10000003f "addi x9, x7, 63"

# Zba shifts the first operand. The .uw forms discard its upper half before shifting.
.4byte 0x0862853b # add.uw x10, x5, x6
.assert rd_wdata == 0x8000000081230385 "add.uw x10, x5, x6"
.4byte 0x2092a5b3 # sh1add x11, x5, x9
.assert rd_wdata == 0x2460749 "sh1add x11, x5, x9"
.4byte 0x2092a63b # sh1add.uw x12, x5, x9
.assert rd_wdata == 0x202460749 "sh1add.uw x12, x5, x9"
.4byte 0x2092c5b3 # sh2add x11, x5, x9
.assert rd_wdata == 0xffffffff048c0e53 "sh2add x11, x5, x9"
.4byte 0x2092c63b # sh2add.uw x12, x5, x9
.assert rd_wdata == 0x3048c0e53 "sh2add.uw x12, x5, x9"
.4byte 0x2092e5b3 # sh3add x11, x5, x9
.assert rd_wdata == 0xfffffffd09181c67 "sh3add x11, x5, x9"
.4byte 0x2092e63b # sh3add.uw x12, x5, x9
.assert rd_wdata == 0x509181c67 "sh3add.uw x12, x5, x9"
.4byte 0x0a02961b # slli.uw x12, x5, 32
.assert rd_wdata == 0x8123038500000000 "slli.uw x12, x5, 32"

# Zbb counts at zero, signed and unsigned comparisons, extension and rotation.
.4byte 0x4092f533 # andn x10, x5, x9
.assert rd_wdata == 0x7ffffffe81230380 "andn x10, x5, x9"
.4byte 0x4054e5b3 # orn x11, x9, x5
.assert rd_wdata == 0x800000017edcfc7f "orn x11, x9, x5"
.4byte 0x4062c633 # xnor x12, x5, x6
.assert rd_wdata == 0x7edcfc7a "xnor x12, x5, x6"
.4byte 0x60039513 # clz x10, x7
.assert rd_wdata == 0x1f "clz x10, x7"
.4byte 0x6003959b # clzw x11, x7
.assert rd_wdata == 0x20 "clzw x11, x7"
.4byte 0x60131613 # ctz x12, x6
.assert rd_wdata == 0x3f "ctz x12, x6"
.4byte 0x6013969b # ctzw x13, x7
.assert rd_wdata == 0x20 "ctzw x13, x7"
.4byte 0x60229713 # cpop x14, x5
.assert rd_wdata == 0x29 "cpop x14, x5"
.4byte 0x6022979b # cpopw x15, x5
.assert rd_wdata == 0xa "cpopw x15, x5"
.4byte 0x0a536533 # max x10, x6, x5
.assert rd_wdata == 0x7fffffff81230385 "max x10, x6, x5"
.4byte 0x0a537533 # maxu x10, x6, x5
.assert rd_wdata == 0x8000000000000000 "maxu x10, x6, x5"
.4byte 0x0a534533 # min x10, x6, x5
.assert rd_wdata == 0x8000000000000000 "min x10, x6, x5"
.4byte 0x0a535533 # minu x10, x6, x5
.assert rd_wdata == 0x7fffffff81230385 "minu x10, x6, x5"
.4byte 0x60429513 # sext.b x10, x5
.assert rd_wdata == 0xffffffffffffff85 "sext.b x10, x5"
.4byte 0x60551593 # sext.h x11, x10
.assert rd_wdata == 0xffffffffffffff85 "sext.h x11, x10"
.4byte 0x0805c5bb # zext.h x11, x11
.assert rd_wdata == 0xff85 "zext.h x11, x11"
.4byte 0x60929633 # rol x12, x5, x9
.assert rd_wdata == 0xbfffffffc09181c2 "rol x12, x5, x9"
.4byte 0x60965633 # ror x12, x12, x9
.assert rd_wdata == 0x7fffffff81230385 "ror x12, x12, x9"
.4byte 0x63f2d693 # rori x13, x5, 63
.assert rd_wdata == 0xffffffff0246070a "rori x13, x5, 63"
.4byte 0x6092973b # rolw x14, x5, x9
.assert rd_wdata == 0xffffffffc09181c2 "rolw x14, x5, x9"
.4byte 0x6097573b # rorw x14, x14, x9
.assert rd_wdata == 0xffffffff81230385 "rorw x14, x14, x9"
.4byte 0x61f2d79b # roriw x15, x5, 31
.assert rd_wdata == 0x246070b "roriw x15, x5, 31"
.4byte 0x2873d513 # orc.b x10, x7
.assert rd_wdata == 0xff00000000 "orc.b x10, x7"
.4byte 0x6b82d593 # rev8 x11, x5
.assert rd_wdata == 0x85032381ffffff7f "rev8 x11, x5"

# Zbs takes the low six index bits. Forward results through x10.
.4byte 0x48941533 # bclr x10, x8, x9
.assert rd_wdata == 0x7fffffffffffffff "bclr x10, x8, x9"
.4byte 0x4a051513 # bclri x10, x10, 32
.assert rd_wdata == 0x7ffffffeffffffff "bclri x10, x10, 32"
.4byte 0x489355b3 # bext x11, x6, x9
.assert rd_wdata == 0x1 "bext x11, x6, x9"
.4byte 0x49f2d613 # bexti x12, x5, 31
.assert rd_wdata == 0x1 "bexti x12, x5, 31"
.4byte 0x68951533 # binv x10, x10, x9
.assert rd_wdata == 0xfffffffeffffffff "binv x10, x10, x9"
.4byte 0x6a051513 # binvi x10, x10, 32
.assert rd_wdata == 0xffffffffffffffff "binvi x10, x10, 32"
.4byte 0x28901533 # bset x10, x0, x9
.assert rd_wdata == 0x8000000000000000 "bset x10, x0, x9"
.4byte 0x28051513 # bseti x10, x10, 0
.assert rd_wdata == 0x8000000000000001 "bseti x10, x10, 0"

# Pack and reverse each byte, then select elements with in-range and out-of-range indices.
.4byte 0x0854c533 # pack x10, x9, x5
.assert rd_wdata == 0x812303850000003f "pack x10, x9, x5"
.4byte 0x0854f5b3 # packh x11, x9, x5
.assert rd_wdata == 0x853f "packh x11, x9, x5"
.4byte 0x0884c63b # packw x12, x9, x8
.assert rd_wdata == 0xffffffffffff003f "packw x12, x9, x8"
.4byte 0x6872d693 # brev8 x13, x5
.assert rd_wdata == 0xfeffffff81c4c0a1 "brev8 x13, x5"
.4byte 0x2892a733 # xperm4 x14, x5, x9
.assert rd_wdata == 0x5555555855555507 "xperm4 x14, x5, x9"
.4byte 0x2892c7b3 # xperm8 x15, x5, x9
.assert rd_wdata == 0x8585850385858500 "xperm8 x15, x5, x9"

# Zicond aliases both sources. Test bit 32 alone and a forwarded zero.
.4byte 0x0e72d3b3 # czero.eqz x7, x5, x7
.assert rd_wdata == 0x7fffffff81230385 "czero.eqz x7, x5, x7"
.4byte 0x0e63f3b3 # czero.nez x7, x7, x6
.assert rd_wdata == 0x0 "czero.nez x7, x7, x6"
.4byte 0x0e72f3b3 # czero.nez x7, x5, x7
.assert rd_wdata == 0x7fffffff81230385 "czero.nez x7, x5, x7"
.4byte 0x0e03d3b3 # czero.eqz x7, x7, x0
.assert rd_wdata == 0x0 "czero.eqz x7, x7, x0"
.4byte 0x00138393 # addi x7, x7, 1
.assert rd_wdata == 0x1 "addi x7, x7, 1"
.4byte 0x02039393 # slli x7, x7, 32
.assert rd_wdata == 0x100000000 "slli x7, x7, 32"
.4byte 0x0e72f3b3 # czero.nez x7, x5, x7
.assert rd_wdata == 0x0 "czero.nez x7, x5, x7"
.4byte 0x0e72d3b3 # czero.eqz x7, x5, x7
.assert rd_wdata == 0x0 "czero.eqz x7, x5, x7"
.4byte 0x00138513 # addi x10, x7, 1
.assert rd_wdata == 0x1 "addi x10, x7, 1"
