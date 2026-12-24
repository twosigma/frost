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

// Complete same-cycle output and state comparison; no delayed matching.
module rs_int_equiv_harness (
    input wire [  0:0] i_clk,
    input wire [  0:0] i_rst_n,
    input wire [  0:0] i_intent_1,
    input wire [  0:0] i_issue_cdb_valid,
    input wire [  4:0] i_issue_cdb_tag,
    input wire [  0:0] i_issue_cdb_2_valid,
    input wire [  4:0] i_issue_cdb_2_tag,
    input wire [ 19:0] i_issue_cdb_tag_bank,
    input wire [ 19:0] i_issue_cdb_2_tag_bank,
    input wire [  0:0] i_repair_valid_1,
    input wire [  4:0] i_repair_tag_1,
    input wire [ 63:0] i_repair_value_1,
    input wire [  0:0] i_repair_valid_2,
    input wire [  4:0] i_repair_tag_2,
    input wire [ 63:0] i_repair_value_2,
    input wire [  0:0] i_repair_valid_3,
    input wire [  4:0] i_repair_tag_3,
    input wire [ 63:0] i_repair_value_3,
    input wire [  0:0] i_repair_valid_4,
    input wire [  4:0] i_repair_tag_4,
    input wire [ 63:0] i_repair_value_4,
    input wire [  0:0] i_repair_valid_5,
    input wire [  4:0] i_repair_tag_5,
    input wire [ 63:0] i_repair_value_5,
    input wire [  0:0] i_repair_valid_6,
    input wire [  4:0] i_repair_tag_6,
    input wire [ 63:0] i_repair_value_6,
    input wire [  0:0] i_fu_ready,
    input wire [  0:0] i_divider_busy,
    input wire [  0:0] i_fwd_wake_valid,
    input wire [  4:0] i_fwd_wake_tag,
    input wire [ 63:0] i_fwd_value,
    input wire [ 63:0] i_b2b_value,
    input wire [ 63:0] i_b2b_value_2,
    input wire [  1:0] i_b2b_lane_valid,
    input wire [  9:0] i_b2b_lane_tag,
    input wire [  0:0] i_fu_ready_2,
    input wire [  2:0] i_pre_issue_raw_valid,
    input wire [ 14:0] i_pre_issue_raw_tags,
    input wire [  0:0] i_flush_en,
    input wire [  4:0] i_flush_tag,
    input wire [  4:0] i_rob_head_tag,
    input wire [  0:0] i_flush_all,
    input wire [  4:0] i_head_query_tag,
    input wire [531:0] i_dispatch,
    input wire [531:0] i_dispatch_2,
    input wire [ 83:0] i_cdb,
    input wire [ 83:0] i_cdb_2,
    input wire [  0:0] i_dispatch_cdb_2_valid,
    input wire [  4:0] i_dispatch_cdb_2_tag
);
  // This comparison retains the original always-admitted INT configuration.
  // The separate admission induction checks both guard states and reopening.
  // The separate dispatch lane is off, so its two inputs are free: they must
  // not affect any output or state.
  wire i_b2b_allow = 1'b1;
  wire i_b2b_allow_next = 1'b1;
  wire [1:0] i_b2b_lane_admitted = 2'b00;
  wire [3:0] g_o_b2b_lane_admitted, c_o_b2b_lane_admitted;
  wire riscv_pkg::rs_dispatch_t d0 = i_dispatch;
  wire riscv_pkg::rs_dispatch_t d1 = i_dispatch_2;
  wire [0:0] g_o_full, c_o_full;
  wire [0:0] g_o_full_for_2, c_o_full_for_2;
  wire [3:0] g_o_b2b_lane_valid, c_o_b2b_lane_valid;
  wire [19:0] g_o_b2b_lane_tag, c_o_b2b_lane_tag;
  wire [0:0] g_o_issue_writes_cdb_hint, c_o_issue_writes_cdb_hint;
  wire [4:0] g_o_branch_predicate_tag, c_o_branch_predicate_tag;
  wire [0:0] g_o_issue_is_jalr, c_o_issue_is_jalr;
  wire [0:0] g_o_issue_staged, c_o_issue_staged;
  wire [0:0] g_o_issue_2_staged, c_o_issue_2_staged;
  wire [0:0] g_o_issue_writes_cdb_hint_2, c_o_issue_writes_cdb_hint_2;
  wire [5:0] g_o_issue_shift_amount_2, c_o_issue_shift_amount_2;
  wire [0:0] g_o_next_issue_valid, c_o_next_issue_valid;
  wire [0:0] g_o_next_issue_is_sc, c_o_next_issue_is_sc;
  wire [0:0] g_o_next_issue_needs_lq, c_o_next_issue_needs_lq;
  wire [4:0] g_o_pre_issue_rob_tag, c_o_pre_issue_rob_tag;
  wire [19:0] g_o_pre_issue_rob_tags, c_o_pre_issue_rob_tags;
  wire [1:0] g_o_pre_issue_sel, c_o_pre_issue_sel;
  wire [63:0] g_o_pre_issue_ready, c_o_pre_issue_ready;
  wire [79:0] g_o_pre_issue_entry_tags, c_o_pre_issue_entry_tags;
  wire [0:0] g_o_pre_issue_needs_lq, c_o_pre_issue_needs_lq;
  wire [0:0] g_o_empty, c_o_empty;
  wire [4:0] g_o_count, c_o_count;
  wire [0:0] g_o_has_fp_store, c_o_has_fp_store;
  wire [0:0] g_o_head_query_in_rs, c_o_head_query_in_rs;
  wire [0:0] g_o_head_query_rs_ready, c_o_head_query_rs_ready;
  wire [0:0] g_o_head_query_in_stage2, c_o_head_query_in_stage2;
  wire [0:0] g_o_perf_two_ready_one_issued, c_o_perf_two_ready_one_issued;
  wire [516:0] g_o_issue, c_o_issue;
  wire [516:0] g_o_issue_2, c_o_issue_2;
  wire [21792:0] g_f_state, c_f_state;
  wire [15:0] g_f_valid, c_f_valid;
  wire [15:0] g_f_hint, c_f_hint;
  wire [15:0] g_f_branch, c_f_branch;
  wire [127:0] g_f_opcode, c_f_opcode;
  wire [5:0] g_f_lane0, c_f_lane0;
  wire [5:0] g_f_lane1, c_f_lane1;
  wire [63:0] g_f_normal, c_f_normal;
  wire [63:0] g_f_lower, c_f_lower;
  wire [3:0] g_f_choice_hint, c_f_choice_hint;
  wire [3:0] g_f_choice_valid, c_f_choice_valid;
  wire [15:0] g_f_issue_mask, c_f_issue_mask;
  wire [15:0] g_f_issue_mask2, c_f_issue_mask2;
  wire [15:0] g_f_next_valid, c_f_next_valid;
  wire [4:0] g_f_count_next, c_f_count_next;
  wire [31:0] g_f_pending, c_f_pending;
  wire [63:0] g_f_b2b, c_f_b2b;
  wire [3:0] g_f_fire, c_f_fire;
  wire [0:0] g_f_stage_hint, c_f_stage_hint;
  // Separate word equalities expose the paired registers to the solver.
  // The complete state-vector equality remains an assertion as well.
  wire [391:0] state_words_equal;
  assign state_words_equal[0]   = g_f_state[0:0] == c_f_state[0:0];
  assign state_words_equal[1]   = g_f_state[1:1] == c_f_state[1:1];
  assign state_words_equal[2]   = g_f_state[2:2] == c_f_state[2:2];
  assign state_words_equal[3]   = g_f_state[3:3] == c_f_state[3:3];
  assign state_words_equal[4]   = g_f_state[67:4] == c_f_state[67:4];
  assign state_words_equal[5]   = g_f_state[131:68] == c_f_state[131:68];
  assign state_words_equal[6]   = g_f_state[136:132] == c_f_state[136:132];
  assign state_words_equal[7]   = g_f_state[139:137] == c_f_state[139:137];
  assign state_words_equal[8]   = g_f_state[140:140] == c_f_state[140:140];
  assign state_words_equal[9]   = g_f_state[141:141] == c_f_state[141:141];
  assign state_words_equal[10]  = g_f_state[149:142] == c_f_state[149:142];
  assign state_words_equal[11]  = g_f_state[151:150] == c_f_state[151:150];
  assign state_words_equal[12]  = g_f_state[152:152] == c_f_state[152:152];
  assign state_words_equal[13]  = g_f_state[153:153] == c_f_state[153:153];
  assign state_words_equal[14]  = g_f_state[154:154] == c_f_state[154:154];
  assign state_words_equal[15]  = g_f_state[166:155] == c_f_state[166:155];
  assign state_words_equal[16]  = g_f_state[167:167] == c_f_state[167:167];
  assign state_words_equal[17]  = g_f_state[168:168] == c_f_state[168:168];
  assign state_words_equal[18]  = g_f_state[169:169] == c_f_state[169:169];
  assign state_words_equal[19]  = g_f_state[170:170] == c_f_state[170:170];
  assign state_words_equal[20]  = g_f_state[171:171] == c_f_state[171:171];
  assign state_words_equal[21]  = g_f_state[172:172] == c_f_state[172:172];
  assign state_words_equal[22]  = g_f_state[173:173] == c_f_state[173:173];
  assign state_words_equal[23]  = g_f_state[174:174] == c_f_state[174:174];
  assign state_words_equal[24]  = g_f_state[238:175] == c_f_state[238:175];
  assign state_words_equal[25]  = g_f_state[239:239] == c_f_state[239:239];
  assign state_words_equal[26]  = g_f_state[244:240] == c_f_state[244:240];
  assign state_words_equal[27]  = g_f_state[256:245] == c_f_state[256:245];
  assign state_words_equal[28]  = g_f_state[260:257] == c_f_state[260:257];
  assign state_words_equal[29]  = g_f_state[263:261] == c_f_state[263:261];
  assign state_words_equal[30]  = g_f_state[279:264] == c_f_state[279:264];
  assign state_words_equal[31]  = g_f_state[295:280] == c_f_state[295:280];
  assign state_words_equal[32]  = g_f_state[311:296] == c_f_state[311:296];
  assign state_words_equal[33]  = g_f_state[327:312] == c_f_state[327:312];
  assign state_words_equal[34]  = g_f_state[343:328] == c_f_state[343:328];
  assign state_words_equal[35]  = g_f_state[359:344] == c_f_state[359:344];
  assign state_words_equal[36]  = g_f_state[375:360] == c_f_state[375:360];
  assign state_words_equal[37]  = g_f_state[391:376] == c_f_state[391:376];
  assign state_words_equal[38]  = g_f_state[407:392] == c_f_state[407:392];
  assign state_words_equal[39]  = g_f_state[471:408] == c_f_state[471:408];
  assign state_words_equal[40]  = g_f_state[535:472] == c_f_state[535:472];
  assign state_words_equal[41]  = g_f_state[599:536] == c_f_state[599:536];
  assign state_words_equal[42]  = g_f_state[663:600] == c_f_state[663:600];
  assign state_words_equal[43]  = g_f_state[727:664] == c_f_state[727:664];
  assign state_words_equal[44]  = g_f_state[791:728] == c_f_state[791:728];
  assign state_words_equal[45]  = g_f_state[855:792] == c_f_state[855:792];
  assign state_words_equal[46]  = g_f_state[919:856] == c_f_state[919:856];
  assign state_words_equal[47]  = g_f_state[983:920] == c_f_state[983:920];
  assign state_words_equal[48]  = g_f_state[1047:984] == c_f_state[1047:984];
  assign state_words_equal[49]  = g_f_state[1111:1048] == c_f_state[1111:1048];
  assign state_words_equal[50]  = g_f_state[1175:1112] == c_f_state[1175:1112];
  assign state_words_equal[51]  = g_f_state[1239:1176] == c_f_state[1239:1176];
  assign state_words_equal[52]  = g_f_state[1303:1240] == c_f_state[1303:1240];
  assign state_words_equal[53]  = g_f_state[1367:1304] == c_f_state[1367:1304];
  assign state_words_equal[54]  = g_f_state[1431:1368] == c_f_state[1431:1368];
  assign state_words_equal[55]  = g_f_state[1436:1432] == c_f_state[1436:1432];
  assign state_words_equal[56]  = g_f_state[1441:1437] == c_f_state[1441:1437];
  assign state_words_equal[57]  = g_f_state[1446:1442] == c_f_state[1446:1442];
  assign state_words_equal[58]  = g_f_state[1451:1447] == c_f_state[1451:1447];
  assign state_words_equal[59]  = g_f_state[1456:1452] == c_f_state[1456:1452];
  assign state_words_equal[60]  = g_f_state[1461:1457] == c_f_state[1461:1457];
  assign state_words_equal[61]  = g_f_state[1466:1462] == c_f_state[1466:1462];
  assign state_words_equal[62]  = g_f_state[1471:1467] == c_f_state[1471:1467];
  assign state_words_equal[63]  = g_f_state[1476:1472] == c_f_state[1476:1472];
  assign state_words_equal[64]  = g_f_state[1481:1477] == c_f_state[1481:1477];
  assign state_words_equal[65]  = g_f_state[1486:1482] == c_f_state[1486:1482];
  assign state_words_equal[66]  = g_f_state[1491:1487] == c_f_state[1491:1487];
  assign state_words_equal[67]  = g_f_state[1496:1492] == c_f_state[1496:1492];
  assign state_words_equal[68]  = g_f_state[1501:1497] == c_f_state[1501:1497];
  assign state_words_equal[69]  = g_f_state[1506:1502] == c_f_state[1506:1502];
  assign state_words_equal[70]  = g_f_state[1511:1507] == c_f_state[1511:1507];
  assign state_words_equal[71]  = g_f_state[1527:1512] == c_f_state[1527:1512];
  assign state_words_equal[72]  = g_f_state[1532:1528] == c_f_state[1532:1528];
  assign state_words_equal[73]  = g_f_state[1537:1533] == c_f_state[1537:1533];
  assign state_words_equal[74]  = g_f_state[1542:1538] == c_f_state[1542:1538];
  assign state_words_equal[75]  = g_f_state[1547:1543] == c_f_state[1547:1543];
  assign state_words_equal[76]  = g_f_state[1552:1548] == c_f_state[1552:1548];
  assign state_words_equal[77]  = g_f_state[1557:1553] == c_f_state[1557:1553];
  assign state_words_equal[78]  = g_f_state[1562:1558] == c_f_state[1562:1558];
  assign state_words_equal[79]  = g_f_state[1567:1563] == c_f_state[1567:1563];
  assign state_words_equal[80]  = g_f_state[1572:1568] == c_f_state[1572:1568];
  assign state_words_equal[81]  = g_f_state[1577:1573] == c_f_state[1577:1573];
  assign state_words_equal[82]  = g_f_state[1582:1578] == c_f_state[1582:1578];
  assign state_words_equal[83]  = g_f_state[1587:1583] == c_f_state[1587:1583];
  assign state_words_equal[84]  = g_f_state[1592:1588] == c_f_state[1592:1588];
  assign state_words_equal[85]  = g_f_state[1597:1593] == c_f_state[1597:1593];
  assign state_words_equal[86]  = g_f_state[1602:1598] == c_f_state[1602:1598];
  assign state_words_equal[87]  = g_f_state[1607:1603] == c_f_state[1607:1603];
  assign state_words_equal[88]  = g_f_state[1671:1608] == c_f_state[1671:1608];
  assign state_words_equal[89]  = g_f_state[1735:1672] == c_f_state[1735:1672];
  assign state_words_equal[90]  = g_f_state[1799:1736] == c_f_state[1799:1736];
  assign state_words_equal[91]  = g_f_state[1863:1800] == c_f_state[1863:1800];
  assign state_words_equal[92]  = g_f_state[1927:1864] == c_f_state[1927:1864];
  assign state_words_equal[93]  = g_f_state[1991:1928] == c_f_state[1991:1928];
  assign state_words_equal[94]  = g_f_state[2055:1992] == c_f_state[2055:1992];
  assign state_words_equal[95]  = g_f_state[2119:2056] == c_f_state[2119:2056];
  assign state_words_equal[96]  = g_f_state[2183:2120] == c_f_state[2183:2120];
  assign state_words_equal[97]  = g_f_state[2247:2184] == c_f_state[2247:2184];
  assign state_words_equal[98]  = g_f_state[2311:2248] == c_f_state[2311:2248];
  assign state_words_equal[99]  = g_f_state[2375:2312] == c_f_state[2375:2312];
  assign state_words_equal[100] = g_f_state[2439:2376] == c_f_state[2439:2376];
  assign state_words_equal[101] = g_f_state[2503:2440] == c_f_state[2503:2440];
  assign state_words_equal[102] = g_f_state[2567:2504] == c_f_state[2567:2504];
  assign state_words_equal[103] = g_f_state[2631:2568] == c_f_state[2631:2568];
  assign state_words_equal[104] = g_f_state[2636:2632] == c_f_state[2636:2632];
  assign state_words_equal[105] = g_f_state[2641:2637] == c_f_state[2641:2637];
  assign state_words_equal[106] = g_f_state[2646:2642] == c_f_state[2646:2642];
  assign state_words_equal[107] = g_f_state[2651:2647] == c_f_state[2651:2647];
  assign state_words_equal[108] = g_f_state[2656:2652] == c_f_state[2656:2652];
  assign state_words_equal[109] = g_f_state[2661:2657] == c_f_state[2661:2657];
  assign state_words_equal[110] = g_f_state[2666:2662] == c_f_state[2666:2662];
  assign state_words_equal[111] = g_f_state[2671:2667] == c_f_state[2671:2667];
  assign state_words_equal[112] = g_f_state[2676:2672] == c_f_state[2676:2672];
  assign state_words_equal[113] = g_f_state[2681:2677] == c_f_state[2681:2677];
  assign state_words_equal[114] = g_f_state[2686:2682] == c_f_state[2686:2682];
  assign state_words_equal[115] = g_f_state[2691:2687] == c_f_state[2691:2687];
  assign state_words_equal[116] = g_f_state[2696:2692] == c_f_state[2696:2692];
  assign state_words_equal[117] = g_f_state[2701:2697] == c_f_state[2701:2697];
  assign state_words_equal[118] = g_f_state[2706:2702] == c_f_state[2706:2702];
  assign state_words_equal[119] = g_f_state[2711:2707] == c_f_state[2711:2707];
  assign state_words_equal[120] = g_f_state[2727:2712] == c_f_state[2727:2712];
  assign state_words_equal[121] = g_f_state[2732:2728] == c_f_state[2732:2728];
  assign state_words_equal[122] = g_f_state[2737:2733] == c_f_state[2737:2733];
  assign state_words_equal[123] = g_f_state[2742:2738] == c_f_state[2742:2738];
  assign state_words_equal[124] = g_f_state[2747:2743] == c_f_state[2747:2743];
  assign state_words_equal[125] = g_f_state[2752:2748] == c_f_state[2752:2748];
  assign state_words_equal[126] = g_f_state[2757:2753] == c_f_state[2757:2753];
  assign state_words_equal[127] = g_f_state[2762:2758] == c_f_state[2762:2758];
  assign state_words_equal[128] = g_f_state[2767:2763] == c_f_state[2767:2763];
  assign state_words_equal[129] = g_f_state[2772:2768] == c_f_state[2772:2768];
  assign state_words_equal[130] = g_f_state[2777:2773] == c_f_state[2777:2773];
  assign state_words_equal[131] = g_f_state[2782:2778] == c_f_state[2782:2778];
  assign state_words_equal[132] = g_f_state[2787:2783] == c_f_state[2787:2783];
  assign state_words_equal[133] = g_f_state[2792:2788] == c_f_state[2792:2788];
  assign state_words_equal[134] = g_f_state[2797:2793] == c_f_state[2797:2793];
  assign state_words_equal[135] = g_f_state[2802:2798] == c_f_state[2802:2798];
  assign state_words_equal[136] = g_f_state[2807:2803] == c_f_state[2807:2803];
  assign state_words_equal[137] = g_f_state[2823:2808] == c_f_state[2823:2808];
  assign state_words_equal[138] = g_f_state[2829:2824] == c_f_state[2829:2824];
  assign state_words_equal[139] = g_f_state[2835:2830] == c_f_state[2835:2830];
  assign state_words_equal[140] = g_f_state[2841:2836] == c_f_state[2841:2836];
  assign state_words_equal[141] = g_f_state[2847:2842] == c_f_state[2847:2842];
  assign state_words_equal[142] = g_f_state[2853:2848] == c_f_state[2853:2848];
  assign state_words_equal[143] = g_f_state[2859:2854] == c_f_state[2859:2854];
  assign state_words_equal[144] = g_f_state[2865:2860] == c_f_state[2865:2860];
  assign state_words_equal[145] = g_f_state[2871:2866] == c_f_state[2871:2866];
  assign state_words_equal[146] = g_f_state[2876:2872] == c_f_state[2876:2872];
  assign state_words_equal[147] = g_f_state[2881:2877] == c_f_state[2881:2877];
  assign state_words_equal[148] = g_f_state[2886:2882] == c_f_state[2886:2882];
  assign state_words_equal[149] = g_f_state[2891:2887] == c_f_state[2891:2887];
  assign state_words_equal[150] = g_f_state[2896:2892] == c_f_state[2896:2892];
  assign state_words_equal[151] = g_f_state[2901:2897] == c_f_state[2901:2897];
  assign state_words_equal[152] = g_f_state[2906:2902] == c_f_state[2906:2902];
  assign state_words_equal[153] = g_f_state[2911:2907] == c_f_state[2911:2907];
  assign state_words_equal[154] = g_f_state[2916:2912] == c_f_state[2916:2912];
  assign state_words_equal[155] = g_f_state[2921:2917] == c_f_state[2921:2917];
  assign state_words_equal[156] = g_f_state[2926:2922] == c_f_state[2926:2922];
  assign state_words_equal[157] = g_f_state[2931:2927] == c_f_state[2931:2927];
  assign state_words_equal[158] = g_f_state[2936:2932] == c_f_state[2936:2932];
  assign state_words_equal[159] = g_f_state[2941:2937] == c_f_state[2941:2937];
  assign state_words_equal[160] = g_f_state[2946:2942] == c_f_state[2946:2942];
  assign state_words_equal[161] = g_f_state[2951:2947] == c_f_state[2951:2947];
  assign state_words_equal[162] = g_f_state[2967:2952] == c_f_state[2967:2952];
  assign state_words_equal[163] = g_f_state[2983:2968] == c_f_state[2983:2968];
  assign state_words_equal[164] = g_f_state[2999:2984] == c_f_state[2999:2984];
  assign state_words_equal[165] = g_f_state[3015:3000] == c_f_state[3015:3000];
  assign state_words_equal[166] = g_f_state[3016:3016] == c_f_state[3016:3016];
  assign state_words_equal[167] = g_f_state[3017:3017] == c_f_state[3017:3017];
  assign state_words_equal[168] = g_f_state[3023:3018] == c_f_state[3023:3018];
  assign state_words_equal[169] = g_f_state[3024:3024] == c_f_state[3024:3024];
  assign state_words_equal[170] = g_f_state[3025:3025] == c_f_state[3025:3025];
  assign state_words_equal[171] = g_f_state[3030:3026] == c_f_state[3030:3026];
  assign state_words_equal[172] = g_f_state[3032:3031] == c_f_state[3032:3031];
  assign state_words_equal[173] = g_f_state[3042:3033] == c_f_state[3042:3033];
  assign state_words_equal[174] = g_f_state[3043:3043] == c_f_state[3043:3043];
  assign state_words_equal[175] = g_f_state[3044:3044] == c_f_state[3044:3044];
  assign state_words_equal[176] = g_f_state[3045:3045] == c_f_state[3045:3045];
  assign state_words_equal[177] = g_f_state[3046:3046] == c_f_state[3046:3046];
  assign state_words_equal[178] = g_f_state[3047:3047] == c_f_state[3047:3047];
  assign state_words_equal[179] = g_f_state[3048:3048] == c_f_state[3048:3048];
  assign state_words_equal[180] = g_f_state[3049:3049] == c_f_state[3049:3049];
  assign state_words_equal[181] = g_f_state[3050:3050] == c_f_state[3050:3050];
  assign state_words_equal[182] = g_f_state[3051:3051] == c_f_state[3051:3051];
  assign state_words_equal[183] = g_f_state[3052:3052] == c_f_state[3052:3052];
  assign state_words_equal[184] = g_f_state[3053:3053] == c_f_state[3053:3053];
  assign state_words_equal[185] = g_f_state[3054:3054] == c_f_state[3054:3054];
  assign state_words_equal[186] = g_f_state[3055:3055] == c_f_state[3055:3055];
  assign state_words_equal[187] = g_f_state[3056:3056] == c_f_state[3056:3056];
  assign state_words_equal[188] = g_f_state[3057:3057] == c_f_state[3057:3057];
  assign state_words_equal[189] = g_f_state[3058:3058] == c_f_state[3058:3058];
  assign state_words_equal[190] = g_f_state[3059:3059] == c_f_state[3059:3059];
  assign state_words_equal[191] = g_f_state[3060:3060] == c_f_state[3060:3060];
  assign state_words_equal[192] = g_f_state[3061:3061] == c_f_state[3061:3061];
  assign state_words_equal[193] = g_f_state[3062:3062] == c_f_state[3062:3062];
  assign state_words_equal[194] = g_f_state[3063:3063] == c_f_state[3063:3063];
  assign state_words_equal[195] = g_f_state[3064:3064] == c_f_state[3064:3064];
  assign state_words_equal[196] = g_f_state[3065:3065] == c_f_state[3065:3065];
  assign state_words_equal[197] = g_f_state[3066:3066] == c_f_state[3066:3066];
  assign state_words_equal[198] = g_f_state[3067:3067] == c_f_state[3067:3067];
  assign state_words_equal[199] = g_f_state[3068:3068] == c_f_state[3068:3068];
  assign state_words_equal[200] = g_f_state[3069:3069] == c_f_state[3069:3069];
  assign state_words_equal[201] = g_f_state[3070:3070] == c_f_state[3070:3070];
  assign state_words_equal[202] = g_f_state[3071:3071] == c_f_state[3071:3071];
  assign state_words_equal[203] = g_f_state[3072:3072] == c_f_state[3072:3072];
  assign state_words_equal[204] = g_f_state[3073:3073] == c_f_state[3073:3073];
  assign state_words_equal[205] = g_f_state[3074:3074] == c_f_state[3074:3074];
  assign state_words_equal[206] = g_f_state[3266:3075] == c_f_state[3266:3075];
  assign state_words_equal[207] = g_f_state[3458:3267] == c_f_state[3458:3267];
  assign state_words_equal[208] = g_f_state[3650:3459] == c_f_state[3650:3459];
  assign state_words_equal[209] = g_f_state[3842:3651] == c_f_state[3842:3651];
  assign state_words_equal[210] = g_f_state[4034:3843] == c_f_state[4034:3843];
  assign state_words_equal[211] = g_f_state[4226:4035] == c_f_state[4226:4035];
  assign state_words_equal[212] = g_f_state[4418:4227] == c_f_state[4418:4227];
  assign state_words_equal[213] = g_f_state[4610:4419] == c_f_state[4610:4419];
  assign state_words_equal[214] = g_f_state[4802:4611] == c_f_state[4802:4611];
  assign state_words_equal[215] = g_f_state[4994:4803] == c_f_state[4994:4803];
  assign state_words_equal[216] = g_f_state[5186:4995] == c_f_state[5186:4995];
  assign state_words_equal[217] = g_f_state[5378:5187] == c_f_state[5378:5187];
  assign state_words_equal[218] = g_f_state[5570:5379] == c_f_state[5570:5379];
  assign state_words_equal[219] = g_f_state[5762:5571] == c_f_state[5762:5571];
  assign state_words_equal[220] = g_f_state[5954:5763] == c_f_state[5954:5763];
  assign state_words_equal[221] = g_f_state[6146:5955] == c_f_state[6146:5955];
  assign state_words_equal[222] = g_f_state[6338:6147] == c_f_state[6338:6147];
  assign state_words_equal[223] = g_f_state[6530:6339] == c_f_state[6530:6339];
  assign state_words_equal[224] = g_f_state[6722:6531] == c_f_state[6722:6531];
  assign state_words_equal[225] = g_f_state[6914:6723] == c_f_state[6914:6723];
  assign state_words_equal[226] = g_f_state[7106:6915] == c_f_state[7106:6915];
  assign state_words_equal[227] = g_f_state[7298:7107] == c_f_state[7298:7107];
  assign state_words_equal[228] = g_f_state[7490:7299] == c_f_state[7490:7299];
  assign state_words_equal[229] = g_f_state[7682:7491] == c_f_state[7682:7491];
  assign state_words_equal[230] = g_f_state[7874:7683] == c_f_state[7874:7683];
  assign state_words_equal[231] = g_f_state[8066:7875] == c_f_state[8066:7875];
  assign state_words_equal[232] = g_f_state[8258:8067] == c_f_state[8258:8067];
  assign state_words_equal[233] = g_f_state[8450:8259] == c_f_state[8450:8259];
  assign state_words_equal[234] = g_f_state[8642:8451] == c_f_state[8642:8451];
  assign state_words_equal[235] = g_f_state[8834:8643] == c_f_state[8834:8643];
  assign state_words_equal[236] = g_f_state[9026:8835] == c_f_state[9026:8835];
  assign state_words_equal[237] = g_f_state[9218:9027] == c_f_state[9218:9027];
  assign state_words_equal[238] = g_f_state[9410:9219] == c_f_state[9410:9219];
  assign state_words_equal[239] = g_f_state[9602:9411] == c_f_state[9602:9411];
  assign state_words_equal[240] = g_f_state[9794:9603] == c_f_state[9794:9603];
  assign state_words_equal[241] = g_f_state[9986:9795] == c_f_state[9986:9795];
  assign state_words_equal[242] = g_f_state[10178:9987] == c_f_state[10178:9987];
  assign state_words_equal[243] = g_f_state[10370:10179] == c_f_state[10370:10179];
  assign state_words_equal[244] = g_f_state[10562:10371] == c_f_state[10562:10371];
  assign state_words_equal[245] = g_f_state[10754:10563] == c_f_state[10754:10563];
  assign state_words_equal[246] = g_f_state[10946:10755] == c_f_state[10946:10755];
  assign state_words_equal[247] = g_f_state[11138:10947] == c_f_state[11138:10947];
  assign state_words_equal[248] = g_f_state[11330:11139] == c_f_state[11330:11139];
  assign state_words_equal[249] = g_f_state[11522:11331] == c_f_state[11522:11331];
  assign state_words_equal[250] = g_f_state[11714:11523] == c_f_state[11714:11523];
  assign state_words_equal[251] = g_f_state[11906:11715] == c_f_state[11906:11715];
  assign state_words_equal[252] = g_f_state[12098:11907] == c_f_state[12098:11907];
  assign state_words_equal[253] = g_f_state[12290:12099] == c_f_state[12290:12099];
  assign state_words_equal[254] = g_f_state[12482:12291] == c_f_state[12482:12291];
  assign state_words_equal[255] = g_f_state[12674:12483] == c_f_state[12674:12483];
  assign state_words_equal[256] = g_f_state[12866:12675] == c_f_state[12866:12675];
  assign state_words_equal[257] = g_f_state[13058:12867] == c_f_state[13058:12867];
  assign state_words_equal[258] = g_f_state[13250:13059] == c_f_state[13250:13059];
  assign state_words_equal[259] = g_f_state[13442:13251] == c_f_state[13442:13251];
  assign state_words_equal[260] = g_f_state[13634:13443] == c_f_state[13634:13443];
  assign state_words_equal[261] = g_f_state[13826:13635] == c_f_state[13826:13635];
  assign state_words_equal[262] = g_f_state[14018:13827] == c_f_state[14018:13827];
  assign state_words_equal[263] = g_f_state[14210:14019] == c_f_state[14210:14019];
  assign state_words_equal[264] = g_f_state[14402:14211] == c_f_state[14402:14211];
  assign state_words_equal[265] = g_f_state[14594:14403] == c_f_state[14594:14403];
  assign state_words_equal[266] = g_f_state[14786:14595] == c_f_state[14786:14595];
  assign state_words_equal[267] = g_f_state[14978:14787] == c_f_state[14978:14787];
  assign state_words_equal[268] = g_f_state[15170:14979] == c_f_state[15170:14979];
  assign state_words_equal[269] = g_f_state[15362:15171] == c_f_state[15362:15171];
  assign state_words_equal[270] = g_f_state[15367:15363] == c_f_state[15367:15363];
  assign state_words_equal[271] = g_f_state[15375:15368] == c_f_state[15375:15368];
  assign state_words_equal[272] = g_f_state[15383:15376] == c_f_state[15383:15376];
  assign state_words_equal[273] = g_f_state[15391:15384] == c_f_state[15391:15384];
  assign state_words_equal[274] = g_f_state[15399:15392] == c_f_state[15399:15392];
  assign state_words_equal[275] = g_f_state[15407:15400] == c_f_state[15407:15400];
  assign state_words_equal[276] = g_f_state[15415:15408] == c_f_state[15415:15408];
  assign state_words_equal[277] = g_f_state[15423:15416] == c_f_state[15423:15416];
  assign state_words_equal[278] = g_f_state[15431:15424] == c_f_state[15431:15424];
  assign state_words_equal[279] = g_f_state[15439:15432] == c_f_state[15439:15432];
  assign state_words_equal[280] = g_f_state[15447:15440] == c_f_state[15447:15440];
  assign state_words_equal[281] = g_f_state[15455:15448] == c_f_state[15455:15448];
  assign state_words_equal[282] = g_f_state[15463:15456] == c_f_state[15463:15456];
  assign state_words_equal[283] = g_f_state[15471:15464] == c_f_state[15471:15464];
  assign state_words_equal[284] = g_f_state[15479:15472] == c_f_state[15479:15472];
  assign state_words_equal[285] = g_f_state[15487:15480] == c_f_state[15487:15480];
  assign state_words_equal[286] = g_f_state[15495:15488] == c_f_state[15495:15488];
  assign state_words_equal[287] = g_f_state[15497:15496] == c_f_state[15497:15496];
  assign state_words_equal[288] = g_f_state[15501:15498] == c_f_state[15501:15498];
  assign state_words_equal[289] = g_f_state[15502:15502] == c_f_state[15502:15502];
  assign state_words_equal[290] = g_f_state[15503:15503] == c_f_state[15503:15503];
  assign state_words_equal[291] = g_f_state[15504:15504] == c_f_state[15504:15504];
  assign state_words_equal[292] = g_f_state[15505:15505] == c_f_state[15505:15505];
  assign state_words_equal[293] = g_f_state[15623:15506] == c_f_state[15623:15506];
  assign state_words_equal[294] = g_f_state[15741:15624] == c_f_state[15741:15624];
  assign state_words_equal[295] = g_f_state[15859:15742] == c_f_state[15859:15742];
  assign state_words_equal[296] = g_f_state[15977:15860] == c_f_state[15977:15860];
  assign state_words_equal[297] = g_f_state[16095:15978] == c_f_state[16095:15978];
  assign state_words_equal[298] = g_f_state[16213:16096] == c_f_state[16213:16096];
  assign state_words_equal[299] = g_f_state[16331:16214] == c_f_state[16331:16214];
  assign state_words_equal[300] = g_f_state[16449:16332] == c_f_state[16449:16332];
  assign state_words_equal[301] = g_f_state[16451:16450] == c_f_state[16451:16450];
  assign state_words_equal[302] = g_f_state[16455:16452] == c_f_state[16455:16452];
  assign state_words_equal[303] = g_f_state[16456:16456] == c_f_state[16456:16456];
  assign state_words_equal[304] = g_f_state[16457:16457] == c_f_state[16457:16457];
  assign state_words_equal[305] = g_f_state[16458:16458] == c_f_state[16458:16458];
  assign state_words_equal[306] = g_f_state[16459:16459] == c_f_state[16459:16459];
  assign state_words_equal[307] = g_f_state[16577:16460] == c_f_state[16577:16460];
  assign state_words_equal[308] = g_f_state[16695:16578] == c_f_state[16695:16578];
  assign state_words_equal[309] = g_f_state[16813:16696] == c_f_state[16813:16696];
  assign state_words_equal[310] = g_f_state[16931:16814] == c_f_state[16931:16814];
  assign state_words_equal[311] = g_f_state[17049:16932] == c_f_state[17049:16932];
  assign state_words_equal[312] = g_f_state[17167:17050] == c_f_state[17167:17050];
  assign state_words_equal[313] = g_f_state[17285:17168] == c_f_state[17285:17168];
  assign state_words_equal[314] = g_f_state[17403:17286] == c_f_state[17403:17286];
  assign state_words_equal[315] = g_f_state[17405:17404] == c_f_state[17405:17404];
  assign state_words_equal[316] = g_f_state[17409:17406] == c_f_state[17409:17406];
  assign state_words_equal[317] = g_f_state[17410:17410] == c_f_state[17410:17410];
  assign state_words_equal[318] = g_f_state[17411:17411] == c_f_state[17411:17411];
  assign state_words_equal[319] = g_f_state[17412:17412] == c_f_state[17412:17412];
  assign state_words_equal[320] = g_f_state[17413:17413] == c_f_state[17413:17413];
  assign state_words_equal[321] = g_f_state[17531:17414] == c_f_state[17531:17414];
  assign state_words_equal[322] = g_f_state[17649:17532] == c_f_state[17649:17532];
  assign state_words_equal[323] = g_f_state[17767:17650] == c_f_state[17767:17650];
  assign state_words_equal[324] = g_f_state[17885:17768] == c_f_state[17885:17768];
  assign state_words_equal[325] = g_f_state[18003:17886] == c_f_state[18003:17886];
  assign state_words_equal[326] = g_f_state[18121:18004] == c_f_state[18121:18004];
  assign state_words_equal[327] = g_f_state[18239:18122] == c_f_state[18239:18122];
  assign state_words_equal[328] = g_f_state[18357:18240] == c_f_state[18357:18240];
  assign state_words_equal[329] = g_f_state[18359:18358] == c_f_state[18359:18358];
  assign state_words_equal[330] = g_f_state[18363:18360] == c_f_state[18363:18360];
  assign state_words_equal[331] = g_f_state[18364:18364] == c_f_state[18364:18364];
  assign state_words_equal[332] = g_f_state[18365:18365] == c_f_state[18365:18365];
  assign state_words_equal[333] = g_f_state[18366:18366] == c_f_state[18366:18366];
  assign state_words_equal[334] = g_f_state[18367:18367] == c_f_state[18367:18367];
  assign state_words_equal[335] = g_f_state[18485:18368] == c_f_state[18485:18368];
  assign state_words_equal[336] = g_f_state[18603:18486] == c_f_state[18603:18486];
  assign state_words_equal[337] = g_f_state[18721:18604] == c_f_state[18721:18604];
  assign state_words_equal[338] = g_f_state[18839:18722] == c_f_state[18839:18722];
  assign state_words_equal[339] = g_f_state[18957:18840] == c_f_state[18957:18840];
  assign state_words_equal[340] = g_f_state[19075:18958] == c_f_state[19075:18958];
  assign state_words_equal[341] = g_f_state[19193:19076] == c_f_state[19193:19076];
  assign state_words_equal[342] = g_f_state[19311:19194] == c_f_state[19311:19194];
  assign state_words_equal[343] = g_f_state[19312:19312] == c_f_state[19312:19312];
  assign state_words_equal[344] = g_f_state[19376:19313] == c_f_state[19376:19313];
  assign state_words_equal[345] = g_f_state[19440:19377] == c_f_state[19440:19377];
  assign state_words_equal[346] = g_f_state[19445:19441] == c_f_state[19445:19441];
  assign state_words_equal[347] = g_f_state[19448:19446] == c_f_state[19448:19446];
  assign state_words_equal[348] = g_f_state[19449:19449] == c_f_state[19449:19449];
  assign state_words_equal[349] = g_f_state[19450:19450] == c_f_state[19450:19450];
  assign state_words_equal[350] = g_f_state[19458:19451] == c_f_state[19458:19451];
  assign state_words_equal[351] = g_f_state[19460:19459] == c_f_state[19460:19459];
  assign state_words_equal[352] = g_f_state[19461:19461] == c_f_state[19461:19461];
  assign state_words_equal[353] = g_f_state[19462:19462] == c_f_state[19462:19462];
  assign state_words_equal[354] = g_f_state[19463:19463] == c_f_state[19463:19463];
  assign state_words_equal[355] = g_f_state[19475:19464] == c_f_state[19475:19464];
  assign state_words_equal[356] = g_f_state[19476:19476] == c_f_state[19476:19476];
  assign state_words_equal[357] = g_f_state[19477:19477] == c_f_state[19477:19477];
  assign state_words_equal[358] = g_f_state[19478:19478] == c_f_state[19478:19478];
  assign state_words_equal[359] = g_f_state[19479:19479] == c_f_state[19479:19479];
  assign state_words_equal[360] = g_f_state[19480:19480] == c_f_state[19480:19480];
  assign state_words_equal[361] = g_f_state[19481:19481] == c_f_state[19481:19481];
  assign state_words_equal[362] = g_f_state[19482:19482] == c_f_state[19482:19482];
  assign state_words_equal[363] = g_f_state[19546:19483] == c_f_state[19546:19483];
  assign state_words_equal[364] = g_f_state[19547:19547] == c_f_state[19547:19547];
  assign state_words_equal[365] = g_f_state[19552:19548] == c_f_state[19552:19548];
  assign state_words_equal[366] = g_f_state[19564:19553] == c_f_state[19564:19553];
  assign state_words_equal[367] = g_f_state[19568:19565] == c_f_state[19568:19565];
  assign state_words_equal[368] = g_f_state[19571:19569] == c_f_state[19571:19569];
  assign state_words_equal[369] = g_f_state[19697:19572] == c_f_state[19697:19572];
  assign state_words_equal[370] = g_f_state[19823:19698] == c_f_state[19823:19698];
  assign state_words_equal[371] = g_f_state[19949:19824] == c_f_state[19949:19824];
  assign state_words_equal[372] = g_f_state[20075:19950] == c_f_state[20075:19950];
  assign state_words_equal[373] = g_f_state[20201:20076] == c_f_state[20201:20076];
  assign state_words_equal[374] = g_f_state[20327:20202] == c_f_state[20327:20202];
  assign state_words_equal[375] = g_f_state[20453:20328] == c_f_state[20453:20328];
  assign state_words_equal[376] = g_f_state[20579:20454] == c_f_state[20579:20454];
  assign state_words_equal[377] = g_f_state[20705:20580] == c_f_state[20705:20580];
  assign state_words_equal[378] = g_f_state[20831:20706] == c_f_state[20831:20706];
  assign state_words_equal[379] = g_f_state[20957:20832] == c_f_state[20957:20832];
  assign state_words_equal[380] = g_f_state[21083:20958] == c_f_state[21083:20958];
  assign state_words_equal[381] = g_f_state[21209:21084] == c_f_state[21209:21084];
  assign state_words_equal[382] = g_f_state[21335:21210] == c_f_state[21335:21210];
  assign state_words_equal[383] = g_f_state[21461:21336] == c_f_state[21461:21336];
  assign state_words_equal[384] = g_f_state[21587:21462] == c_f_state[21587:21462];
  assign state_words_equal[385] = g_f_state[21592:21588] == c_f_state[21592:21588];
  assign state_words_equal[386] = g_f_state[21656:21593] == c_f_state[21656:21593];
  assign state_words_equal[387] = g_f_state[21720:21657] == c_f_state[21720:21657];
  assign state_words_equal[388] = g_f_state[21726:21721] == c_f_state[21726:21721];
  assign state_words_equal[389] = g_f_state[21732:21727] == c_f_state[21732:21727];
  assign state_words_equal[390] = g_f_state[21762:21733] == c_f_state[21762:21733];
  assign state_words_equal[391] = g_f_state[21792:21763] == c_f_state[21792:21763];
  gold u_gold (
      .i_clk(i_clk),
      .i_rst_n(i_rst_n),
      .i_intent_1(i_intent_1),
      .i_issue_cdb_valid(i_issue_cdb_valid),
      .i_issue_cdb_tag(i_issue_cdb_tag),
      .i_issue_cdb_2_valid(i_issue_cdb_2_valid),
      .i_issue_cdb_2_tag(i_issue_cdb_2_tag),
      .i_issue_cdb_tag_bank(i_issue_cdb_tag_bank),
      .i_issue_cdb_2_tag_bank(i_issue_cdb_2_tag_bank),
      .i_repair_valid_1(i_repair_valid_1),
      .i_repair_tag_1(i_repair_tag_1),
      .i_repair_value_1(i_repair_value_1),
      .i_repair_valid_2(i_repair_valid_2),
      .i_repair_tag_2(i_repair_tag_2),
      .i_repair_value_2(i_repair_value_2),
      .i_repair_valid_3(i_repair_valid_3),
      .i_repair_tag_3(i_repair_tag_3),
      .i_repair_value_3(i_repair_value_3),
      .i_repair_valid_4(i_repair_valid_4),
      .i_repair_tag_4(i_repair_tag_4),
      .i_repair_value_4(i_repair_value_4),
      .i_repair_valid_5(i_repair_valid_5),
      .i_repair_tag_5(i_repair_tag_5),
      .i_repair_value_5(i_repair_value_5),
      .i_repair_valid_6(i_repair_valid_6),
      .i_repair_tag_6(i_repair_tag_6),
      .i_repair_value_6(i_repair_value_6),
      .i_fu_ready(i_fu_ready),
      .i_divider_busy(i_divider_busy),
      .i_fwd_wake_valid(i_fwd_wake_valid),
      .i_fwd_wake_tag(i_fwd_wake_tag),
      .i_fwd_value(i_fwd_value),
      .i_b2b_value(i_b2b_value),
      .i_b2b_value_2(i_b2b_value_2),
      .i_b2b_lane_valid(i_b2b_lane_valid),
      .i_b2b_lane_tag(i_b2b_lane_tag),
      .i_fu_ready_2(i_fu_ready_2),
      .i_pre_issue_raw_valid(i_pre_issue_raw_valid),
      .i_pre_issue_raw_tags(i_pre_issue_raw_tags),
      .i_flush_en(i_flush_en),
      .i_flush_tag(i_flush_tag),
      .i_rob_head_tag(i_rob_head_tag),
      .i_flush_all(i_flush_all),
      .i_head_query_tag(i_head_query_tag),
      .i_dispatch(i_dispatch),
      .i_dispatch_2(i_dispatch_2),
      .i_cdb(i_cdb),
      .i_cdb_2(i_cdb_2),
      .i_dispatch_cdb_2_valid(i_dispatch_cdb_2_valid),
      .i_dispatch_cdb_2_tag(i_dispatch_cdb_2_tag),
      .o_full(g_o_full),
      .o_full_for_2(g_o_full_for_2),
      .i_b2b_allow(i_b2b_allow),
      .i_b2b_allow_next(i_b2b_allow_next),
      .i_b2b_lane_admitted(i_b2b_lane_admitted),
      .o_b2b_lane_admitted(g_o_b2b_lane_admitted),
      .o_b2b_lane_valid(g_o_b2b_lane_valid),
      .o_b2b_lane_tag(g_o_b2b_lane_tag),
      .o_issue_writes_cdb_hint(g_o_issue_writes_cdb_hint),
      .o_branch_predicate_tag(g_o_branch_predicate_tag),
      .o_issue_is_jalr(g_o_issue_is_jalr),
      .o_issue_staged(g_o_issue_staged),
      .o_issue_2_staged(g_o_issue_2_staged),
      .o_issue_writes_cdb_hint_2(g_o_issue_writes_cdb_hint_2),
      .o_issue_shift_amount_2(g_o_issue_shift_amount_2),
      .o_next_issue_valid(g_o_next_issue_valid),
      .o_next_issue_is_sc(g_o_next_issue_is_sc),
      .o_next_issue_needs_lq(g_o_next_issue_needs_lq),
      .o_pre_issue_rob_tag(g_o_pre_issue_rob_tag),
      .o_pre_issue_rob_tags(g_o_pre_issue_rob_tags),
      .o_pre_issue_sel(g_o_pre_issue_sel),
      .o_pre_issue_ready(g_o_pre_issue_ready),
      .o_pre_issue_entry_tags(g_o_pre_issue_entry_tags),
      .o_pre_issue_needs_lq(g_o_pre_issue_needs_lq),
      .o_empty(g_o_empty),
      .o_count(g_o_count),
      .o_has_fp_store(g_o_has_fp_store),
      .o_head_query_in_rs(g_o_head_query_in_rs),
      .o_head_query_rs_ready(g_o_head_query_rs_ready),
      .o_head_query_in_stage2(g_o_head_query_in_stage2),
      .o_perf_two_ready_one_issued(g_o_perf_two_ready_one_issued),
      .o_issue(g_o_issue),
      .o_issue_2(g_o_issue_2),
      .f_state(g_f_state),
      .f_valid(g_f_valid),
      .f_hint(g_f_hint),
      .f_branch(g_f_branch),
      .f_opcode(g_f_opcode),
      .f_lane0(g_f_lane0),
      .f_lane1(g_f_lane1),
      .f_normal(g_f_normal),
      .f_lower(g_f_lower),
      .f_choice_hint(g_f_choice_hint),
      .f_choice_valid(g_f_choice_valid),
      .f_issue_mask(g_f_issue_mask),
      .f_issue_mask2(g_f_issue_mask2),
      .f_next_valid(g_f_next_valid),
      .f_count_next(g_f_count_next),
      .f_pending(g_f_pending),
      .f_b2b(g_f_b2b),
      .f_fire(g_f_fire),
      .f_stage_hint(g_f_stage_hint)
  );
  gate u_gate (
      .i_clk(i_clk),
      .i_rst_n(i_rst_n),
      .i_intent_1(i_intent_1),
      .i_issue_cdb_valid(i_issue_cdb_valid),
      .i_issue_cdb_tag(i_issue_cdb_tag),
      .i_issue_cdb_2_valid(i_issue_cdb_2_valid),
      .i_issue_cdb_2_tag(i_issue_cdb_2_tag),
      .i_issue_cdb_tag_bank(i_issue_cdb_tag_bank),
      .i_issue_cdb_2_tag_bank(i_issue_cdb_2_tag_bank),
      .i_repair_valid_1(i_repair_valid_1),
      .i_repair_tag_1(i_repair_tag_1),
      .i_repair_value_1(i_repair_value_1),
      .i_repair_valid_2(i_repair_valid_2),
      .i_repair_tag_2(i_repair_tag_2),
      .i_repair_value_2(i_repair_value_2),
      .i_repair_valid_3(i_repair_valid_3),
      .i_repair_tag_3(i_repair_tag_3),
      .i_repair_value_3(i_repair_value_3),
      .i_repair_valid_4(i_repair_valid_4),
      .i_repair_tag_4(i_repair_tag_4),
      .i_repair_value_4(i_repair_value_4),
      .i_repair_valid_5(i_repair_valid_5),
      .i_repair_tag_5(i_repair_tag_5),
      .i_repair_value_5(i_repair_value_5),
      .i_repair_valid_6(i_repair_valid_6),
      .i_repair_tag_6(i_repair_tag_6),
      .i_repair_value_6(i_repair_value_6),
      .i_fu_ready(i_fu_ready),
      .i_divider_busy(i_divider_busy),
      .i_fwd_wake_valid(i_fwd_wake_valid),
      .i_fwd_wake_tag(i_fwd_wake_tag),
      .i_fwd_value(i_fwd_value),
      .i_b2b_value(i_b2b_value),
      .i_b2b_value_2(i_b2b_value_2),
      .i_b2b_lane_valid(i_b2b_lane_valid),
      .i_b2b_lane_tag(i_b2b_lane_tag),
      .i_fu_ready_2(i_fu_ready_2),
      .i_pre_issue_raw_valid(i_pre_issue_raw_valid),
      .i_pre_issue_raw_tags(i_pre_issue_raw_tags),
      .i_flush_en(i_flush_en),
      .i_flush_tag(i_flush_tag),
      .i_rob_head_tag(i_rob_head_tag),
      .i_flush_all(i_flush_all),
      .i_head_query_tag(i_head_query_tag),
      .i_dispatch(i_dispatch),
      .i_dispatch_2(i_dispatch_2),
      .i_cdb(i_cdb),
      .i_cdb_2(i_cdb_2),
      .i_dispatch_cdb_2_valid(i_dispatch_cdb_2_valid),
      .i_dispatch_cdb_2_tag(i_dispatch_cdb_2_tag),
      .o_full(c_o_full),
      .o_full_for_2(c_o_full_for_2),
      .i_b2b_allow(i_b2b_allow),
      .i_b2b_allow_next(i_b2b_allow_next),
      .i_b2b_lane_admitted(i_b2b_lane_admitted),
      .o_b2b_lane_admitted(c_o_b2b_lane_admitted),
      .o_b2b_lane_valid(c_o_b2b_lane_valid),
      .o_b2b_lane_tag(c_o_b2b_lane_tag),
      .o_issue_writes_cdb_hint(c_o_issue_writes_cdb_hint),
      .o_branch_predicate_tag(c_o_branch_predicate_tag),
      .o_issue_is_jalr(c_o_issue_is_jalr),
      .o_issue_staged(c_o_issue_staged),
      .o_issue_2_staged(c_o_issue_2_staged),
      .o_issue_writes_cdb_hint_2(c_o_issue_writes_cdb_hint_2),
      .o_issue_shift_amount_2(c_o_issue_shift_amount_2),
      .o_next_issue_valid(c_o_next_issue_valid),
      .o_next_issue_is_sc(c_o_next_issue_is_sc),
      .o_next_issue_needs_lq(c_o_next_issue_needs_lq),
      .o_pre_issue_rob_tag(c_o_pre_issue_rob_tag),
      .o_pre_issue_rob_tags(c_o_pre_issue_rob_tags),
      .o_pre_issue_sel(c_o_pre_issue_sel),
      .o_pre_issue_ready(c_o_pre_issue_ready),
      .o_pre_issue_entry_tags(c_o_pre_issue_entry_tags),
      .o_pre_issue_needs_lq(c_o_pre_issue_needs_lq),
      .o_empty(c_o_empty),
      .o_count(c_o_count),
      .o_has_fp_store(c_o_has_fp_store),
      .o_head_query_in_rs(c_o_head_query_in_rs),
      .o_head_query_rs_ready(c_o_head_query_rs_ready),
      .o_head_query_in_stage2(c_o_head_query_in_stage2),
      .o_perf_two_ready_one_issued(c_o_perf_two_ready_one_issued),
      .o_issue(c_o_issue),
      .o_issue_2(c_o_issue_2),
      .f_state(c_f_state),
      .f_valid(c_f_valid),
      .f_hint(c_f_hint),
      .f_branch(c_f_branch),
      .f_opcode(c_f_opcode),
      .f_lane0(c_f_lane0),
      .f_lane1(c_f_lane1),
      .f_normal(c_f_normal),
      .f_lower(c_f_lower),
      .f_choice_hint(c_f_choice_hint),
      .f_choice_valid(c_f_choice_valid),
      .f_issue_mask(c_f_issue_mask),
      .f_issue_mask2(c_f_issue_mask2),
      .f_next_valid(c_f_next_valid),
      .f_count_next(c_f_count_next),
      .f_pending(c_f_pending),
      .f_b2b(c_f_b2b),
      .f_fire(c_f_fire),
      .f_stage_hint(c_f_stage_hint)
  );
  function automatic logic conditional_branch(input logic [7:0] op);
    case (op)
      riscv_pkg::BEQ, riscv_pkg::BNE, riscv_pkg::BLT, riscv_pkg::BGE,
      riscv_pkg::BLTU, riscv_pkg::BGEU:
      conditional_branch = 1'b1;
      default: conditional_branch = 1'b0;
    endcase
  endfunction
  function automatic logic branch_class(input logic [7:0] op);
    branch_class = conditional_branch(op) || op == riscv_pkg::JAL || op == riscv_pkg::JALR;
  endfunction
  function automatic logic [4:0] occupied(input logic [15:0] rows);
    occupied = '0;
    for (int e = 0; e < 16; e++) occupied = occupied + {4'b0, rows[e]};
  endfunction
  reg past_valid = 1'b0;
  // Reset controls for one edge while preserving arbitrary paired payload.
  // Every input, including reset and FU readiness, is free after that edge.
  initial assume (!i_rst_n && !i_fu_ready && !i_fu_ready_2);
  // Unreset payload and memory state starts identically, with no chosen data.
  initial assume (g_f_state == c_f_state);
  initial assume (&state_words_equal);
  always @(posedge i_clk) past_valid <= 1'b1;
  always_comb begin
    // This harness bit is set unconditionally by the first edge. Stating
    // that fact keeps induction's prior state free of an extra transition.
    p_started : assert (past_valid || $initstate);
    // Dispatch's capacity and intent contract permits speculative writes when
    // admission is blocked and stale packets during a full flush. Partial
    // recovery cancels admission while preserving the registered intent.
    if (i_rst_n && i_flush_en && !i_flush_all) assume (!d0.valid && !d1.valid);
    if (i_rst_n && !i_flush_all && !i_flush_en) begin
      assume (!d0.valid || (!g_o_full && i_intent_1));
      assume (!d1.valid || (!g_o_full && (i_intent_1 == d0.valid)));
      assume (!(d0.valid && d1.valid) || !g_o_full_for_2);
    end
    if (past_valid) begin
      p_g_occupancy : assert (g_o_count == occupied(g_f_valid));
      p_c_occupancy : assert (c_o_count == occupied(c_f_valid));
      p_g_capacity : assert (g_o_full == (g_o_count == 5'd16));
      p_c_capacity : assert (c_o_full == (c_o_count == 5'd16));
      p_g_pair_capacity : assert (g_o_full_for_2 == (g_o_count >= 5'd15));
      p_c_pair_capacity : assert (c_o_full_for_2 == (c_o_count >= 5'd15));
      p_o_full : assert (g_o_full == c_o_full);
      p_o_full_for_2 : assert (g_o_full_for_2 == c_o_full_for_2);
      p_o_b2b_lane_valid : assert (g_o_b2b_lane_valid == c_o_b2b_lane_valid);
      p_o_b2b_lane_admitted : assert (g_o_b2b_lane_admitted == c_o_b2b_lane_admitted);
      p_o_b2b_lane_tag : assert (g_o_b2b_lane_tag == c_o_b2b_lane_tag);
      p_o_issue_writes_cdb_hint : assert (g_o_issue_writes_cdb_hint == c_o_issue_writes_cdb_hint);
      p_o_branch_predicate_tag : assert (g_o_branch_predicate_tag == c_o_branch_predicate_tag);
      p_o_issue_is_jalr : assert (g_o_issue_is_jalr == c_o_issue_is_jalr);
      p_o_issue_staged : assert (g_o_issue_staged == c_o_issue_staged);
      p_o_issue_2_staged : assert (g_o_issue_2_staged == c_o_issue_2_staged);
      p_o_issue_writes_cdb_hint_2 :
      assert (g_o_issue_writes_cdb_hint_2 == c_o_issue_writes_cdb_hint_2);
      p_o_issue_shift_amount_2 : assert (g_o_issue_shift_amount_2 == c_o_issue_shift_amount_2);
      p_o_next_issue_valid : assert (g_o_next_issue_valid == c_o_next_issue_valid);
      p_o_next_issue_is_sc : assert (g_o_next_issue_is_sc == c_o_next_issue_is_sc);
      p_o_next_issue_needs_lq : assert (g_o_next_issue_needs_lq == c_o_next_issue_needs_lq);
      p_o_pre_issue_rob_tag : assert (g_o_pre_issue_rob_tag == c_o_pre_issue_rob_tag);
      p_o_pre_issue_rob_tags : assert (g_o_pre_issue_rob_tags == c_o_pre_issue_rob_tags);
      p_o_pre_issue_sel : assert (g_o_pre_issue_sel == c_o_pre_issue_sel);
      p_o_pre_issue_ready : assert (g_o_pre_issue_ready == c_o_pre_issue_ready);
      p_o_pre_issue_entry_tags : assert (g_o_pre_issue_entry_tags == c_o_pre_issue_entry_tags);
      p_o_pre_issue_needs_lq : assert (g_o_pre_issue_needs_lq == c_o_pre_issue_needs_lq);
      p_o_empty : assert (g_o_empty == c_o_empty);
      p_o_count : assert (g_o_count == c_o_count);
      p_o_has_fp_store : assert (g_o_has_fp_store == c_o_has_fp_store);
      p_o_head_query_in_rs : assert (g_o_head_query_in_rs == c_o_head_query_in_rs);
      p_o_head_query_rs_ready : assert (g_o_head_query_rs_ready == c_o_head_query_rs_ready);
      p_o_head_query_in_stage2 : assert (g_o_head_query_in_stage2 == c_o_head_query_in_stage2);
      p_o_perf_two_ready_one_issued :
      assert (g_o_perf_two_ready_one_issued == c_o_perf_two_ready_one_issued);
      p_o_issue : assert (g_o_issue == c_o_issue);
      p_o_issue_2 : assert (g_o_issue_2 == c_o_issue_2);
      p_f_state : assert (g_f_state == c_f_state);
      p_f_state_words : assert (&state_words_equal);
      p_f_valid : assert (g_f_valid == c_f_valid);
      p_f_hint : assert (g_f_hint == c_f_hint);
      p_f_branch : assert (g_f_branch == c_f_branch);
      p_f_opcode : assert (g_f_opcode == c_f_opcode);
      p_f_lane0 : assert (g_f_lane0 == c_f_lane0);
      p_f_lane1 : assert (g_f_lane1 == c_f_lane1);
      p_f_normal : assert (g_f_normal == c_f_normal);
      p_f_lower : assert (g_f_lower == c_f_lower);
      p_f_choice_hint : assert (g_f_choice_hint == c_f_choice_hint);
      p_f_choice_valid : assert (g_f_choice_valid == c_f_choice_valid);
      p_f_issue_mask : assert (g_f_issue_mask == c_f_issue_mask);
      p_f_issue_mask2 : assert (g_f_issue_mask2 == c_f_issue_mask2);
      p_f_next_valid : assert (g_f_next_valid == c_f_next_valid);
      p_f_count_next : assert (g_f_count_next == c_f_count_next);
      p_f_pending : assert (g_f_pending == c_f_pending);
      p_f_b2b : assert (g_f_b2b == c_f_b2b);
      p_f_fire : assert (g_f_fire == c_f_fire);
      p_f_stage_hint : assert (g_f_stage_hint == c_f_stage_hint);
      for (int e = 0; e < 16; e++) begin
        if (g_f_valid[e]) begin
          assert (g_f_branch[e] || g_f_hint[e]);
          assert (g_f_hint[e] == !conditional_branch(g_f_opcode[8*e+:8]));
          assert (g_f_branch[e] == branch_class(g_f_opcode[8*e+:8]));
        end
      end
      p_g_choice : assert (g_f_choice_hint == g_f_choice_valid);
      p_g_stage_hint : assert (!g_o_issue_2_staged || g_f_stage_hint);
      p_g_lane1 : assert (g_f_lane1 == {6{g_o_issue_2_staged}});
      p_g_lane1_hint : assert (g_f_lane1 == {6{g_o_issue_2_staged && g_f_stage_hint}});
      for (int e = 0; e < 16; e++) begin
        if (c_f_valid[e]) begin
          assert (c_f_branch[e] || c_f_hint[e]);
          assert (c_f_hint[e] == !conditional_branch(c_f_opcode[8*e+:8]));
          assert (c_f_branch[e] == branch_class(c_f_opcode[8*e+:8]));
        end
      end
      p_c_choice : assert (c_f_choice_hint == c_f_choice_valid);
      p_c_stage_hint : assert (!c_o_issue_2_staged || c_f_stage_hint);
      p_c_lane1 : assert (c_f_lane1 == {6{c_o_issue_2_staged}});
      p_c_lane1_hint : assert (c_f_lane1 == {6{c_o_issue_2_staged && c_f_stage_hint}});
    end
  end
  reg [15:0] retired_rows = '0;
  reg [31:0] pending_q = '0;
  reg [15:0] flushed_rows = '0;
  always @(posedge i_clk) begin
    if (!i_rst_n) begin
      retired_rows <= '0;
      pending_q <= '0;
      flushed_rows <= '0;
    end else begin
      retired_rows <= retired_rows | (g_f_issue_mask & {16{g_f_fire[0]}}) |
          (g_f_issue_mask2 & {16{g_f_fire[1]}}) |
          (g_f_valid & ~g_f_next_valid);
      pending_q <= g_f_pending;
      if (i_flush_en || i_flush_all) flushed_rows <= flushed_rows | (g_f_valid & ~g_f_next_valid);
    end
    if (past_valid && i_rst_n) begin
      c_lane0_consumer :
      cover (g_f_fire[0] && |(g_f_issue_mask & (g_f_b2b[63:48] | g_f_b2b[31:16])));
      c_lane1_consumer :
      cover (g_f_fire[0] && |(g_f_issue_mask & (g_f_b2b[47:32] | g_f_b2b[15:0])));
      c_both_sources :
      cover (g_f_fire[0] &&
          |(g_f_issue_mask & (g_f_b2b[63:48] | g_f_b2b[47:32]) &
              (g_f_b2b[31:16] | g_f_b2b[15:0])));
      c_held_producer :
      cover (!i_fu_ready_2 && g_o_issue_2_staged && g_f_fire[0] &&
          |(g_f_issue_mask & (g_f_b2b[47:32] | g_f_b2b[15:0])));
      c_port0_blocked : cover (!i_fu_ready && g_f_fire[1]);
      c_empty_window : cover (!(|g_f_valid[7:0]));
      c_full_window : cover (&g_f_valid[7:0]);
      c_full_station : cover (&g_f_valid);
      c_deferred_delivery :
      cover (g_f_fire[0] &&
          |(g_f_issue_mask & ((pending_q[31:16] & ~g_f_pending[31:16]) |
              (pending_q[15:0] & ~g_f_pending[15:0]))));
      c_partial_flush_collision : cover (i_flush_en && !i_flush_all && i_intent_1 && |g_f_lower);
      c_full_flush_collision : cover (i_flush_all && d1.valid && |g_f_lower);
      c_issue_allocate : cover (|g_f_fire[1:0] && |g_f_fire[3:2]);
      c_slot_reuse : cover (|(retired_rows & g_f_next_valid & ~g_f_valid));
      c_flush_reuse : cover (|(flushed_rows & g_f_next_valid & ~g_f_valid));
      c_branch_below :
      cover (g_f_fire[1] && |(g_f_branch[6:0] & g_f_lower[6:0]) && g_f_issue_mask2[7]);
    end
  end
endmodule
