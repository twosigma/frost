# Translated strided, indexed and segment vector loads whose element runs
# reuse the instruction's earlier page translations. Every element and
# segment field is aligned; two-field segments cross the pages. Sv39 maps
# VA pages 0-4 to DDR (page 4 invalid at first), page 5 to NC shadow RAM,
# the page at 0x3f_ffff_f000 and the one at 0xffff_ffc0_0000_0000. A third
# indexed segment's first page replaces the entry its second page reads
# from its copy; an invalid PTE made valid by a store with no fence is
# retried; a store after write permission is removed traps; NC elements
# run uncached; a segment crossing into the noncanonical 0x40_0000_0000
# page-faults there although the table holds the same 27-bit page number.
# Only setup and the permission change contain SFENCE.VMA.
.noshrink
.4byte 0x000800b7  # lui ra, 0x80
.4byte 0x0010809b  # addiw ra, ra, 1
.4byte 0x00c09093  # slli ra, ra, 0xc
.4byte 0x20001137  # lui sp, 0x20001
.4byte 0x8011011b  # addiw sp, sp, -2047
.4byte 0x0020b023  # sd x2, 0(x1)
.4byte 0x000400b7  # lui ra, 0x40
.4byte 0x0010809b  # addiw ra, ra, 1
.4byte 0x00d09093  # slli ra, ra, 0xd
.4byte 0x20001137  # lui sp, 0x20001
.4byte 0xc011011b  # addiw sp, sp, -1023
.4byte 0x0020b023  # sd x2, 0(x1)
.4byte 0x000800b7  # lui ra, 0x80
.4byte 0x0030809b  # addiw ra, ra, 3
.4byte 0x00c09093  # slli ra, ra, 0xc
.4byte 0x20006137  # lui sp, 0x20006
.4byte 0x8c71011b  # addiw sp, sp, -1849
.4byte 0x0020b023  # sd x2, 0(x1)
.4byte 0x000800b7  # lui ra, 0x80
.4byte 0x0030809b  # addiw ra, ra, 3
.4byte 0x00c09093  # slli ra, ra, 0xc
.4byte 0x00808093  # addi ra, ra, 8
.4byte 0x20004137  # lui sp, 0x20004
.4byte 0x0c71011b  # addiw sp, sp, 199
.4byte 0x0020b023  # sd x2, 0(x1)
.4byte 0x000800b7  # lui ra, 0x80
.4byte 0x0030809b  # addiw ra, ra, 3
.4byte 0x00c09093  # slli ra, ra, 0xc
.4byte 0x01008093  # addi ra, ra, 16
.4byte 0x20004137  # lui sp, 0x20004
.4byte 0x4c71011b  # addiw sp, sp, 1223
.4byte 0x0020b023  # sd x2, 0(x1)
.4byte 0x000800b7  # lui ra, 0x80
.4byte 0x0030809b  # addiw ra, ra, 3
.4byte 0x00c09093  # slli ra, ra, 0xc
.4byte 0x01808093  # addi ra, ra, 24
.4byte 0x20005137  # lui sp, 0x20005
.4byte 0x8c71011b  # addiw sp, sp, -1849
.4byte 0x0020b023  # sd x2, 0(x1)
.4byte 0x000800b7  # lui ra, 0x80
.4byte 0x0030809b  # addiw ra, ra, 3
.4byte 0x00c09093  # slli ra, ra, 0xc
.4byte 0x02008093  # addi ra, ra, 32
.4byte 0x00000113  # addi sp, zero, 0
.4byte 0x0020b023  # sd x2, 0(x1)
.4byte 0x000800b7  # lui ra, 0x80
.4byte 0x0030809b  # addiw ra, ra, 3
.4byte 0x00c09093  # slli ra, ra, 0xc
.4byte 0x02808093  # addi ra, ra, 40
.4byte 0x0010011b  # addiw sp, zero, 1
.4byte 0x02111113  # slli sp, sp, 0x21
.4byte 0x00110113  # addi sp, sp, 1
.4byte 0x01c11113  # slli sp, sp, 0x1c
.4byte 0x0c710113  # addi sp, sp, 199
.4byte 0x0020b023  # sd x2, 0(x1)
.4byte 0x000800b7  # lui ra, 0x80
.4byte 0x0010809b  # addiw ra, ra, 1
.4byte 0x00c09093  # slli ra, ra, 0xc
.4byte 0x7f808093  # addi ra, ra, 2040
.4byte 0x20001137  # lui sp, 0x20001
.4byte 0x0011011b  # addiw sp, sp, 1
.4byte 0x0020b023  # sd x2, 0(x1)
.4byte 0x000800b7  # lui ra, 0x80
.4byte 0x0050809b  # addiw ra, ra, 5
.4byte 0x00c09093  # slli ra, ra, 0xc
.4byte 0xff808093  # addi ra, ra, -8
.4byte 0x20001137  # lui sp, 0x20001
.4byte 0x4011011b  # addiw sp, sp, 1025
.4byte 0x0020b023  # sd x2, 0(x1)
.4byte 0x000400b7  # lui ra, 0x40
.4byte 0x0030809b  # addiw ra, ra, 3
.4byte 0x00d09093  # slli ra, ra, 0xd
.4byte 0xff808093  # addi ra, ra, -8
.4byte 0x20005137  # lui sp, 0x20005
.4byte 0x0c71011b  # addiw sp, sp, 199
.4byte 0x0020b023  # sd x2, 0(x1)
.4byte 0x000400b7  # lui ra, 0x40
.4byte 0x0010809b  # addiw ra, ra, 1
.4byte 0x00d09093  # slli ra, ra, 0xd
.4byte 0x80008093  # addi ra, ra, -2048
.4byte 0x20002137  # lui sp, 0x20002
.4byte 0x8011011b  # addiw sp, sp, -2047
.4byte 0x0020b023  # sd x2, 0(x1)
.4byte 0x000400b7  # lui ra, 0x40
.4byte 0x0030809b  # addiw ra, ra, 3
.4byte 0x00d09093  # slli ra, ra, 0xd
.4byte 0x20002137  # lui sp, 0x20002
.4byte 0xc011011b  # addiw sp, sp, -1023
.4byte 0x0020b023  # sd x2, 0(x1)
.4byte 0x000800b7  # lui ra, 0x80
.4byte 0x0070809b  # addiw ra, ra, 7
.4byte 0x00c09093  # slli ra, ra, 0xc
.4byte 0x20005137  # lui sp, 0x20005
.4byte 0x4c71011b  # addiw sp, sp, 1223
.4byte 0x0020b023  # sd x2, 0(x1)
.4byte 0x000080b7  # lui ra, 0x8
.4byte 0x0010809b  # addiw ra, ra, 1
.4byte 0x01009093  # slli ra, ra, 0x10
.4byte 0x10008093  # addi ra, ra, 256
.4byte 0x0001e137  # lui sp, 0x1e
.4byte 0x0a51011b  # addiw sp, sp, 165
.4byte 0x00f11113  # slli sp, sp, 0xf
.4byte 0x82f10113  # addi sp, sp, -2001
.4byte 0x0020a023  # sw x2, 0(x1)
.4byte 0x000080b7  # lui ra, 0x8
.4byte 0x0010809b  # addiw ra, ra, 1
.4byte 0x01009093  # slli ra, ra, 0x10
.4byte 0x10408093  # addi ra, ra, 260
.4byte 0x0007c137  # lui sp, 0x7c
.4byte 0x35b1011b  # addiw sp, sp, 859
.4byte 0x00d11113  # slli sp, sp, 0xd
.4byte 0x60e10113  # addi sp, sp, 1550
.4byte 0x0020a023  # sw x2, 0(x1)
.4byte 0x000080b7  # lui ra, 0x8
.4byte 0x0010809b  # addiw ra, ra, 1
.4byte 0x01009093  # slli ra, ra, 0x10
.4byte 0x10808093  # addi ra, ra, 264
.4byte 0x7c531137  # lui sp, 0x7c531
.4byte 0x8011011b  # addiw sp, sp, -2047
.4byte 0x0020a023  # sw x2, 0(x1)
.4byte 0x000080b7  # lui ra, 0x8
.4byte 0x0010809b  # addiw ra, ra, 1
.4byte 0x01009093  # slli ra, ra, 0x10
.4byte 0x10c08093  # addi ra, ra, 268
.4byte 0x000c7137  # lui sp, 0xc7
.4byte 0x7751011b  # addiw sp, sp, 1909
.4byte 0x00c11113  # slli sp, sp, 0xc
.4byte 0xe7810113  # addi sp, sp, -392
.4byte 0x0020a023  # sw x2, 0(x1)
.4byte 0x000080b7  # lui ra, 0x8
.4byte 0x0010809b  # addiw ra, ra, 1
.4byte 0x01009093  # slli ra, ra, 0x10
.4byte 0x11008093  # addi ra, ra, 272
.4byte 0x00021137  # lui sp, 0x21
.4byte 0x3b11011b  # addiw sp, sp, 945
.4byte 0x00e11113  # slli sp, sp, 0xe
.4byte 0x92310113  # addi sp, sp, -1757
.4byte 0x0020a023  # sw x2, 0(x1)
.4byte 0x000080b7  # lui ra, 0x8
.4byte 0x0010809b  # addiw ra, ra, 1
.4byte 0x01009093  # slli ra, ra, 0x10
.4byte 0x11408093  # addi ra, ra, 276
.4byte 0x00037137  # lui sp, 0x37
.4byte 0x8b71011b  # addiw sp, sp, -1865
.4byte 0x00e11113  # slli sp, sp, 0xe
.4byte 0x5f210113  # addi sp, sp, 1522
.4byte 0x0020a023  # sw x2, 0(x1)
.4byte 0x000080b7  # lui ra, 0x8
.4byte 0x0010809b  # addiw ra, ra, 1
.4byte 0x01009093  # slli ra, ra, 0x10
.4byte 0x11808093  # addi ra, ra, 280
.4byte 0x5c6cb137  # lui sp, 0x5c6cb
.4byte 0x4151011b  # addiw sp, sp, 1045
.4byte 0x0020a023  # sw x2, 0(x1)
.4byte 0x000080b7  # lui ra, 0x8
.4byte 0x0010809b  # addiw ra, ra, 1
.4byte 0x01009093  # slli ra, ra, 0x10
.4byte 0x11c08093  # addi ra, ra, 284
.4byte 0x3d6f9137  # lui sp, 0x3d6f9
.4byte 0xafc1011b  # addiw sp, sp, -1284
.4byte 0x0020a023  # sw x2, 0(x1)
.4byte 0x000800b7  # lui ra, 0x80
.4byte 0x0110809b  # addiw ra, ra, 17
.4byte 0x00c09093  # slli ra, ra, 0xc
.4byte 0xffc08093  # addi ra, ra, -4
.4byte 0x07ac9137  # lui sp, 0x7ac9
.4byte 0x5571011b  # addiw sp, sp, 1367
.4byte 0x0020a023  # sw x2, 0(x1)
.4byte 0x000800b7  # lui ra, 0x80
.4byte 0x0110809b  # addiw ra, ra, 17
.4byte 0x00c09093  # slli ra, ra, 0xc
.4byte 0x70dbc137  # lui sp, 0x70dbc
.4byte 0x0161011b  # addiw sp, sp, 22
.4byte 0x0020a023  # sw x2, 0(x1)
.4byte 0x000800b7  # lui ra, 0x80
.4byte 0x0110809b  # addiw ra, ra, 17
.4byte 0x00c09093  # slli ra, ra, 0xc
.4byte 0x7fc08093  # addi ra, ra, 2044
.4byte 0x000a4137  # lui sp, 0xa4
.4byte 0x6c91011b  # addiw sp, sp, 1737
.4byte 0x00c11113  # slli sp, sp, 0xc
.4byte 0xd6910113  # addi sp, sp, -663
.4byte 0x0020a023  # sw x2, 0(x1)
.4byte 0x000400b7  # lui ra, 0x40
.4byte 0x0090809b  # addiw ra, ra, 9
.4byte 0x00d09093  # slli ra, ra, 0xd
.4byte 0x80008093  # addi ra, ra, -2048
.4byte 0x000f4137  # lui sp, 0xf4
.4byte 0x1091011b  # addiw sp, sp, 265
.4byte 0x00c11113  # slli sp, sp, 0xc
.4byte 0xbc010113  # addi sp, sp, -1088
.4byte 0x0020a023  # sw x2, 0(x1)
.4byte 0x000400b7  # lui ra, 0x40
.4byte 0x0090809b  # addiw ra, ra, 9
.4byte 0x00d09093  # slli ra, ra, 0xd
.4byte 0xffc08093  # addi ra, ra, -4
.4byte 0x1d9a0137  # lui sp, 0x1d9a0
.4byte 0x0cb1011b  # addiw sp, sp, 203
.4byte 0x0020a023  # sw x2, 0(x1)
.4byte 0x000400b7  # lui ra, 0x40
.4byte 0x0090809b  # addiw ra, ra, 9
.4byte 0x00d09093  # slli ra, ra, 0xd
.4byte 0x0002f137  # lui sp, 0x2f
.4byte 0x1b31011b  # addiw sp, sp, 435
.4byte 0x00e11113  # slli sp, sp, 0xe
.4byte 0x87a10113  # addi sp, sp, -1926
.4byte 0x0020a023  # sw x2, 0(x1)
.4byte 0x000400b7  # lui ra, 0x40
.4byte 0x0090809b  # addiw ra, ra, 9
.4byte 0x00d09093  # slli ra, ra, 0xd
.4byte 0x7fc08093  # addi ra, ra, 2044
.4byte 0x00062137  # lui sp, 0x62
.4byte 0x4011011b  # addiw sp, sp, 1025
.4byte 0x00d11113  # slli sp, sp, 0xd
.4byte 0x7fd10113  # addi sp, sp, 2045
.4byte 0x0020a023  # sw x2, 0(x1)
.4byte 0x000800b7  # lui ra, 0x80
.4byte 0x0130809b  # addiw ra, ra, 19
.4byte 0x00c09093  # slli ra, ra, 0xc
.4byte 0x80008093  # addi ra, ra, -2048
.4byte 0x11ba5137  # lui sp, 0x11ba5
.4byte 0x4c41011b  # addiw sp, sp, 1220
.4byte 0x0020a023  # sw x2, 0(x1)
.4byte 0x000080b7  # lui ra, 0x8
.4byte 0x0010809b  # addiw ra, ra, 1
.4byte 0x01009093  # slli ra, ra, 0x10
.4byte 0x20008093  # addi ra, ra, 512
.4byte 0x112e3137  # lui sp, 0x112e3
.4byte 0xf7f1011b  # addiw sp, sp, -129
.4byte 0x0020a023  # sw x2, 0(x1)
.4byte 0x000800b7  # lui ra, 0x80
.4byte 0x0110809b  # addiw ra, ra, 17
.4byte 0x00c09093  # slli ra, ra, 0xc
.4byte 0x20408093  # addi ra, ra, 516
.4byte 0x000ba137  # lui sp, 0xba
.4byte 0x6a51011b  # addiw sp, sp, 1701
.4byte 0x00c11113  # slli sp, sp, 0xc
.4byte 0x31e10113  # addi sp, sp, 798
.4byte 0x0020a023  # sw x2, 0(x1)
.4byte 0x000080b7  # lui ra, 0x8
.4byte 0x0010809b  # addiw ra, ra, 1
.4byte 0x01009093  # slli ra, ra, 0x10
.4byte 0x20808093  # addi ra, ra, 520
.4byte 0x0008a137  # lui sp, 0x8a
.4byte 0x9a51011b  # addiw sp, sp, -1627
.4byte 0x00c11113  # slli sp, sp, 0xc
.4byte 0x7d110113  # addi sp, sp, 2001
.4byte 0x0020a023  # sw x2, 0(x1)
.4byte 0x000800b7  # lui ra, 0x80
.4byte 0x0110809b  # addiw ra, ra, 17
.4byte 0x00c09093  # slli ra, ra, 0xc
.4byte 0x20c08093  # addi ra, ra, 524
.4byte 0x74493137  # lui sp, 0x74493
.4byte 0xa081011b  # addiw sp, sp, -1528
.4byte 0x0020a023  # sw x2, 0(x1)
.4byte 0x000080b7  # lui ra, 0x8
.4byte 0x0010809b  # addiw ra, ra, 1
.4byte 0x01009093  # slli ra, ra, 0x10
.4byte 0x30008093  # addi ra, ra, 768
.4byte 0x000ee137  # lui sp, 0xee
.4byte 0x4a11011b  # addiw sp, sp, 1185
.4byte 0x00c11113  # slli sp, sp, 0xc
.4byte 0x57310113  # addi sp, sp, 1395
.4byte 0x0020a023  # sw x2, 0(x1)
.4byte 0x000080b7  # lui ra, 0x8
.4byte 0x0010809b  # addiw ra, ra, 1
.4byte 0x01009093  # slli ra, ra, 0x10
.4byte 0x30408093  # addi ra, ra, 772
.4byte 0x00085137  # lui sp, 0x85
.4byte 0xd471011b  # addiw sp, sp, -697
.4byte 0x00c11113  # slli sp, sp, 0xc
.4byte 0x40210113  # addi sp, sp, 1026
.4byte 0x0020a023  # sw x2, 0(x1)
.4byte 0x000080b7  # lui ra, 0x8
.4byte 0x0010809b  # addiw ra, ra, 1
.4byte 0x01009093  # slli ra, ra, 0x10
.4byte 0x30808093  # addi ra, ra, 776
.4byte 0x1c873137  # lui sp, 0x1c873
.4byte 0x0e51011b  # addiw sp, sp, 229
.4byte 0x0020a023  # sw x2, 0(x1)
.4byte 0x000080b7  # lui ra, 0x8
.4byte 0x0010809b  # addiw ra, ra, 1
.4byte 0x01009093  # slli ra, ra, 0x10
.4byte 0x30c08093  # addi ra, ra, 780
.4byte 0x44999137  # lui sp, 0x44999
.4byte 0xf8c1011b  # addiw sp, sp, -116
.4byte 0x0020a023  # sw x2, 0(x1)
.4byte 0x000080b7  # lui ra, 0x8
.4byte 0x0010809b  # addiw ra, ra, 1
.4byte 0x01009093  # slli ra, ra, 0x10
.4byte 0x31008093  # addi ra, ra, 784
.4byte 0x00075137  # lui sp, 0x75
.4byte 0xb4f1011b  # addiw sp, sp, -1201
.4byte 0x00d11113  # slli sp, sp, 0xd
.4byte 0x6a710113  # addi sp, sp, 1703
.4byte 0x0020a023  # sw x2, 0(x1)
.4byte 0x000080b7  # lui ra, 0x8
.4byte 0x0010809b  # addiw ra, ra, 1
.4byte 0x01009093  # slli ra, ra, 0x10
.4byte 0x31408093  # addi ra, ra, 788
.4byte 0x0003f137  # lui sp, 0x3f
.4byte 0xd151011b  # addiw sp, sp, -747
.4byte 0x00e11113  # slli sp, sp, 0xe
.4byte 0xf2610113  # addi sp, sp, -218
.4byte 0x0020a023  # sw x2, 0(x1)
.4byte 0x000080b7  # lui ra, 0x8
.4byte 0x0010809b  # addiw ra, ra, 1
.4byte 0x01009093  # slli ra, ra, 0x10
.4byte 0x31808093  # addi ra, ra, 792
.4byte 0x5e400137  # lui sp, 0x5e400
.4byte 0x7391011b  # addiw sp, sp, 1849
.4byte 0x0020a023  # sw x2, 0(x1)
.4byte 0x000080b7  # lui ra, 0x8
.4byte 0x0010809b  # addiw ra, ra, 1
.4byte 0x01009093  # slli ra, ra, 0x10
.4byte 0x31c08093  # addi ra, ra, 796
.4byte 0x000be137  # lui sp, 0xbe
.4byte 0x4c51011b  # addiw sp, sp, 1221
.4byte 0x00c11113  # slli sp, sp, 0xc
.4byte 0x95010113  # addi sp, sp, -1712
.4byte 0x0020a023  # sw x2, 0(x1)
.4byte 0x000800b7  # lui ra, 0x80
.4byte 0x0110809b  # addiw ra, ra, 17
.4byte 0x00c09093  # slli ra, ra, 0xc
.4byte 0xffc08093  # addi ra, ra, -4
.4byte 0x00086137  # lui sp, 0x86
.4byte 0x1911011b  # addiw sp, sp, 401
.4byte 0x00c11113  # slli sp, sp, 0xc
.4byte 0x71b10113  # addi sp, sp, 1819
.4byte 0x0020a023  # sw x2, 0(x1)
.4byte 0x000800b7  # lui ra, 0x80
.4byte 0x0110809b  # addiw ra, ra, 17
.4byte 0x00c09093  # slli ra, ra, 0xc
.4byte 0x5a552137  # lui sp, 0x5a552
.4byte 0x88a1011b  # addiw sp, sp, -1910
.4byte 0x0020a023  # sw x2, 0(x1)
.4byte 0x000800b7  # lui ra, 0x80
.4byte 0x0110809b  # addiw ra, ra, 17
.4byte 0x00c09093  # slli ra, ra, 0xc
.4byte 0x01008093  # addi ra, ra, 16
.4byte 0x357f7137  # lui sp, 0x357f7
.4byte 0xecd1011b  # addiw sp, sp, -307
.4byte 0x0020a023  # sw x2, 0(x1)
.4byte 0x000800b7  # lui ra, 0x80
.4byte 0x0110809b  # addiw ra, ra, 17
.4byte 0x00c09093  # slli ra, ra, 0xc
.4byte 0x01408093  # addi ra, ra, 20
.4byte 0x2fca6137  # lui sp, 0x2fca6
.4byte 0xb541011b  # addiw sp, sp, -1196
.4byte 0x0020a023  # sw x2, 0(x1)
.4byte 0x000800b7  # lui ra, 0x80
.4byte 0x0170809b  # addiw ra, ra, 23
.4byte 0x00c09093  # slli ra, ra, 0xc
.4byte 0xffc08093  # addi ra, ra, -4
.4byte 0x30a66137  # lui sp, 0x30a66
.4byte 0xacf1011b  # addiw sp, sp, -1329
.4byte 0x0020a023  # sw x2, 0(x1)
.4byte 0x000080b7  # lui ra, 0x8
.4byte 0x0010809b  # addiw ra, ra, 1
.4byte 0x01009093  # slli ra, ra, 0x10
.4byte 0x653ea137  # lui sp, 0x653ea
.4byte 0x42e1011b  # addiw sp, sp, 1070
.4byte 0x0020a023  # sw x2, 0(x1)
.4byte 0x000800b7  # lui ra, 0x80
.4byte 0x0110809b  # addiw ra, ra, 17
.4byte 0x00c09093  # slli ra, ra, 0xc
.4byte 0xff008093  # addi ra, ra, -16
.4byte 0x00028137  # lui sp, 0x28
.4byte 0x6551011b  # addiw sp, sp, 1621
.4byte 0x00e11113  # slli sp, sp, 0xe
.4byte 0xba110113  # addi sp, sp, -1119
.4byte 0x0020a023  # sw x2, 0(x1)
.4byte 0x000800b7  # lui ra, 0x80
.4byte 0x0110809b  # addiw ra, ra, 17
.4byte 0x00c09093  # slli ra, ra, 0xc
.4byte 0xff408093  # addi ra, ra, -12
.4byte 0x76891137  # lui sp, 0x76891
.4byte 0x9981011b  # addiw sp, sp, -1640
.4byte 0x0020a023  # sw x2, 0(x1)
.4byte 0x000800b7  # lui ra, 0x80
.4byte 0x0130809b  # addiw ra, ra, 19
.4byte 0x00c09093  # slli ra, ra, 0xc
.4byte 0xff008093  # addi ra, ra, -16
.4byte 0x3f17a137  # lui sp, 0x3f17a
.4byte 0x5c31011b  # addiw sp, sp, 1475
.4byte 0x0020a023  # sw x2, 0(x1)
.4byte 0x000200b7  # lui ra, 0x20
.4byte 0x0050809b  # addiw ra, ra, 5
.4byte 0x00e09093  # slli ra, ra, 0xe
.4byte 0xff008093  # addi ra, ra, -16
.4byte 0x05c2c137  # lui sp, 0x5c2c
.4byte 0x6121011b  # addiw sp, sp, 1554
.4byte 0x0020a023  # sw x2, 0(x1)
.4byte 0x000080b7  # lui ra, 0x8
.4byte 0x0010809b  # addiw ra, ra, 1
.4byte 0x01009093  # slli ra, ra, 0x10
.4byte 0x40008093  # addi ra, ra, 1024
.4byte 0x00015137  # lui sp, 0x15
.4byte 0xcf51011b  # addiw sp, sp, -779
.4byte 0x00f11113  # slli sp, sp, 0xf
.4byte 0x1b510113  # addi sp, sp, 437
.4byte 0x0020a023  # sw x2, 0(x1)
.4byte 0x400000b7  # lui ra, 0x40000
.4byte 0x0040809b  # addiw ra, ra, 4
.4byte 0x7b8de137  # lui sp, 0x7b8de
.4byte 0x81c1011b  # addiw sp, sp, -2020
.4byte 0x0020a023  # sw x2, 0(x1)
.4byte 0x000080b7  # lui ra, 0x8
.4byte 0x0010809b  # addiw ra, ra, 1
.4byte 0x01009093  # slli ra, ra, 0x10
.4byte 0x40808093  # addi ra, ra, 1032
.4byte 0x0008d137  # lui sp, 0x8d
.4byte 0x5e31011b  # addiw sp, sp, 1507
.4byte 0x00c11113  # slli sp, sp, 0xc
.4byte 0xbf710113  # addi sp, sp, -1033
.4byte 0x0020a023  # sw x2, 0(x1)
.4byte 0x400000b7  # lui ra, 0x40000
.4byte 0x00c0809b  # addiw ra, ra, 12
.4byte 0x00043137  # lui sp, 0x43
.4byte 0x2651011b  # addiw sp, sp, 613
.4byte 0x00d11113  # slli sp, sp, 0xd
.4byte 0x23610113  # addi sp, sp, 566
.4byte 0x0020a023  # sw x2, 0(x1)
.4byte 0x000800b7  # lui ra, 0x80
.4byte 0x0150809b  # addiw ra, ra, 21
.4byte 0x00c09093  # slli ra, ra, 0xc
.4byte 0x01008093  # addi ra, ra, 16
.4byte 0x66259137  # lui sp, 0x66259
.4byte 0x5091011b  # addiw sp, sp, 1289
.4byte 0x0020a023  # sw x2, 0(x1)
.4byte 0x000800b7  # lui ra, 0x80
.4byte 0x0150809b  # addiw ra, ra, 21
.4byte 0x00c09093  # slli ra, ra, 0xc
.4byte 0x01408093  # addi ra, ra, 20
.4byte 0x74329137  # lui sp, 0x74329
.4byte 0xae01011b  # addiw sp, sp, -1312
.4byte 0x0020a023  # sw x2, 0(x1)
.4byte 0x000800b7  # lui ra, 0x80
.4byte 0x0150809b  # addiw ra, ra, 21
.4byte 0x00c09093  # slli ra, ra, 0xc
.4byte 0xff808093  # addi ra, ra, -8
.4byte 0x28ca6137  # lui sp, 0x28ca6
.4byte 0x16b1011b  # addiw sp, sp, 363
.4byte 0x0020a023  # sw x2, 0(x1)
.4byte 0x000800b7  # lui ra, 0x80
.4byte 0x0150809b  # addiw ra, ra, 21
.4byte 0x00c09093  # slli ra, ra, 0xc
.4byte 0xffc08093  # addi ra, ra, -4
.4byte 0x00065137  # lui sp, 0x65
.4byte 0x2ad1011b  # addiw sp, sp, 685
.4byte 0x00d11113  # slli sp, sp, 0xd
.4byte 0xc9a10113  # addi sp, sp, -870
.4byte 0x0020a023  # sw x2, 0(x1)
.4byte 0x000800b7  # lui ra, 0x80
.4byte 0x0110809b  # addiw ra, ra, 17
.4byte 0x00c09093  # slli ra, ra, 0xc
.4byte 0xe0008093  # addi ra, ra, -512
.4byte 0x00002137  # lui sp, 0x2
.4byte 0xffc1011b  # addiw sp, sp, -4
.4byte 0x0020a023  # sw x2, 0(x1)
.4byte 0x000800b7  # lui ra, 0x80
.4byte 0x0110809b  # addiw ra, ra, 17
.4byte 0x00c09093  # slli ra, ra, 0xc
.4byte 0xe0408093  # addi ra, ra, -508
.4byte 0x00002137  # lui sp, 0x2
.4byte 0x0101011b  # addiw sp, sp, 16
.4byte 0x0020a023  # sw x2, 0(x1)
.4byte 0x000800b7  # lui ra, 0x80
.4byte 0x0110809b  # addiw ra, ra, 17
.4byte 0x00c09093  # slli ra, ra, 0xc
.4byte 0xe0808093  # addi ra, ra, -504
.4byte 0x00001137  # lui sp, 0x1
.4byte 0xffc1011b  # addiw sp, sp, -4
.4byte 0x0020a023  # sw x2, 0(x1)
.4byte 0x000800b7  # lui ra, 0x80
.4byte 0x0110809b  # addiw ra, ra, 17
.4byte 0x00c09093  # slli ra, ra, 0xc
.4byte 0xe0c08093  # addi ra, ra, -500
.4byte 0x00002137  # lui sp, 0x2
.4byte 0xff01011b  # addiw sp, sp, -16
.4byte 0x0020a023  # sw x2, 0(x1)
.4byte 0x000800b7  # lui ra, 0x80
.4byte 0x0110809b  # addiw ra, ra, 17
.4byte 0x00c09093  # slli ra, ra, 0xc
.4byte 0xe1008093  # addi ra, ra, -496
.4byte 0x20000113  # addi sp, zero, 512
.4byte 0x0020a023  # sw x2, 0(x1)
.4byte 0x000800b7  # lui ra, 0x80
.4byte 0x0110809b  # addiw ra, ra, 17
.4byte 0x00c09093  # slli ra, ra, 0xc
.4byte 0xe1408093  # addi ra, ra, -492
.4byte 0x00001137  # lui sp, 0x1
.4byte 0x2041011b  # addiw sp, sp, 516
.4byte 0x0020a023  # sw x2, 0(x1)
.4byte 0x000800b7  # lui ra, 0x80
.4byte 0x0110809b  # addiw ra, ra, 17
.4byte 0x00c09093  # slli ra, ra, 0xc
.4byte 0xe1808093  # addi ra, ra, -488
.4byte 0x20800113  # addi sp, zero, 520
.4byte 0x0020a023  # sw x2, 0(x1)
.4byte 0x000800b7  # lui ra, 0x80
.4byte 0x0110809b  # addiw ra, ra, 17
.4byte 0x00c09093  # slli ra, ra, 0xc
.4byte 0xe1c08093  # addi ra, ra, -484
.4byte 0x00001137  # lui sp, 0x1
.4byte 0x20c1011b  # addiw sp, sp, 524
.4byte 0x0020a023  # sw x2, 0(x1)
.4byte 0x000800b7  # lui ra, 0x80
.4byte 0x0110809b  # addiw ra, ra, 17
.4byte 0x00c09093  # slli ra, ra, 0xc
.4byte 0xe2008093  # addi ra, ra, -480
.4byte 0x00001137  # lui sp, 0x1
.4byte 0x4001011b  # addiw sp, sp, 1024
.4byte 0x0020a023  # sw x2, 0(x1)
.4byte 0x000800b7  # lui ra, 0x80
.4byte 0x0110809b  # addiw ra, ra, 17
.4byte 0x00c09093  # slli ra, ra, 0xc
.4byte 0xe2408093  # addi ra, ra, -476
.4byte 0x00005137  # lui sp, 0x5
.4byte 0x0041011b  # addiw sp, sp, 4
.4byte 0x0020a023  # sw x2, 0(x1)
.4byte 0x000800b7  # lui ra, 0x80
.4byte 0x0110809b  # addiw ra, ra, 17
.4byte 0x00c09093  # slli ra, ra, 0xc
.4byte 0xe2808093  # addi ra, ra, -472
.4byte 0x00001137  # lui sp, 0x1
.4byte 0x4081011b  # addiw sp, sp, 1032
.4byte 0x0020a023  # sw x2, 0(x1)
.4byte 0x000800b7  # lui ra, 0x80
.4byte 0x0110809b  # addiw ra, ra, 17
.4byte 0x00c09093  # slli ra, ra, 0xc
.4byte 0xe2c08093  # addi ra, ra, -468
.4byte 0x00005137  # lui sp, 0x5
.4byte 0x00c1011b  # addiw sp, sp, 12
.4byte 0x0020a023  # sw x2, 0(x1)
.4byte 0x000800b7  # lui ra, 0x80
.4byte 0x0110809b  # addiw ra, ra, 17
.4byte 0x00c09093  # slli ra, ra, 0xc
.4byte 0xe5008093  # addi ra, ra, -432
.4byte 0xfff0011b  # addiw sp, zero, -1
.4byte 0x02611113  # slli sp, sp, 0x26
.4byte 0x01010113  # addi sp, sp, 16
.4byte 0x0020b023  # sd x2, 0(x1)
.4byte 0x000800b7  # lui ra, 0x80
.4byte 0x0110809b  # addiw ra, ra, 17
.4byte 0x00c09093  # slli ra, ra, 0xc
.4byte 0xe5808093  # addi ra, ra, -424
.4byte 0x0010011b  # addiw sp, zero, 1
.4byte 0x02611113  # slli sp, sp, 0x26
.4byte 0x01010113  # addi sp, sp, 16
.4byte 0x0020b023  # sd x2, 0(x1)
.4byte 0x00100113  # addi x2, x0, 1
.4byte 0x03e11113  # slli x2, x2, 62
.4byte 0x30a11073  # csrw 0x30a, x2
.4byte 0xfff0011b  # addiw sp, zero, -1
.4byte 0x02c11113  # slli sp, sp, 0x2c
.4byte 0x00110113  # addi sp, sp, 1
.4byte 0x01311113  # slli sp, sp, 0x13
.4byte 0x00110113  # addi sp, sp, 1
.4byte 0x18011073  # csrw 0x180, x2
.4byte 0x12000073  # sfence.vma
.4byte 0x00021137  # lui x2, 0x21
.4byte 0xe0010113  # addi x2, x2, -512
.4byte 0x30012073  # csrs 0x300, x2
.4byte 0xc1027657  # vsetivli a2, 4, e32, m1, tu, mu
.assert rd_addr == 12 "e32 m1 vl 4 writes x12"
.assert rd_wdata == 0x4 "e32 m1 vl 4"
# One page, stride 8.
.4byte 0x000014b7  # lui s1, 0x1
.4byte 0x10048493  # addi s1, s1, 256
.4byte 0x00800293  # addi t0, x0, 8
.4byte 0x0a54e407  # vlse32.v v8, (s1), t0
.assert trap == 0 "one-page vlse32 retires"
.4byte 0x42802557  # vmv.x.s a0, v8
.assert trap == 0 "one-page vlse32 lane 0 retires"
.assert rd_addr == 10 "one-page vlse32 lane 0 writes x10"
.assert rd_wdata == 0xfffffffff052782f "one-page vlse32 lane 0"
.4byte 0x3e80bc57  # vslidedown.vi v24, v8, 1
.assert trap == 0 "one-page vlse32 slide 1 retires"
.4byte 0x43802557  # vmv.x.s a0, v24
.assert trap == 0 "one-page vlse32 lane 1 retires"
.assert rd_addr == 10 "one-page vlse32 lane 1 writes x10"
.assert rd_wdata == 0x7c530801 "one-page vlse32 lane 1"
.4byte 0x3e813c57  # vslidedown.vi v24, v8, 2
.assert trap == 0 "one-page vlse32 slide 2 retires"
.4byte 0x43802557  # vmv.x.s a0, v24
.assert trap == 0 "one-page vlse32 lane 2 retires"
.assert rd_addr == 10 "one-page vlse32 lane 2 writes x10"
.assert rd_wdata == 0xffffffff84ec3923 "one-page vlse32 lane 2"
.4byte 0x3e81bc57  # vslidedown.vi v24, v8, 3
.assert trap == 0 "one-page vlse32 slide 3 retires"
.4byte 0x43802557  # vmv.x.s a0, v24
.assert trap == 0 "one-page vlse32 lane 3 retires"
.assert rd_addr == 10 "one-page vlse32 lane 3 writes x10"
.assert rd_wdata == 0x5c6cb415 "one-page vlse32 lane 3"
# Two-field segments cross pages 1/2 and 2/3 and share page 2.
.4byte 0x000024b7  # lui s1, 0x2
.4byte 0xffc48493  # addi s1, s1, -4
.4byte 0x000012b7  # lui t0, 0x1
.4byte 0x80028293  # addi t0, t0, -2048
.4byte 0x2a54ea07  # vlsseg2e32.v v20, (s1), t0
.assert trap == 0 "page-crossing vlsseg2e32 retires"
.4byte 0x43402557  # vmv.x.s a0, v20
.assert trap == 0 "page-crossing vlsseg2e32 field 0 lane 0 retires"
.assert rd_addr == 10 "page-crossing vlsseg2e32 field 0 lane 0 writes x10"
.assert rd_wdata == 0xffffffff8619171b "page-crossing vlsseg2e32 field 0 lane 0"
.4byte 0x3f40bc57  # vslidedown.vi v24, v20, 1
.assert trap == 0 "page-crossing vlsseg2e32 field 0 slide 1 retires"
.4byte 0x43802557  # vmv.x.s a0, v24
.assert trap == 0 "page-crossing vlsseg2e32 field 0 lane 1 retires"
.assert rd_addr == 10 "page-crossing vlsseg2e32 field 0 lane 1 writes x10"
.assert rd_wdata == 0xffffffffa46c8d69 "page-crossing vlsseg2e32 field 0 lane 1"
.4byte 0x3f413c57  # vslidedown.vi v24, v20, 2
.assert trap == 0 "page-crossing vlsseg2e32 field 0 slide 2 retires"
.4byte 0x43802557  # vmv.x.s a0, v24
.assert trap == 0 "page-crossing vlsseg2e32 field 0 lane 2 retires"
.assert rd_addr == 10 "page-crossing vlsseg2e32 field 0 lane 2 writes x10"
.assert rd_wdata == 0x1d9a00cb "page-crossing vlsseg2e32 field 0 lane 2"
.4byte 0x3f41bc57  # vslidedown.vi v24, v20, 3
.assert trap == 0 "page-crossing vlsseg2e32 field 0 slide 3 retires"
.4byte 0x43802557  # vmv.x.s a0, v24
.assert trap == 0 "page-crossing vlsseg2e32 field 0 lane 3 retires"
.assert rd_addr == 10 "page-crossing vlsseg2e32 field 0 lane 3 writes x10"
.assert rd_wdata == 0xffffffffc48027fd "page-crossing vlsseg2e32 field 0 lane 3"
.4byte 0x43502557  # vmv.x.s a0, v21
.assert trap == 0 "page-crossing vlsseg2e32 field 1 lane 0 retires"
.assert rd_addr == 10 "page-crossing vlsseg2e32 field 1 lane 0 writes x10"
.assert rd_wdata == 0x5a55188a "page-crossing vlsseg2e32 field 1 lane 0"
.4byte 0x3f50bc57  # vslidedown.vi v24, v21, 1
.assert trap == 0 "page-crossing vlsseg2e32 field 1 slide 1 retires"
.4byte 0x43802557  # vmv.x.s a0, v24
.assert trap == 0 "page-crossing vlsseg2e32 field 1 lane 1 retires"
.assert rd_addr == 10 "page-crossing vlsseg2e32 field 1 lane 1 writes x10"
.assert rd_wdata == 0xfffffffff4108bc0 "page-crossing vlsseg2e32 field 1 lane 1"
.4byte 0x3f513c57  # vslidedown.vi v24, v21, 2
.assert trap == 0 "page-crossing vlsseg2e32 field 1 slide 2 retires"
.4byte 0x43802557  # vmv.x.s a0, v24
.assert trap == 0 "page-crossing vlsseg2e32 field 1 lane 2 retires"
.assert rd_addr == 10 "page-crossing vlsseg2e32 field 1 lane 2 writes x10"
.assert rd_wdata == 0xffffffffbc6cb87a "page-crossing vlsseg2e32 field 1 lane 2"
.4byte 0x3f51bc57  # vslidedown.vi v24, v21, 3
.assert trap == 0 "page-crossing vlsseg2e32 field 1 slide 3 retires"
.4byte 0x43802557  # vmv.x.s a0, v24
.assert trap == 0 "page-crossing vlsseg2e32 field 1 lane 3 retires"
.assert rd_addr == 10 "page-crossing vlsseg2e32 field 1 lane 3 writes x10"
.assert rd_wdata == 0x11ba54c4 "page-crossing vlsseg2e32 field 1 lane 3"
# Indexed, pages 1 and 2 alternating.
.4byte 0x00002937  # lui s2, 0x2
.4byte 0xe1090913  # addi s2, s2, -496
.4byte 0x02096807  # vle32.v v16, (s2)
.assert trap == 0 "index table load retires"
.4byte 0x000014b7  # lui s1, 0x1
.4byte 0x0704e507  # vluxei32.v v10, (s1), v16
.assert trap == 0 "two-page vluxei32 retires"
.4byte 0x42a02557  # vmv.x.s a0, v10
.assert trap == 0 "two-page vluxei32 lane 0 retires"
.assert rd_addr == 10 "two-page vluxei32 lane 0 writes x10"
.assert rd_wdata == 0x112e2f7f "two-page vluxei32 lane 0"
.4byte 0x3ea0bc57  # vslidedown.vi v24, v10, 1
.assert trap == 0 "two-page vluxei32 slide 1 retires"
.4byte 0x43802557  # vmv.x.s a0, v24
.assert trap == 0 "two-page vluxei32 lane 1 retires"
.assert rd_addr == 10 "two-page vluxei32 lane 1 writes x10"
.assert rd_wdata == 0xffffffffba6a531e "two-page vluxei32 lane 1"
.4byte 0x3ea13c57  # vslidedown.vi v24, v10, 2
.assert trap == 0 "two-page vluxei32 slide 2 retires"
.4byte 0x43802557  # vmv.x.s a0, v24
.assert trap == 0 "two-page vluxei32 lane 2 retires"
.assert rd_addr == 10 "two-page vluxei32 lane 2 writes x10"
.assert rd_wdata == 0xffffffff899a57d1 "two-page vluxei32 lane 2"
.4byte 0x3ea1bc57  # vslidedown.vi v24, v10, 3
.assert trap == 0 "two-page vluxei32 slide 3 retires"
.4byte 0x43802557  # vmv.x.s a0, v24
.assert trap == 0 "two-page vluxei32 lane 3 retires"
.assert rd_addr == 10 "two-page vluxei32 lane 3 writes x10"
.assert rd_wdata == 0x74492a08 "two-page vluxei32 lane 3"
# Two-field segments on one page.
.4byte 0x000014b7  # lui s1, 0x1
.4byte 0x30048493  # addi s1, s1, 768
.4byte 0x2204e607  # vlseg2e32.v v12, (s1)
.assert trap == 0 "vlseg2e32 retires"
.4byte 0x42c02557  # vmv.x.s a0, v12
.assert trap == 0 "vlseg2e32 field 0 lane 0 retires"
.assert rd_addr == 10 "vlseg2e32 field 0 lane 0 writes x10"
.assert rd_wdata == 0xffffffffee4a1573 "vlseg2e32 field 0 lane 0"
.4byte 0x3ec0bc57  # vslidedown.vi v24, v12, 1
.assert trap == 0 "vlseg2e32 field 0 slide 1 retires"
.4byte 0x43802557  # vmv.x.s a0, v24
.assert trap == 0 "vlseg2e32 field 0 lane 1 retires"
.assert rd_addr == 10 "vlseg2e32 field 0 lane 1 writes x10"
.assert rd_wdata == 0x1c8730e5 "vlseg2e32 field 0 lane 1"
.4byte 0x3ec13c57  # vslidedown.vi v24, v12, 2
.assert trap == 0 "vlseg2e32 field 0 slide 2 retires"
.4byte 0x43802557  # vmv.x.s a0, v24
.assert trap == 0 "vlseg2e32 field 0 lane 2 retires"
.assert rd_addr == 10 "vlseg2e32 field 0 lane 2 writes x10"
.assert rd_wdata == 0xffffffffe969e6a7 "vlseg2e32 field 0 lane 2"
.4byte 0x3ec1bc57  # vslidedown.vi v24, v12, 3
.assert trap == 0 "vlseg2e32 field 0 slide 3 retires"
.4byte 0x43802557  # vmv.x.s a0, v24
.assert trap == 0 "vlseg2e32 field 0 lane 3 retires"
.assert rd_addr == 10 "vlseg2e32 field 0 lane 3 writes x10"
.assert rd_wdata == 0x5e400739 "vlseg2e32 field 0 lane 3"
.4byte 0x42d02557  # vmv.x.s a0, v13
.assert trap == 0 "vlseg2e32 field 1 lane 0 retires"
.assert rd_addr == 10 "vlseg2e32 field 1 lane 0 writes x10"
.assert rd_wdata == 0xffffffff84d47402 "vlseg2e32 field 1 lane 0"
.4byte 0x3ed0bc57  # vslidedown.vi v24, v13, 1
.assert trap == 0 "vlseg2e32 field 1 slide 1 retires"
.4byte 0x43802557  # vmv.x.s a0, v24
.assert trap == 0 "vlseg2e32 field 1 lane 1 retires"
.assert rd_addr == 10 "vlseg2e32 field 1 lane 1 writes x10"
.assert rd_wdata == 0x44998f8c "vlseg2e32 field 1 lane 1"
.4byte 0x3ed13c57  # vslidedown.vi v24, v13, 2
.assert trap == 0 "vlseg2e32 field 1 slide 2 retires"
.4byte 0x43802557  # vmv.x.s a0, v24
.assert trap == 0 "vlseg2e32 field 1 lane 2 retires"
.assert rd_addr == 10 "vlseg2e32 field 1 lane 2 writes x10"
.assert rd_wdata == 0xfffffffffb453f26 "vlseg2e32 field 1 lane 2"
.4byte 0x3ed1bc57  # vslidedown.vi v24, v13, 3
.assert trap == 0 "vlseg2e32 field 1 slide 3 retires"
.4byte 0x43802557  # vmv.x.s a0, v24
.assert trap == 0 "vlseg2e32 field 1 lane 3 retires"
.assert rd_addr == 10 "vlseg2e32 field 1 lane 3 writes x10"
.assert rd_wdata == 0xffffffffbe4c4950 "vlseg2e32 field 1 lane 3"
# Segment 2's first page replaces the entry its second page reads.
.4byte 0x00002937  # lui s2, 0x2
.4byte 0xe0090913  # addi s2, s2, -512
.4byte 0x02096807  # vle32.v v16, (s2)
.assert trap == 0 "evicted-copy index load retires"
.4byte 0x27006b07  # vluxseg2ei32.v v22, (x0), v16
.assert trap == 0 "evicted-copy vluxseg2ei32 retires"
.4byte 0x43602557  # vmv.x.s a0, v22
.assert trap == 0 "evicted-copy vluxseg2ei32 field 0 lane 0 retires"
.assert rd_addr == 10 "evicted-copy vluxseg2ei32 field 0 lane 0 writes x10"
.assert rd_wdata == 0xffffffff8619171b "evicted-copy vluxseg2ei32 field 0 lane 0"
.4byte 0x3f60bc57  # vslidedown.vi v24, v22, 1
.assert trap == 0 "evicted-copy vluxseg2ei32 field 0 slide 1 retires"
.4byte 0x43802557  # vmv.x.s a0, v24
.assert trap == 0 "evicted-copy vluxseg2ei32 field 0 lane 1 retires"
.assert rd_addr == 10 "evicted-copy vluxseg2ei32 field 0 lane 1 writes x10"
.assert rd_wdata == 0x357f6ecd "evicted-copy vluxseg2ei32 field 0 lane 1"
.4byte 0x3f613c57  # vslidedown.vi v24, v22, 2
.assert trap == 0 "evicted-copy vluxseg2ei32 field 0 slide 2 retires"
.4byte 0x43802557  # vmv.x.s a0, v24
.assert trap == 0 "evicted-copy vluxseg2ei32 field 0 lane 2 retires"
.assert rd_addr == 10 "evicted-copy vluxseg2ei32 field 0 lane 2 writes x10"
.assert rd_wdata == 0x30a65acf "evicted-copy vluxseg2ei32 field 0 lane 2"
.4byte 0x3f61bc57  # vslidedown.vi v24, v22, 3
.assert trap == 0 "evicted-copy vluxseg2ei32 field 0 slide 3 retires"
.4byte 0x43802557  # vmv.x.s a0, v24
.assert trap == 0 "evicted-copy vluxseg2ei32 field 0 lane 3 retires"
.assert rd_addr == 10 "evicted-copy vluxseg2ei32 field 0 lane 3 writes x10"
.assert rd_wdata == 0xffffffffa1953ba1 "evicted-copy vluxseg2ei32 field 0 lane 3"
.4byte 0x43702557  # vmv.x.s a0, v23
.assert trap == 0 "evicted-copy vluxseg2ei32 field 1 lane 0 retires"
.assert rd_addr == 10 "evicted-copy vluxseg2ei32 field 1 lane 0 writes x10"
.assert rd_wdata == 0x5a55188a "evicted-copy vluxseg2ei32 field 1 lane 0"
.4byte 0x3f70bc57  # vslidedown.vi v24, v23, 1
.assert trap == 0 "evicted-copy vluxseg2ei32 field 1 slide 1 retires"
.4byte 0x43802557  # vmv.x.s a0, v24
.assert trap == 0 "evicted-copy vluxseg2ei32 field 1 lane 1 retires"
.assert rd_addr == 10 "evicted-copy vluxseg2ei32 field 1 lane 1 writes x10"
.assert rd_wdata == 0x2fca5b54 "evicted-copy vluxseg2ei32 field 1 lane 1"
.4byte 0x3f713c57  # vslidedown.vi v24, v23, 2
.assert trap == 0 "evicted-copy vluxseg2ei32 field 1 slide 2 retires"
.4byte 0x43802557  # vmv.x.s a0, v24
.assert trap == 0 "evicted-copy vluxseg2ei32 field 1 lane 2 retires"
.assert rd_addr == 10 "evicted-copy vluxseg2ei32 field 1 lane 2 writes x10"
.assert rd_wdata == 0x653ea42e "evicted-copy vluxseg2ei32 field 1 lane 2"
.4byte 0x3f71bc57  # vslidedown.vi v24, v23, 3
.assert trap == 0 "evicted-copy vluxseg2ei32 field 1 slide 3 retires"
.4byte 0x43802557  # vmv.x.s a0, v24
.assert trap == 0 "evicted-copy vluxseg2ei32 field 1 lane 3 retires"
.assert rd_addr == 10 "evicted-copy vluxseg2ei32 field 1 lane 3 writes x10"
.assert rd_wdata == 0x76890998 "evicted-copy vluxseg2ei32 field 1 lane 3"
# Page 4's PTE is invalid: element 1 faults; a store makes it valid and
# the retry from vstart 1 succeeds with no fence.
.4byte 0xc1017657  # vsetivli a2, 2, e32, m1, tu, mu
.assert rd_wdata == 0x2 "e32 m1 vl 2"
.4byte 0x000044b7  # lui s1, 0x4
.4byte 0xff048493  # addi s1, s1, -16
.4byte 0x000012b7  # lui t0, 0x1
.4byte 0x0a54e787  # vlse32.v v15, (s1), t0
.assert trap == 1 "invalid PTE faults"
.4byte 0x34202573  # csrr a0, 0x342
.assert rd_addr == 10 "invalid PTE mcause writes a0"
.assert rd_wdata == 0xd "invalid PTE mcause"
.4byte 0x34302573  # csrr a0, 0x343
.assert rd_addr == 10 "invalid PTE mtval writes a0"
.assert rd_wdata == 0x4ff0 "invalid PTE mtval"
.4byte 0x00802573  # csrr a0, 0x008
.assert rd_addr == 10 "invalid PTE vstart writes a0"
.assert rd_wdata == 0x1 "invalid PTE vstart"
.4byte 0x00300113  # addi x2, x0, 3
.4byte 0x00b11113  # slli x2, x2, 11
.4byte 0x30012073  # csrs 0x300, x2
.4byte 0x000800b7  # lui ra, 0x80
.4byte 0x0030809b  # addiw ra, ra, 3
.4byte 0x00c09093  # slli ra, ra, 0xc
.4byte 0x02008093  # addi ra, ra, 32
.4byte 0x20005137  # lui sp, 0x20005
.4byte 0xcc71011b  # addiw sp, sp, -825
.4byte 0x0020b023  # sd x2, 0(x1)
.4byte 0x00100113  # addi x2, x0, 1
.4byte 0x00c11113  # slli x2, x2, 12
.4byte 0x30013073  # csrc 0x300, x2
.4byte 0x00100113  # addi x2, x0, 1
.4byte 0x00b11113  # slli x2, x2, 11
.4byte 0x30012073  # csrs 0x300, x2
.4byte 0x00100113  # addi x2, x0, 1
.4byte 0x00811073  # csrw 0x008, x2
.4byte 0x0a54e787  # vlse32.v v15, (s1), t0
.assert trap == 0 "retry from vstart 1 retires"
.4byte 0x42f02557  # vmv.x.s a0, v15
.assert trap == 0 "retry lane 0 retires"
.assert rd_addr == 10 "retry lane 0 writes x10"
.assert rd_wdata == 0x3f17a5c3 "retry lane 0"
.4byte 0x3ef0bc57  # vslidedown.vi v24, v15, 1
.assert trap == 0 "retry slide 1 retires"
.4byte 0x43802557  # vmv.x.s a0, v24
.assert trap == 0 "retry lane 1 retires"
.assert rd_addr == 10 "retry lane 1 writes x10"
.assert rd_wdata == 0x5c2c612 "retry lane 1"
# Page 3 loses write permission (with a fence): the store traps.
.4byte 0x00300113  # addi x2, x0, 3
.4byte 0x00b11113  # slli x2, x2, 11
.4byte 0x30012073  # csrs 0x300, x2
.4byte 0x000800b7  # lui ra, 0x80
.4byte 0x0030809b  # addiw ra, ra, 3
.4byte 0x00c09093  # slli ra, ra, 0xc
.4byte 0x01808093  # addi ra, ra, 24
.4byte 0x20005137  # lui sp, 0x20005
.4byte 0x8c31011b  # addiw sp, sp, -1853
.4byte 0x0020b023  # sd x2, 0(x1)
.4byte 0x12000073  # sfence.vma
.4byte 0x00100113  # addi x2, x0, 1
.4byte 0x00c11113  # slli x2, x2, 12
.4byte 0x30013073  # csrc 0x300, x2
.4byte 0x00100113  # addi x2, x0, 1
.4byte 0x00b11113  # slli x2, x2, 11
.4byte 0x30012073  # csrs 0x300, x2
.4byte 0xc1017657  # vsetivli a2, 2, e32, m1, tu, mu
.assert rd_wdata == 0x2 "e32 m1 vl 2 before the store"
.4byte 0x000034b7  # lui s1, 0x3
.4byte 0x40048493  # addi s1, s1, 1024
.4byte 0x00800293  # addi t0, x0, 8
.4byte 0x0a54e427  # vsse32.v v8, (s1), t0
.assert trap == 1 "store after write removed traps"
.4byte 0x34202573  # csrr a0, 0x342
.assert rd_addr == 10 "store after write removed mcause writes a0"
.assert rd_wdata == 0xf "store after write removed mcause"
.4byte 0x34302573  # csrr a0, 0x343
.assert rd_addr == 10 "store after write removed mtval writes a0"
.assert rd_wdata == 0x3400 "store after write removed mtval"
.4byte 0x00802573  # csrr a0, 0x008
.assert rd_addr == 10 "store after write removed vstart writes a0"
.assert rd_wdata == 0x0 "store after write removed vstart"
.4byte 0x00100113  # addi x2, x0, 1
.4byte 0x00c11113  # slli x2, x2, 12
.4byte 0x30013073  # csrc 0x300, x2
.4byte 0x00100113  # addi x2, x0, 1
.4byte 0x00b11113  # slli x2, x2, 11
.4byte 0x30012073  # csrs 0x300, x2
# Elements alternate between cached page 1 and NC page 5.
.4byte 0xc1027657  # vsetivli a2, 4, e32, m1, tu, mu
.assert rd_wdata == 0x4 "e32 m1 vl 4 for NC"
.4byte 0x00002937  # lui s2, 0x2
.4byte 0xe2090913  # addi s2, s2, -480
.4byte 0x02096807  # vle32.v v16, (s2)
.assert trap == 0 "NC index load retires"
.4byte 0x07006587  # vluxei32.v v11, (x0), v16
.assert trap == 0 "cached and NC vluxei32 retires"
.4byte 0x42b02557  # vmv.x.s a0, v11
.assert trap == 0 "cached and NC vluxei32 lane 0 retires"
.assert rd_addr == 10 "cached and NC vluxei32 lane 0 writes x10"
.assert rd_wdata == 0xffffffffa67a81b5 "cached and NC vluxei32 lane 0"
.4byte 0x3eb0bc57  # vslidedown.vi v24, v11, 1
.assert trap == 0 "cached and NC vluxei32 slide 1 retires"
.4byte 0x43802557  # vmv.x.s a0, v24
.assert trap == 0 "cached and NC vluxei32 lane 1 retires"
.assert rd_addr == 10 "cached and NC vluxei32 lane 1 writes x10"
.assert rd_wdata == 0x7b8dd81c "cached and NC vluxei32 lane 1"
.4byte 0x3eb13c57  # vslidedown.vi v24, v11, 2
.assert trap == 0 "cached and NC vluxei32 slide 2 retires"
.4byte 0x43802557  # vmv.x.s a0, v24
.assert trap == 0 "cached and NC vluxei32 lane 2 retires"
.assert rd_addr == 10 "cached and NC vluxei32 lane 2 writes x10"
.assert rd_wdata == 0xffffffff8d5e2bf7 "cached and NC vluxei32 lane 2"
.4byte 0x3eb1bc57  # vslidedown.vi v24, v11, 3
.assert trap == 0 "cached and NC vluxei32 slide 3 retires"
.4byte 0x43802557  # vmv.x.s a0, v24
.assert trap == 0 "cached and NC vluxei32 lane 3 retires"
.assert rd_addr == 10 "cached and NC vluxei32 lane 3 writes x10"
.assert rd_wdata == 0xffffffff864ca236 "cached and NC vluxei32 lane 3"
# MPP = U: the supervisor page 1 faults for the next instruction.
.4byte 0x00300113  # addi x2, x0, 3
.4byte 0x00b11113  # slli x2, x2, 11
.4byte 0x30013073  # csrc 0x300, x2
.4byte 0x000014b7  # lui s1, 0x1
.4byte 0x10048493  # addi s1, s1, 256
.4byte 0x00800293  # addi t0, x0, 8
.4byte 0x0a54e407  # vlse32.v v8, (s1), t0
.assert trap == 1 "user load of a supervisor page traps"
.4byte 0x34202573  # csrr a0, 0x342
.assert rd_addr == 10 "user load of a supervisor page mcause writes a0"
.assert rd_wdata == 0xd "user load of a supervisor page mcause"
.4byte 0x34302573  # csrr a0, 0x343
.assert rd_addr == 10 "user load of a supervisor page mtval writes a0"
.assert rd_wdata == 0x1100 "user load of a supervisor page mtval"
.4byte 0x00802573  # csrr a0, 0x008
.assert rd_addr == 10 "user load of a supervisor page vstart writes a0"
.assert rd_wdata == 0x0 "user load of a supervisor page vstart"
.4byte 0x00100113  # addi x2, x0, 1
.4byte 0x00c11113  # slli x2, x2, 12
.4byte 0x30013073  # csrc 0x300, x2
.4byte 0x00100113  # addi x2, x0, 1
.4byte 0x00b11113  # slli x2, x2, 11
.4byte 0x30012073  # csrs 0x300, x2
# Segment 0 at 0xffff_ffc0_0000_0010 (page number 0x4000000); segment 1
# at 0x3f_ffff_fffc crosses into noncanonical 0x40_0000_0000.
.4byte 0xc1017657  # vsetivli a2, 2, e32, m1, tu, mu
.assert rd_wdata == 0x2 "e32 m1 vl 2 at the boundary"
.4byte 0xfff0049b  # addiw s1, zero, -1
.4byte 0x02649493  # slli s1, s1, 0x26
.4byte 0x01048493  # addi s1, s1, 16
.4byte 0x0010029b  # addiw t0, zero, 1
.4byte 0x02729293  # slli t0, t0, 0x27
.4byte 0xfec28293  # addi t0, t0, -20
.4byte 0x2a54e907  # vlsseg2e32.v v18, (s1), t0
.assert trap == 1 "noncanonical second page faults"
.4byte 0x34202573  # csrr a0, 0x342
.assert rd_addr == 10 "noncanonical second page mcause writes a0"
.assert rd_wdata == 0xd "noncanonical second page mcause"
.4byte 0x34302573  # csrr a0, 0x343
.assert rd_addr == 10 "noncanonical second page mtval writes a0"
.assert rd_wdata == 0x4000000000 "noncanonical second page mtval"
.4byte 0x00802573  # csrr a0, 0x008
.assert rd_addr == 10 "noncanonical second page vstart writes a0"
.assert rd_wdata == 0x1 "noncanonical second page vstart"
.4byte 0x00801073  # csrw 0x008, x0
.4byte 0x43202557  # vmv.x.s a0, v18
.assert trap == 0 "canonical segment 0 field 0 lane 0 retires"
.assert rd_addr == 10 "canonical segment 0 field 0 lane 0 writes x10"
.assert rd_wdata == 0x66259509 "canonical segment 0 field 0 lane 0"
.4byte 0x43302557  # vmv.x.s a0, v19
.assert trap == 0 "canonical segment 0 field 1 lane 0 retires"
.assert rd_addr == 10 "canonical segment 0 field 1 lane 0 writes x10"
.assert rd_wdata == 0x74328ae0 "canonical segment 0 field 1 lane 0"
.4byte 0x00100113  # addi x2, x0, 1
.4byte 0x00c11113  # slli x2, x2, 12
.4byte 0x30013073  # csrc 0x300, x2
.4byte 0x00100113  # addi x2, x0, 1
.4byte 0x00b11113  # slli x2, x2, 11
.4byte 0x30012073  # csrs 0x300, x2
.4byte 0xc1817657  # vsetivli a2, 2, e64, m1, tu, mu
.assert rd_wdata == 0x2 "e64 m1 vl 2 again"
.4byte 0x00002937  # lui s2, 0x2
.4byte 0xe5090913  # addi s2, s2, -432
.4byte 0x02097807  # vle64.v v16, (s2)
.assert trap == 0 "noncanonical first-page index load retires"
.4byte 0x07007a07  # vluxei64.v v20, (x0), v16
.assert trap == 1 "noncanonical first page faults"
.4byte 0x34202573  # csrr a0, 0x342
.assert rd_addr == 10 "noncanonical first page mcause writes a0"
.assert rd_wdata == 0xd "noncanonical first page mcause"
.4byte 0x34302573  # csrr a0, 0x343
.assert rd_addr == 10 "noncanonical first page mtval writes a0"
.assert rd_wdata == 0x4000000010 "noncanonical first page mtval"
.4byte 0x00802573  # csrr a0, 0x008
.assert rd_addr == 10 "noncanonical first page vstart writes a0"
.assert rd_wdata == 0x1 "noncanonical first page vstart"
