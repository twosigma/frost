# Combinational assertion audit

Simulation checks that depend on combinational signals sample those signals
on the consuming clock edge. Formal-only identities can compare
combinational results directly. In the
[reservation station](../hw/rtl/cpu_and_mem/cpu/tomasulo/reservation_station/reservation_station.sv),
look for `p_primary_readiness_exact`, `p_port1_readiness_exact`,
`p_ready_choice_exact` and `p_lower_choice_exact`. The simulation and proof
forms use different sampling regions for the same identities.

## Audit record

The original inventory refers to revision `db0428f7d`. Its line numbers
identify the assertion sites in that revision. The scan covers immediate assertions in `always_comb`, `always @*`,
and `always @(*)` throughout `hw/rtl`, including proof-only branches. Each row
names the process and all assertion lines in it. It includes input contracts
whose operands arrive from independently evaluated caller logic, as well as
checks against local combinational outputs. Locally defined guard macros and
the `FROST_SIM_ASSERTIONS` alternatives are included.

Of 311 processes, 65 have simulation branches. The 61 processes with
combinational dependencies now sample at the consuming rising edge, retaining
the same expressions and conditions. Four processes compare constants or
registered copies and retain their immediate checks. The other 246 processes
are proof-only combinational branches, including helpers that already sampled
on a clock edge in simulation. Their formal views are unchanged.

Simulation reference calculations private to one assertion process are sampled
with its assertions. Shared references remain combinational so every clocked
reader samples the same settled value. In `sq_early_addr_pipeline`, the repair
priority assertions and the separate hold-reference registers both read the
repair reference bases; only the priority assertions move to the clock edge.
The cross-process audit covers all 61 converted processes in the 32 changed
RTL files. Fourteen originally contained blocking assignments, including
local loop counters. Only the two repair reference bases were read by another
clocked process; no such shared blocking assignment remains in the converted
clocked checks.
Under `FORMAL`, the original combinational reference
and assertions remain, with the original define guards. Three wrapper checks
that were already simulation-only remain excluded from formal. The wakeup
helper retains its separate formal environment contract. Simulation-only clock ports are excluded from both
formal and synthesis; no functional datapath or grant-launch expression
changes. Reset and unknown-value conditions remain as before.

Verilator 5.054 evaluated `assert final` in the same combinational evaluation
region in the reproduced grant-selector case; it failed at the same input
transition as the original immediate assertion. Edge sampling avoids depending
on deferred-immediate scheduling in this simulator. A sampled violation still
fails on the edge where consuming sequential logic would accept an incorrect
decision.

## Audit after merging main

The audit was repeated after merging `f98c76d43`, scanning all 284 tracked RTL
files, including conditional define branches and all clocked processes. The
normal simulation configurations, with and without coverage and
`FROST_SIM_ASSERTIONS`, retain only the four safe combinational assertion
processes listed above. No clocked process writes a module-scope reference
with a blocking assignment that another clocked process reads.

Main added readiness identities in `reservation_station` under
`COHERENT_RS_CONTROL_LOCAL_PROOF`. Coverage alone does not define that macro,
so those particular checks were absent from ordinary simulation. Their
reference vectors remain combinational. Simulation now checks the same
identities on every rising edge, including when the local proof macro is
explicitly enabled. The original combinational checks remain token-identical
under `FORMAL` and `SYNTHESIS`. The existing second-port selection check and
its reset guard are unchanged.

These locations refer to `f98c76d43`:

| Process | Assertion lines | Simulation checks |
| --- | --- | --- |
| `hw/rtl/cpu_and_mem/cpu/tomasulo/reservation_station/reservation_station.sv:1837` | `1838`, `1839` | `p_primary_readiness_exact`, `p_port1_readiness_exact` |
| `hw/rtl/cpu_and_mem/cpu/tomasulo/reservation_station/reservation_station.sv:2628` | `2630`, `2631` | `p_ready_choice_exact`, `p_lower_choice_exact`; the existing local-proof selector identities also sample on the edge when that macro is enabled |

The remaining local-proof-only branches are excluded from ordinary simulation;
their guards and formal checks are retained. Formal and synthesis token
identity is checked against the merged main revision across all 284 RTL files,
with other macros preserved symbolically. The reservation-station and wrapper
benches, including the INT, MEM and MUL station cases and back-to-back wakeup
suite, run with coverage enabled.

## Original audit locations

| Process (before change) | Assertion lines (before change) | Disposition |
| --- | --- | --- |
| `hw/rtl/cpu_and_mem/cpu/control/trap_unit.sv:896` | `[898, 900, 902, 904, 908, 911, 914, 917]` | Formal/proof-only combinational branch; unchanged |
| `hw/rtl/cpu_and_mem/cpu/control/trap_unit.sv:937` | `[940, 944]` | Formal/proof-only combinational branch; unchanged |
| `hw/rtl/cpu_and_mem/cpu/cpu_ooo/branch_recovery/branch_resolution.sv:262` | `[274]` | Simulation: rising edge; formal: combinational |
| `hw/rtl/cpu_and_mem/cpu/cpu_ooo/branch_recovery/branch_resolution.sv:285` | `[297, 300]` | Simulation: rising edge; formal: combinational |
| `hw/rtl/cpu_and_mem/cpu/cpu_ooo/branch_recovery/branch_resolution.sv:308` | `[321, 323, 325]` | Simulation: rising edge; formal: combinational |
| `hw/rtl/cpu_and_mem/cpu/cpu_ooo/cpu_ooo.sv:1734` | `[1745, 1764]` | Simulation: rising edge; formal: combinational |
| `hw/rtl/cpu_and_mem/cpu/cpu_ooo/cpu_ooo.sv:4257` | `[4262]` | Simulation: rising edge; formal: combinational |
| `hw/rtl/cpu_and_mem/cpu/cpu_ooo/frontend_control/decoded_bundle_queue.sv:154` | `[160]` | Simulation: rising edge; formal: combinational |
| `hw/rtl/cpu_and_mem/cpu/cpu_ooo/frontend_control/decoded_bundle_queue.sv:243` | `[246, 249, 250, 252, 253, 256]` | Formal/proof-only combinational branch; unchanged |
| `hw/rtl/cpu_and_mem/cpu/cpu_ooo/frontend_control/decoded_bundle_queue.sv:303` | `[307]` | Formal/proof-only combinational branch; unchanged |
| `hw/rtl/cpu_and_mem/cpu/cpu_ooo/frontend_control/frontend_validity_tracker.sv:141` | `[146, 148]` | Simulation: rising edge; formal: combinational |
| `hw/rtl/cpu_and_mem/cpu/cpu_ooo/memory_if/cached_tier_adapter.sv:453` | `[490, 493]` | Simulation: rising edge; formal: combinational |
| `hw/rtl/cpu_and_mem/cpu/cpu_ooo/memory_if/coherent_atomic_select.sv:34` | `[36, 37]` | Formal/proof-only combinational branch; unchanged |
| `hw/rtl/cpu_and_mem/cpu/cpu_ooo/memory_if/data_mem_request_router.sv:602` | `[612]` | Simulation: rising edge; formal: combinational |
| `hw/rtl/cpu_and_mem/cpu/cpu_ooo/memory_if/data_mem_request_router.sv:735` | `[738, 743, 748, 752, 756, 760, 763, 764, 767, 769, 770, 771, 772, 774, 776, 780, 784, 786, 791, 795, 799, 803]` | Formal/proof-only combinational branch; unchanged |
| `hw/rtl/cpu_and_mem/cpu/cpu_ooo/memory_if/data_mem_request_router.sv:946` | `[949]` | Simulation: rising edge; formal: combinational |
| `hw/rtl/cpu_and_mem/cpu/cpu_ooo/recovery/ex_comb_synthesizer.sv:242` | `[244, 254, 255, 257]` | Simulation: rising edge; formal: combinational |
| `hw/rtl/cpu_and_mem/cpu/csr/csr_file.sv:1147` | `[1150, 1156]` | Simulation: rising edge; formal: combinational |
| `hw/rtl/cpu_and_mem/cpu/csr/csr_file.sv:1164` | `[1224, 1229]` | Simulation: rising edge; formal: combinational |
| `hw/rtl/cpu_and_mem/cpu/csr/csr_file.sv:4005` | `[4007, 4008, 4009, 4018, 4019, 4026, 4027, 4029, 4030, 4031, 4032, 4033, 4034, 4035, 4036, 4037, 4038, 4039, 4040, 4041, 4042, 4043, 4044, 4045, 4046, 4049, 4050, 4051, 4052, 4053, 4054, 4055, 4056, 4057, 4058, 4059, 4060, 4061, 4062, 4063, 4064, 4065, 4066, 4067, 4068, 4069, 4070, 4071, 4072, 4073, 4074, 4075, 4076, 4077, 4078, 4079, 4080, 4081, 4082]` | Formal/proof-only combinational branch; unchanged |
| `hw/rtl/cpu_and_mem/cpu/ex_stage/alu/alu.sv:510` | `[514, 520, 526, 532, 538, 544, 550, 556, 562, 568, 574, 580, 586, 592, 598, 604, 610, 616, 622]` | Static parameter identities |
| `hw/rtl/cpu_and_mem/cpu/ex_stage/alu/alu.sv:625` | `[630, 633, 635, 643, 646, 648]` | Simulation: rising edge; formal: combinational |
| `hw/rtl/cpu_and_mem/cpu/id_stage/id_stage.sv:425` | `[438]` | Simulation: rising edge; formal: combinational |
| `hw/rtl/cpu_and_mem/cpu/id_stage/id_stage.sv:994` | `[1008]` | Simulation: rising edge; formal: combinational |
| `hw/rtl/cpu_and_mem/cpu/if_stage/branch_prediction/backing_btb.sv:987` | `[989, 992, 995]` | Formal/proof-only combinational branch; unchanged |
| `hw/rtl/cpu_and_mem/cpu/if_stage/branch_prediction/backing_btb.sv:1005` | `[1007, 1010, 1016, 1020, 1026, 1033, 1036, 1040, 1045, 1046, 1049, 1054]` | Formal/proof-only combinational branch; unchanged |
| `hw/rtl/cpu_and_mem/cpu/if_stage/branch_prediction/ittage_predictor.sv:449` | `[452]` | Simulation: rising edge; formal: combinational |
| `hw/rtl/cpu_and_mem/cpu/if_stage/branch_prediction/return_address_stack.sv:275` | `[281, 282, 283]` | Formal/proof-only combinational branch; unchanged |
| `hw/rtl/cpu_and_mem/cpu/if_stage/branch_prediction/return_address_stack.sv:290` | `[292, 294, 295]` | Formal/proof-only combinational branch; unchanged |
| `hw/rtl/cpu_and_mem/cpu/if_stage/branch_prediction/return_address_stack.sv:316` | `[318, 320, 322]` | Formal/proof-only combinational branch; unchanged |
| `hw/rtl/cpu_and_mem/cpu/if_stage/fetch_parcel_queue.sv:597` | `[599, 601, 603, 605, 619, 622, 628, 631, 635, 638]` | Formal/proof-only combinational branch; unchanged |
| `hw/rtl/cpu_and_mem/cpu/if_stage/fetch_parcel_queue.sv:646` | `[649, 651, 653]` | Formal/proof-only combinational branch; unchanged |
| `hw/rtl/cpu_and_mem/cpu/if_stage/fetch_parcel_queue.sv:659` | `[664, 670]` | Formal/proof-only combinational branch; unchanged |
| `hw/rtl/cpu_and_mem/cpu/if_stage/if_stage.sv:2661` | `[2664, 2667, 2670, 2673, 2676, 2678, 2680, 2683, 2685, 2690, 2701, 2711, 2716, 2718]` | Formal/proof-only combinational branch; unchanged |
| `hw/rtl/cpu_and_mem/cpu/if_stage/if_stage.sv:2724` | `[2726]` | Formal/proof-only combinational branch; unchanged |
| `hw/rtl/cpu_and_mem/cpu/if_stage/if_stage.sv:2759` | `[2761, 2763, 2764, 2765]` | Formal/proof-only combinational branch; unchanged |
| `hw/rtl/cpu_and_mem/cpu/if_stage/if_stage.sv:2833` | `[2843, 2845, 2850, 2851, 2857, 2860, 2867, 2871]` | Formal/proof-only combinational branch; unchanged |
| `hw/rtl/cpu_and_mem/cpu/mmu/dmmu.sv:887` | `[889, 891]` | Formal/proof-only combinational branch; unchanged |
| `hw/rtl/cpu_and_mem/cpu/mmu/dmmu.sv:1301` | `[1305, 1307, 1308, 1309, 1313, 1327, 1328, 1331]` | Formal/proof-only combinational branch; unchanged |
| `hw/rtl/cpu_and_mem/cpu/mmu/dmmu.sv:1336` | `[1343]` | Formal/proof-only combinational branch; unchanged |
| `hw/rtl/cpu_and_mem/cpu/mmu/immu.sv:486` | `[493]` | Simulation: rising edge; formal: combinational |
| `hw/rtl/cpu_and_mem/cpu/mmu/immu.sv:574` | `[580, 587, 589]` | Simulation: rising edge; formal: combinational |
| `hw/rtl/cpu_and_mem/cpu/mmu/immu.sv:799` | `[840, 841, 842, 843, 844]` | Formal/proof-only combinational branch; unchanged |
| `hw/rtl/cpu_and_mem/cpu/mmu/immu.sv:1005` | `[1019, 1020, 1021, 1023, 1027, 1029, 1031]` | Simulation: rising edge; formal: combinational |
| `hw/rtl/cpu_and_mem/cpu/mmu/walk_request_select.sv:110` | `[113, 114, 115, 116, 119, 122]` | Formal/proof-only combinational branch; unchanged |
| `hw/rtl/cpu_and_mem/cpu/pd_stage/pd_stage.sv:2029` | `[2032, 2035, 2039, 2047, 2048, 2049, 2050, 2052, 2054, 2057, 2060]` | Formal/proof-only combinational branch; unchanged |
| `hw/rtl/cpu_and_mem/cpu/pd_stage/pd_stage.sv:2155` | `[2162, 2169, 2176, 2183, 2194, 2199, 2203, 2220, 2227, 2231, 2236, 2241, 2247, 2250, 2252, 2255, 2262, 2269, 2270, 2272, 2297, 2299, 2303, 2307, 2313, 2317, 2321, 2329, 2332, 2338, 2341]` | Formal/proof-only combinational branch; unchanged |
| `hw/rtl/cpu_and_mem/cpu/tomasulo/cdb_arbiter/cdb_arbiter.sv:482` | `[483, 484, 485, 486, 487, 488, 489, 490, 491, 495, 504, 507, 510, 512, 514, 526, 535, 538, 541, 543, 545]` | Formal/proof-only combinational branch; unchanged |
| `hw/rtl/cpu_and_mem/cpu/tomasulo/cdb_arbiter/cdb_arbiter.sv:556` | `[557, 558, 559, 560, 562, 563, 566, 569, 574, 580]` | Formal/proof-only combinational branch; unchanged |
| `hw/rtl/cpu_and_mem/cpu/tomasulo/dispatch/dispatch.sv:982` | `[983]` | Formal/proof-only combinational branch; unchanged |
| `hw/rtl/cpu_and_mem/cpu/tomasulo/dispatch/dispatch.sv:1024` | `[1027, 1028, 1030]` | Formal/proof-only combinational branch; unchanged |
| `hw/rtl/cpu_and_mem/cpu/tomasulo/dispatch/dispatch.sv:1045` | `[1053, 1057, 1059, 1061, 1063, 1066, 1077, 1084, 1086, 1090, 1092]` | Formal/proof-only combinational branch; unchanged |
| `hw/rtl/cpu_and_mem/cpu/tomasulo/dispatch/dispatch.sv:1971` | `[1977, 1988]` | Simulation: rising edge; formal: combinational |
| `hw/rtl/cpu_and_mem/cpu/tomasulo/dispatch/dispatch.sv:2002` | `[2030, 2036]` | Simulation: rising edge; formal: combinational |
| `hw/rtl/cpu_and_mem/cpu/tomasulo/dispatch/dispatch.sv:2164` | `[2166, 2168]` | Formal/proof-only combinational branch; unchanged |
| `hw/rtl/cpu_and_mem/cpu/tomasulo/fu_cdb_adapter/fu_cdb_adapter.sv:129` | `[137]` | Formal/proof-only combinational branch; unchanged |
| `hw/rtl/cpu_and_mem/cpu/tomasulo/fu_cdb_adapter/fu_cdb_adapter.sv:285` | `[287]` | Formal/proof-only combinational branch; unchanged |
| `hw/rtl/cpu_and_mem/cpu/tomasulo/fu_cdb_adapter/fu_cdb_adapter.sv:292` | `[294]` | Formal/proof-only combinational branch; unchanged |
| `hw/rtl/cpu_and_mem/cpu/tomasulo/fu_cdb_adapter/fu_cdb_adapter.sv:300` | `[302, 304, 309]` | Formal/proof-only combinational branch; unchanged |
| `hw/rtl/cpu_and_mem/cpu/tomasulo/fu_cdb_adapter/fu_cdb_adapter.sv:315` | `[317, 320]` | Formal/proof-only combinational branch; unchanged |
| `hw/rtl/cpu_and_mem/cpu/tomasulo/fu_cdb_adapter/fu_cdb_adapter.sv:333` | `[334]` | Formal/proof-only combinational branch; unchanged |
| `hw/rtl/cpu_and_mem/cpu/tomasulo/fu_cdb_adapter/fu_cdb_adapter.sv:396` | `[398]` | Formal/proof-only combinational branch; unchanged |
| `hw/rtl/cpu_and_mem/cpu/tomasulo/fu_cdb_adapter/fu_cdb_adapter.sv:403` | `[405]` | Formal/proof-only combinational branch; unchanged |
| `hw/rtl/cpu_and_mem/cpu/tomasulo/fu_cdb_adapter/fu_cdb_adapter.sv:541` | `[543]` | Formal/proof-only combinational branch; unchanged |
| `hw/rtl/cpu_and_mem/cpu/tomasulo/fu_shims/fp_shim.sv:304` | `[306, 307]` | Formal/proof-only combinational branch; unchanged |
| `hw/rtl/cpu_and_mem/cpu/tomasulo/fu_shims/fp_shim.sv:345` | `[347]` | Formal/proof-only combinational branch; unchanged |
| `hw/rtl/cpu_and_mem/cpu/tomasulo/fu_shims/fp_shim.sv:356` | `[358]` | Formal/proof-only combinational branch; unchanged |
| `hw/rtl/cpu_and_mem/cpu/tomasulo/fu_shims/fp_shim.sv:364` | `[366, 367, 368]` | Formal/proof-only combinational branch; unchanged |
| `hw/rtl/cpu_and_mem/cpu/tomasulo/fu_shims/fp_shim.sv:631` | `[633, 635, 636, 637, 638]` | Formal/proof-only combinational branch; unchanged |
| `hw/rtl/cpu_and_mem/cpu/tomasulo/fu_shims/fp_shim.sv:652` | `[655, 656]` | Formal/proof-only combinational branch; unchanged |
| `hw/rtl/cpu_and_mem/cpu/tomasulo/fu_shims/fp_shim.sv:687` | `[690, 694]` | Formal/proof-only combinational branch; unchanged |
| `hw/rtl/cpu_and_mem/cpu/tomasulo/fu_shims/fp_shim.sv:714` | `[715]` | Formal/proof-only combinational branch; unchanged |
| `hw/rtl/cpu_and_mem/cpu/tomasulo/fu_shims/fp_shim.sv:749` | `[751, 752, 753, 754, 755, 756, 757]` | Formal/proof-only combinational branch; unchanged |
| `hw/rtl/cpu_and_mem/cpu/tomasulo/fu_shims/int_alu_shim.sv:163` | `[168, 178, 183]` | Simulation: rising edge; formal: combinational |
| `hw/rtl/cpu_and_mem/cpu/tomasulo/load_queue/coherent_l0_flags.sv:110` | `[115]` | Formal/proof-only combinational branch; unchanged |
| `hw/rtl/cpu_and_mem/cpu/tomasulo/load_queue/coherent_lq_address_store.sv:63` | `[68, 69, 71, 72]` | Formal/proof-only combinational branch; unchanged |
| `hw/rtl/cpu_and_mem/cpu/tomasulo/load_queue/coherent_lq_candidate_select.sv:52` | `[58]` | Formal/proof-only combinational branch; unchanged |
| `hw/rtl/cpu_and_mem/cpu/tomasulo/load_queue/coherent_lq_issue_selector.sv:343` | `[348, 350, 352, 354]` | Formal/proof-only combinational branch; unchanged |
| `hw/rtl/cpu_and_mem/cpu/tomasulo/load_queue/load_queue.sv:1152` | `[1153, 1154]` | Formal/proof-only combinational branch; unchanged |
| `hw/rtl/cpu_and_mem/cpu/tomasulo/load_queue/load_queue.sv:1360` | `[1361]` | Formal/proof-only combinational branch; unchanged |
| `hw/rtl/cpu_and_mem/cpu/tomasulo/load_queue/load_queue.sv:1372` | `[1373]` | Formal/proof-only combinational branch; unchanged |
| `hw/rtl/cpu_and_mem/cpu/tomasulo/load_queue/load_queue.sv:1781` | `[1786, 1787, 1788, 1789, 1791]` | Formal/proof-only combinational branch; unchanged |
| `hw/rtl/cpu_and_mem/cpu/tomasulo/load_queue/load_queue.sv:2009` | `[2017, 2020, 2023, 2024]` | Formal/proof-only combinational branch; unchanged |
| `hw/rtl/cpu_and_mem/cpu/tomasulo/load_queue/load_queue.sv:2144` | `[2149, 2151, 2154]` | Formal/proof-only combinational branch; unchanged |
| `hw/rtl/cpu_and_mem/cpu/tomasulo/load_queue/load_queue.sv:2202` | `[2203]` | Simulation: rising edge; formal: combinational |
| `hw/rtl/cpu_and_mem/cpu/tomasulo/load_queue/load_queue.sv:2381` | `[2386]` | Formal/proof-only combinational branch; unchanged |
| `hw/rtl/cpu_and_mem/cpu/tomasulo/load_queue/load_queue.sv:2406` | `[2411]` | Formal/proof-only combinational branch; unchanged |
| `hw/rtl/cpu_and_mem/cpu/tomasulo/load_queue/load_queue.sv:2416` | `[2417]` | Formal/proof-only combinational branch; unchanged |
| `hw/rtl/cpu_and_mem/cpu/tomasulo/load_queue/load_queue.sv:2551` | `[2556, 2560]` | Formal/proof-only combinational branch; unchanged |
| `hw/rtl/cpu_and_mem/cpu/tomasulo/load_queue/load_queue.sv:2583` | `[2588, 2589]` | Formal/proof-only combinational branch; unchanged |
| `hw/rtl/cpu_and_mem/cpu/tomasulo/load_queue/load_queue.sv:2630` | `[2635, 2640]` | Formal/proof-only combinational branch; unchanged |
| `hw/rtl/cpu_and_mem/cpu/tomasulo/load_queue/load_queue.sv:2665` | `[2670]` | Formal/proof-only combinational branch; unchanged |
| `hw/rtl/cpu_and_mem/cpu/tomasulo/load_queue/load_queue.sv:2682` | `[2683, 2688, 2693, 2697]` | Simulation: rising edge; formal: combinational |
| `hw/rtl/cpu_and_mem/cpu/tomasulo/load_queue/load_queue.sv:2712` | `[2713, 2716]` | Formal/proof-only combinational branch; unchanged |
| `hw/rtl/cpu_and_mem/cpu/tomasulo/load_queue/load_queue.sv:2977` | `[2978, 2979, 2980, 2985, 2989]` | Simulation: rising edge; formal: combinational |
| `hw/rtl/cpu_and_mem/cpu/tomasulo/load_queue/load_queue.sv:3035` | `[3041, 3044, 3045, 3047]` | Formal/proof-only combinational branch; unchanged |
| `hw/rtl/cpu_and_mem/cpu/tomasulo/load_queue/load_queue.sv:3131` | `[3133, 3134, 3140]` | Simulation: rising edge; formal: combinational |
| `hw/rtl/cpu_and_mem/cpu/tomasulo/load_queue/load_queue.sv:3170` | `[3170]` | Formal/proof-only combinational branch; unchanged |
| `hw/rtl/cpu_and_mem/cpu/tomasulo/load_queue/load_queue.sv:3328` | `[3329, 3335, 3336]` | Formal/proof-only combinational branch; unchanged |
| `hw/rtl/cpu_and_mem/cpu/tomasulo/load_queue/load_queue.sv:3367` | `[3372, 3375]` | Formal/proof-only combinational branch; unchanged |
| `hw/rtl/cpu_and_mem/cpu/tomasulo/load_queue/load_queue.sv:3414` | `[3419]` | Formal/proof-only combinational branch; unchanged |
| `hw/rtl/cpu_and_mem/cpu/tomasulo/load_queue/load_queue.sv:3443` | `[3444, 3445]` | Simulation: rising edge; formal: combinational |
| `hw/rtl/cpu_and_mem/cpu/tomasulo/load_queue/load_queue.sv:3450` | `[3452]` | Formal/proof-only combinational branch; unchanged |
| `hw/rtl/cpu_and_mem/cpu/tomasulo/load_queue/load_queue.sv:3610` | `[3612]` | Formal/proof-only combinational branch; unchanged |
| `hw/rtl/cpu_and_mem/cpu/tomasulo/load_queue/load_queue.sv:3790` | `[3793]` | Formal/proof-only combinational branch; unchanged |
| `hw/rtl/cpu_and_mem/cpu/tomasulo/load_queue/load_queue.sv:3819` | `[3824]` | Formal/proof-only combinational branch; unchanged |
| `hw/rtl/cpu_and_mem/cpu/tomasulo/load_queue/load_queue.sv:3986` | `[3987, 3988]` | Formal/proof-only combinational branch; unchanged |
| `hw/rtl/cpu_and_mem/cpu/tomasulo/load_queue/load_queue.sv:4092` | `[4097]` | Formal/proof-only combinational branch; unchanged |
| `hw/rtl/cpu_and_mem/cpu/tomasulo/load_queue/load_queue.sv:4988` | `[4998, 4999]` | Formal/proof-only combinational branch; unchanged |
| `hw/rtl/cpu_and_mem/cpu/tomasulo/load_queue/load_queue.sv:5050` | `[5055]` | Simulation: rising edge; formal: combinational |
| `hw/rtl/cpu_and_mem/cpu/tomasulo/load_queue/load_queue.sv:5830` | `[5832, 5833, 5834]` | Formal/proof-only combinational branch; unchanged |
| `hw/rtl/cpu_and_mem/cpu/tomasulo/load_queue/load_queue.sv:5843` | `[5845]` | Formal/proof-only combinational branch; unchanged |
| `hw/rtl/cpu_and_mem/cpu/tomasulo/load_queue/load_queue.sv:5852` | `[5854, 5858, 5860, 5861, 5862, 5863, 5864, 5865, 5866, 5867, 5869, 5871, 5874, 5875, 5878, 5879]` | Formal/proof-only combinational branch; unchanged |
| `hw/rtl/cpu_and_mem/cpu/tomasulo/load_queue/load_queue.sv:5887` | `[5890, 5894]` | Formal/proof-only combinational branch; unchanged |
| `hw/rtl/cpu_and_mem/cpu/tomasulo/load_queue/load_queue.sv:5902` | `[5904]` | Formal/proof-only combinational branch; unchanged |
| `hw/rtl/cpu_and_mem/cpu/tomasulo/load_queue/load_queue.sv:5975` | `[5978, 5983, 5987, 5988, 5992, 5993, 5994, 5997, 5998, 5999, 6002, 6003, 6004, 6007, 6008, 6009, 6012, 6013, 6014]` | Formal/proof-only combinational branch; unchanged |
| `hw/rtl/cpu_and_mem/cpu/tomasulo/load_queue/load_queue.sv:6024` | `[6026, 6028, 6030, 6038, 6043, 6051, 6056, 6064, 6069, 6077, 6082, 6089, 6093, 6096, 6099]` | Formal/proof-only combinational branch; unchanged |
| `hw/rtl/cpu_and_mem/cpu/tomasulo/load_queue/load_queue.sv:6105` | `[6107]` | Formal/proof-only combinational branch; unchanged |
| `hw/rtl/cpu_and_mem/cpu/tomasulo/load_queue/load_queue.sv:6114` | `[6116, 6117, 6119, 6120]` | Formal/proof-only combinational branch; unchanged |
| `hw/rtl/cpu_and_mem/cpu/tomasulo/load_queue/load_queue.sv:6126` | `[6128]` | Formal/proof-only combinational branch; unchanged |
| `hw/rtl/cpu_and_mem/cpu/tomasulo/load_queue/load_queue.sv:6151` | `[6153]` | Formal/proof-only combinational branch; unchanged |
| `hw/rtl/cpu_and_mem/cpu/tomasulo/load_queue/load_queue.sv:6161` | `[6163, 6164, 6166, 6167, 6168, 6169]` | Formal/proof-only combinational branch; unchanged |
| `hw/rtl/cpu_and_mem/cpu/tomasulo/load_queue/load_queue.sv:6176` | `[6179]` | Formal/proof-only combinational branch; unchanged |
| `hw/rtl/cpu_and_mem/cpu/tomasulo/load_queue/load_queue.sv:6290` | `[6292, 6293, 6294, 6295, 6296, 6297]` | Formal/proof-only combinational branch; unchanged |
| `hw/rtl/cpu_and_mem/cpu/tomasulo/load_queue/load_queue.sv:6311` | `[6313]` | Formal/proof-only combinational branch; unchanged |
| `hw/rtl/cpu_and_mem/cpu/tomasulo/load_queue/load_queue.sv:6318` | `[6320]` | Formal/proof-only combinational branch; unchanged |
| `hw/rtl/cpu_and_mem/cpu/tomasulo/load_queue/load_queue.sv:6325` | `[6327]` | Formal/proof-only combinational branch; unchanged |
| `hw/rtl/cpu_and_mem/cpu/tomasulo/load_queue/load_queue.sv:6332` | `[6334]` | Formal/proof-only combinational branch; unchanged |
| `hw/rtl/cpu_and_mem/cpu/tomasulo/load_queue/load_queue.sv:6339` | `[6341]` | Formal/proof-only combinational branch; unchanged |
| `hw/rtl/cpu_and_mem/cpu/tomasulo/load_queue/load_queue.sv:6347` | `[6349]` | Formal/proof-only combinational branch; unchanged |
| `hw/rtl/cpu_and_mem/cpu/tomasulo/load_queue/load_queue.sv:6357` | `[6359, 6362]` | Formal/proof-only combinational branch; unchanged |
| `hw/rtl/cpu_and_mem/cpu/tomasulo/load_queue/load_queue.sv:6368` | `[6370]` | Formal/proof-only combinational branch; unchanged |
| `hw/rtl/cpu_and_mem/cpu/tomasulo/load_queue/load_queue.sv:6376` | `[6378]` | Formal/proof-only combinational branch; unchanged |
| `hw/rtl/cpu_and_mem/cpu/tomasulo/load_queue/load_queue.sv:6383` | `[6385]` | Formal/proof-only combinational branch; unchanged |
| `hw/rtl/cpu_and_mem/cpu/tomasulo/load_queue/load_queue.sv:6390` | `[6392]` | Formal/proof-only combinational branch; unchanged |
| `hw/rtl/cpu_and_mem/cpu/tomasulo/load_queue/load_queue.sv:6397` | `[6399]` | Formal/proof-only combinational branch; unchanged |
| `hw/rtl/cpu_and_mem/cpu/tomasulo/load_queue/load_queue.sv:6414` | `[6416, 6419]` | Formal/proof-only combinational branch; unchanged |
| `hw/rtl/cpu_and_mem/cpu/tomasulo/load_queue/load_queue.sv:6424` | `[6426]` | Formal/proof-only combinational branch; unchanged |
| `hw/rtl/cpu_and_mem/cpu/tomasulo/load_queue/load_queue.sv:6432` | `[6434, 6435]` | Formal/proof-only combinational branch; unchanged |
| `hw/rtl/cpu_and_mem/cpu/tomasulo/load_queue/load_queue.sv:6441` | `[6450, 6451, 6452, 6453]` | Formal/proof-only combinational branch; unchanged |
| `hw/rtl/cpu_and_mem/cpu/tomasulo/load_queue/load_queue.sv:6460` | `[6463]` | Formal/proof-only combinational branch; unchanged |
| `hw/rtl/cpu_and_mem/cpu/tomasulo/load_queue/load_queue.sv:6470` | `[6472, 6473, 6476, 6477, 6483, 6484, 6485, 6486]` | Formal/proof-only combinational branch; unchanged |
| `hw/rtl/cpu_and_mem/cpu/tomasulo/load_queue/load_queue.sv:7102` | `[7105, 7106, 7107, 7108, 7109]` | Formal/proof-only combinational branch; unchanged |
| `hw/rtl/cpu_and_mem/cpu/tomasulo/load_queue/lq_l0_cache.sv:372` | `[374]` | Simulation: rising edge; formal: combinational |
| `hw/rtl/cpu_and_mem/cpu/tomasulo/load_queue/lq_l0_cache.sv:498` | `[500]` | Formal/proof-only combinational branch; unchanged |
| `hw/rtl/cpu_and_mem/cpu/tomasulo/load_queue/lq_l0_cache.sv:505` | `[507, 508]` | Formal/proof-only combinational branch; unchanged |
| `hw/rtl/cpu_and_mem/cpu/tomasulo/load_queue/lq_l0_cache.sv:602` | `[605]` | Formal/proof-only combinational branch; unchanged |
| `hw/rtl/cpu_and_mem/cpu/tomasulo/reorder_buffer/reorder_buffer.sv:2162` | `[2163, 2164]` | Formal/proof-only combinational branch; unchanged |
| `hw/rtl/cpu_and_mem/cpu/tomasulo/reorder_buffer/reorder_buffer.sv:2241` | `[2242]` | Formal/proof-only combinational branch; unchanged |
| `hw/rtl/cpu_and_mem/cpu/tomasulo/reorder_buffer/reorder_buffer.sv:2310` | `[2311]` | Formal/proof-only combinational branch; unchanged |
| `hw/rtl/cpu_and_mem/cpu/tomasulo/reorder_buffer/reorder_buffer.sv:3159` | `[3160, 3161, 3162, 3163, 3164, 3165, 3166, 3168, 3169, 3170]` | Formal/proof-only combinational branch; unchanged |
| `hw/rtl/cpu_and_mem/cpu/tomasulo/reorder_buffer/reorder_buffer.sv:4026` | `[4027, 4031]` | Formal/proof-only combinational branch; unchanged |
| `hw/rtl/cpu_and_mem/cpu/tomasulo/reorder_buffer/reorder_buffer.sv:4037` | `[4037]` | Formal/proof-only combinational branch; unchanged |
| `hw/rtl/cpu_and_mem/cpu/tomasulo/reorder_buffer/reorder_buffer.sv:4250` | `[4253, 4255, 4258]` | Formal/proof-only combinational branch; unchanged |
| `hw/rtl/cpu_and_mem/cpu/tomasulo/reorder_buffer/rob_link_value_ram.sv:172` | `[174]` | Registered address copies |
| `hw/rtl/cpu_and_mem/cpu/tomasulo/reorder_buffer/rob_serializer.sv:285` | `[286, 287, 288]` | Formal/proof-only combinational branch; unchanged |
| `hw/rtl/cpu_and_mem/cpu/tomasulo/reservation_station/coherent_rs_capacity.sv:69` | `[77, 78, 79]` | Formal/proof-only combinational branch; unchanged |
| `hw/rtl/cpu_and_mem/cpu/tomasulo/reservation_station/coherent_rs_issue2_selector.sv:87` | `[88, 89, 90]` | Formal/proof-only combinational branch; unchanged |
| `hw/rtl/cpu_and_mem/cpu/tomasulo/reservation_station/reservation_station.sv:1021` | `[1023]` | Formal/proof-only combinational branch; unchanged |
| `hw/rtl/cpu_and_mem/cpu/tomasulo/reservation_station/reservation_station.sv:1190` | `[1191, 1192]` | Formal/proof-only combinational branch; unchanged |
| `hw/rtl/cpu_and_mem/cpu/tomasulo/reservation_station/reservation_station.sv:1398` | `[1399, 1400]` | Formal/proof-only combinational branch; unchanged |
| `hw/rtl/cpu_and_mem/cpu/tomasulo/reservation_station/reservation_station.sv:1433` | `[1449, 1450, 1451, 1452]` | Formal/proof-only combinational branch; unchanged |
| `hw/rtl/cpu_and_mem/cpu/tomasulo/reservation_station/reservation_station.sv:1737` | `[1738]` | Formal/proof-only combinational branch; unchanged |
| `hw/rtl/cpu_and_mem/cpu/tomasulo/reservation_station/reservation_station.sv:1817` | `[1818]` | Formal/proof-only combinational branch; unchanged |
| `hw/rtl/cpu_and_mem/cpu/tomasulo/reservation_station/reservation_station.sv:1886` | `[1905, 1913, 1922]` | Simulation: rising edge; formal: combinational |
| `hw/rtl/cpu_and_mem/cpu/tomasulo/reservation_station/reservation_station.sv:2072` | `[2075, 2079, 2082]` | Formal/proof-only combinational branch; unchanged |
| `hw/rtl/cpu_and_mem/cpu/tomasulo/reservation_station/reservation_station.sv:2293` | `[2294]` | Formal/proof-only combinational branch; unchanged |
| `hw/rtl/cpu_and_mem/cpu/tomasulo/reservation_station/reservation_station.sv:2299` | `[2300, 2301, 2303]` | Formal/proof-only combinational branch; unchanged |
| `hw/rtl/cpu_and_mem/cpu/tomasulo/reservation_station/reservation_station.sv:2334` | `[2334]` | Formal/proof-only combinational branch; unchanged |
| `hw/rtl/cpu_and_mem/cpu/tomasulo/reservation_station/reservation_station.sv:2490` | `[2491, 2492, 2493, 2494]` | Formal/proof-only combinational branch; unchanged |
| `hw/rtl/cpu_and_mem/cpu/tomasulo/reservation_station/reservation_station.sv:2799` | `[2801]` | Formal/proof-only combinational branch; unchanged |
| `hw/rtl/cpu_and_mem/cpu/tomasulo/reservation_station/reservation_station.sv:2836` | `[2837, 2838, 2840, 2842]` | Formal/proof-only combinational branch; unchanged |
| `hw/rtl/cpu_and_mem/cpu/tomasulo/reservation_station/reservation_station.sv:3209` | `[3212, 3235]` | Formal/proof-only combinational branch; unchanged |
| `hw/rtl/cpu_and_mem/cpu/tomasulo/reservation_station/reservation_station.sv:3334` | `[3337]` | Formal/proof-only combinational branch; unchanged |
| `hw/rtl/cpu_and_mem/cpu/tomasulo/reservation_station/reservation_station.sv:3357` | `[3360, 3361]` | Formal/proof-only combinational branch; unchanged |
| `hw/rtl/cpu_and_mem/cpu/tomasulo/reservation_station/reservation_station.sv:3462` | `[3471]` | Formal/proof-only combinational branch; unchanged |
| `hw/rtl/cpu_and_mem/cpu/tomasulo/reservation_station/reservation_station.sv:4599` | `[4602, 4605, 4607]` | Formal/proof-only combinational branch; unchanged |
| `hw/rtl/cpu_and_mem/cpu/tomasulo/reservation_station/reservation_station.sv:4617` | `[4619, 4622, 4623, 4625, 4629, 4634, 4635]` | Formal/proof-only combinational branch; unchanged |
| `hw/rtl/cpu_and_mem/cpu/tomasulo/reservation_station/reservation_station.sv:4641` | `[4643]` | Formal/proof-only combinational branch; unchanged |
| `hw/rtl/cpu_and_mem/cpu/tomasulo/reservation_station/reservation_station.sv:4647` | `[4649]` | Formal/proof-only combinational branch; unchanged |
| `hw/rtl/cpu_and_mem/cpu/tomasulo/reservation_station/reservation_station.sv:4662` | `[4664]` | Formal/proof-only combinational branch; unchanged |
| `hw/rtl/cpu_and_mem/cpu/tomasulo/reservation_station/reservation_station.sv:4670` | `[4673]` | Formal/proof-only combinational branch; unchanged |
| `hw/rtl/cpu_and_mem/cpu/tomasulo/reservation_station/reservation_station.sv:4677` | `[4679, 4680]` | Formal/proof-only combinational branch; unchanged |
| `hw/rtl/cpu_and_mem/cpu/tomasulo/reservation_station/reservation_station.sv:4684` | `[4686]` | Formal/proof-only combinational branch; unchanged |
| `hw/rtl/cpu_and_mem/cpu/tomasulo/reservation_station/reservation_station.sv:4928` | `[4929, 4932, 4935, 4938, 4941, 4944]` | Formal/proof-only combinational branch; unchanged |
| `hw/rtl/cpu_and_mem/cpu/tomasulo/reservation_station/reservation_station.sv:4995` | `[4997, 4998, 5000]` | Formal/proof-only combinational branch; unchanged |
| `hw/rtl/cpu_and_mem/cpu/tomasulo/reservation_station/reservation_station.sv:5025` | `[5027, 5028, 5030]` | Formal/proof-only combinational branch; unchanged |
| `hw/rtl/cpu_and_mem/cpu/tomasulo/reservation_station/reservation_station.sv:5056` | `[5058, 5059, 5061]` | Formal/proof-only combinational branch; unchanged |
| `hw/rtl/cpu_and_mem/cpu/tomasulo/reservation_station/reservation_station.sv:5076` | `[5087, 5088, 5089, 5090, 5092, 5095, 5097, 5099, 5102, 5104, 5106, 5110, 5112, 5114]` | Formal/proof-only combinational branch; unchanged |
| `hw/rtl/cpu_and_mem/cpu/tomasulo/reservation_station/reservation_station.sv:5126` | `[5129]` | Formal/proof-only combinational branch; unchanged |
| `hw/rtl/cpu_and_mem/cpu/tomasulo/reservation_station/reservation_station.sv:5134` | `[5135, 5139, 5140]` | Formal/proof-only combinational branch; unchanged |
| `hw/rtl/cpu_and_mem/cpu/tomasulo/reservation_station/reservation_station.sv:5263` | `[5266, 5287, 5294, 5300, 5302]` | Formal/proof-only combinational branch; unchanged |
| `hw/rtl/cpu_and_mem/cpu/tomasulo/reservation_station/rs_issue2_selector.sv:137` | `[161, 162, 163]` | Formal/proof-only combinational branch; unchanged |
| `hw/rtl/cpu_and_mem/cpu/tomasulo/store_queue/store_queue.sv:765` | `[766]` | Formal/proof-only combinational branch; unchanged |
| `hw/rtl/cpu_and_mem/cpu/tomasulo/store_queue/store_queue.sv:795` | `[796, 798, 799, 800]` | Formal/proof-only combinational branch; unchanged |
| `hw/rtl/cpu_and_mem/cpu/tomasulo/store_queue/store_queue.sv:1051` | `[1082, 1084, 1087]` | Simulation: rising edge; formal: combinational |
| `hw/rtl/cpu_and_mem/cpu/tomasulo/store_queue/store_queue.sv:1197` | `[1203, 1205]` | Registered address and classification copies |
| `hw/rtl/cpu_and_mem/cpu/tomasulo/store_queue/store_queue.sv:1815` | `[1816, 1817]` | Formal/proof-only combinational branch; unchanged |
| `hw/rtl/cpu_and_mem/cpu/tomasulo/store_queue/store_queue.sv:2666` | `[2667, 2668, 2669, 2670, 2671, 2672, 2673, 2674, 2675, 2676]` | Formal/proof-only combinational branch; unchanged |
| `hw/rtl/cpu_and_mem/cpu/tomasulo/store_queue/store_queue.sv:2702` | `[2704]` | Formal/proof-only combinational branch; unchanged |
| `hw/rtl/cpu_and_mem/cpu/tomasulo/store_queue/store_queue.sv:2718` | `[2722, 2723, 2726, 2727, 2728, 2729, 2731, 2733, 2734, 2735, 2736]` | Formal/proof-only combinational branch; unchanged |
| `hw/rtl/cpu_and_mem/cpu/tomasulo/store_queue/store_queue.sv:2759` | `[2761, 2764]` | Formal/proof-only combinational branch; unchanged |
| `hw/rtl/cpu_and_mem/cpu/tomasulo/store_queue/store_queue.sv:2832` | `[2834, 2835]` | Formal/proof-only combinational branch; unchanged |
| `hw/rtl/cpu_and_mem/cpu/tomasulo/store_queue/store_queue.sv:2852` | `[2854, 2855, 2856, 2857, 2858, 2859, 2860, 2861, 2863, 2864]` | Formal/proof-only combinational branch; unchanged |
| `hw/rtl/cpu_and_mem/cpu/tomasulo/store_queue/store_queue.sv:2870` | `[2872]` | Formal/proof-only combinational branch; unchanged |
| `hw/rtl/cpu_and_mem/cpu/tomasulo/store_queue/store_queue.sv:2880` | `[2883, 2886, 2887, 2888]` | Formal/proof-only combinational branch; unchanged |
| `hw/rtl/cpu_and_mem/cpu/tomasulo/store_queue/store_queue.sv:2917` | `[2920, 2925, 2928, 2929, 2933, 2934, 2935, 2937, 2941, 2944, 2950]` | Formal/proof-only combinational branch; unchanged |
| `hw/rtl/cpu_and_mem/cpu/tomasulo/store_queue/store_queue.sv:2959` | `[2961, 2964, 2965, 2966, 2967, 2968, 2972]` | Formal/proof-only combinational branch; unchanged |
| `hw/rtl/cpu_and_mem/cpu/tomasulo/store_queue/store_queue.sv:2984` | `[2986]` | Formal/proof-only combinational branch; unchanged |
| `hw/rtl/cpu_and_mem/cpu/tomasulo/store_queue/store_queue.sv:3012` | `[3014, 3017, 3018, 3020]` | Formal/proof-only combinational branch; unchanged |
| `hw/rtl/cpu_and_mem/cpu/tomasulo/store_queue/store_queue.sv:3041` | `[3043]` | Formal/proof-only combinational branch; unchanged |
| `hw/rtl/cpu_and_mem/cpu/tomasulo/store_queue/store_queue.sv:3094` | `[3096, 3098, 3101, 3105]` | Formal/proof-only combinational branch; unchanged |
| `hw/rtl/cpu_and_mem/cpu/tomasulo/tomasulo_wrapper/atomics/sc_pending_unit.sv:189` | `[194]` | Formal/proof-only combinational branch; unchanged |
| `hw/rtl/cpu_and_mem/cpu/tomasulo/tomasulo_wrapper/atomics/sc_pending_unit.sv:498` | `[499, 500]` | Formal/proof-only combinational branch; unchanged |
| `hw/rtl/cpu_and_mem/cpu/tomasulo/tomasulo_wrapper/atomics/sc_pending_unit.sv:603` | `[608]` | Formal/proof-only combinational branch; unchanged |
| `hw/rtl/cpu_and_mem/cpu/tomasulo/tomasulo_wrapper/coherence/lq_coherence_port.sv:312` | `[313, 315]` | Formal/proof-only combinational branch; unchanged |
| `hw/rtl/cpu_and_mem/cpu/tomasulo/tomasulo_wrapper/store_addr/sq_early_addr_pipeline.sv:517` | `[519, 521]` | Formal/proof-only combinational branch; unchanged |
| `hw/rtl/cpu_and_mem/cpu/tomasulo/tomasulo_wrapper/store_addr/sq_early_addr_pipeline.sv:598` | `[603]` | Simulation: rising edge; formal: combinational |
| `hw/rtl/cpu_and_mem/cpu/tomasulo/tomasulo_wrapper/store_addr/sq_early_addr_pipeline.sv:621` | `[622, 624, 625, 628, 631]` | Formal/proof-only combinational branch; unchanged |
| `hw/rtl/cpu_and_mem/cpu/tomasulo/tomasulo_wrapper/store_addr/sq_early_addr_pipeline.sv:666` | `[667, 668, 669, 670]` | Formal/proof-only combinational branch; unchanged |
| `hw/rtl/cpu_and_mem/cpu/tomasulo/tomasulo_wrapper/store_addr/sq_early_addr_pipeline.sv:684` | `[730, 736]` | Simulation assertions: rising edge; shared reference: combinational; formal: unchanged |
| `hw/rtl/cpu_and_mem/cpu/tomasulo/tomasulo_wrapper/tomasulo_wrapper.sv:852` | `[857]` | Simulation: rising edge; formal: excluded as before |
| `hw/rtl/cpu_and_mem/cpu/tomasulo/tomasulo_wrapper/tomasulo_wrapper.sv:1328` | `[1331, 1337, 1344, 1346, 1348, 1350, 1351, 1352, 1353, 1354, 1355, 1356, 1360, 1362, 1366, 1368]` | Simulation: rising edge; formal: combinational |
| `hw/rtl/cpu_and_mem/cpu/tomasulo/tomasulo_wrapper/tomasulo_wrapper.sv:1952` | `[1964, 1968, 1971, 1973, 1975, 1981]` | Simulation: rising edge; formal: excluded as before |
| `hw/rtl/cpu_and_mem/cpu/tomasulo/tomasulo_wrapper/tomasulo_wrapper.sv:2498` | `[2501]` | Formal/proof-only combinational branch; unchanged |
| `hw/rtl/cpu_and_mem/cpu/tomasulo/tomasulo_wrapper/tomasulo_wrapper.sv:2593` | `[2594]` | Simulation: rising edge; formal: combinational |
| `hw/rtl/cpu_and_mem/cpu/tomasulo/tomasulo_wrapper/tomasulo_wrapper.sv:2985` | `[2991, 2992]` | Formal/proof-only combinational branch; unchanged |
| `hw/rtl/cpu_and_mem/cpu/tomasulo/tomasulo_wrapper/tomasulo_wrapper.sv:2997` | `[3000, 3003]` | Simulation: rising edge; formal: combinational |
| `hw/rtl/cpu_and_mem/cpu/tomasulo/tomasulo_wrapper/tomasulo_wrapper.sv:3009` | `[3012, 3017]` | Simulation: rising edge; formal: combinational |
| `hw/rtl/cpu_and_mem/cpu/tomasulo/tomasulo_wrapper/tomasulo_wrapper.sv:3399` | `[3402, 3404, 3407]` | Simulation: rising edge; formal: combinational |
| `hw/rtl/cpu_and_mem/cpu/tomasulo/tomasulo_wrapper/tomasulo_wrapper.sv:3716` | `[3723]` | Simulation: rising edge; formal: combinational |
| `hw/rtl/cpu_and_mem/cpu/tomasulo/tomasulo_wrapper/tomasulo_wrapper.sv:3930` | `[3933, 3935]` | Simulation: rising edge; formal: combinational |
| `hw/rtl/cpu_and_mem/cpu/tomasulo/tomasulo_wrapper/tomasulo_wrapper.sv:4725` | `[4733, 4734, 4735]` | Formal/proof-only combinational branch; unchanged |
| `hw/rtl/cpu_and_mem/cpu/tomasulo/tomasulo_wrapper/tomasulo_wrapper.sv:4861` | `[4863]` | Simulation: rising edge; formal: combinational |
| `hw/rtl/cpu_and_mem/cpu/tomasulo/tomasulo_wrapper/tomasulo_wrapper.sv:4911` | `[4919, 4924, 4927]` | Simulation: rising edge; formal: excluded as before |
| `hw/rtl/cpu_and_mem/cpu/tomasulo/tomasulo_wrapper/tomasulo_wrapper.sv:5776` | `[5781]` | Formal/proof-only combinational branch; unchanged |
| `hw/rtl/cpu_and_mem/cpu/tomasulo/tomasulo_wrapper/tomasulo_wrapper.sv:5789` | `[5795, 5796, 5798, 5800, 5803, 5805, 5809, 5810, 5813, 5816, 5817, 5819, 5821, 5824, 5826, 5830, 5832, 5835]` | Formal/proof-only combinational branch; unchanged |
| `hw/rtl/cpu_and_mem/cpu/tomasulo/tomasulo_wrapper/tomasulo_wrapper.sv:5993` | `[5996]` | Formal/proof-only combinational branch; unchanged |
| `hw/rtl/cpu_and_mem/cpu/tomasulo/tomasulo_wrapper/wakeup/mem_wakeup_merge.sv:75` | `[80]` | Formal/proof-only combinational branch; unchanged |
| `hw/rtl/cpu_and_mem/cpu/tomasulo/tomasulo_wrapper/wakeup/mem_wakeup_merge.sv:84` | `[86]` | Simulation: rising edge; separate formal branch unchanged |
| `hw/rtl/cpu_and_mem/cpu/tomasulo/tomasulo_wrapper/wakeup/mem_wakeup_merge.sv:93` | `[94, 95, 96, 99, 100, 102, 103, 104, 109, 113]` | Formal/proof-only combinational branch; unchanged |
| `hw/rtl/cpu_and_mem/cpu/vector/vec_dispatch_legality.sv:93` | `[96, 98]` | Formal/proof-only combinational branch; unchanged |
| `hw/rtl/cpu_and_mem/cpu/vector/vec_head_mmu.sv:2624` | `[2655]` | Formal/proof-only combinational branch; unchanged |
| `hw/rtl/cpu_and_mem/cpu/vector/vec_hold_rows.sv:184` | `[203]` | Simulation: rising edge; formal: combinational |
| `hw/rtl/cpu_and_mem/data_mem_response_mux.sv:63` | `[67]` | Formal/proof-only combinational branch; unchanged |
| `hw/rtl/cpu_and_mem/debug/coherent_debug_request_count.sv:59` | `[60]` | Formal/proof-only combinational branch; unchanged |
| `hw/rtl/cpu_and_mem/debug/debug_dirty_next.sv:45` | `[50]` | Formal/proof-only combinational branch; unchanged |
| `hw/rtl/cpu_top/cpu_axi_master.sv:373` | `[376, 378]` | Simulation: rising edge; formal: combinational |
| `hw/rtl/cpu_top/cpu_memory_fabric.sv:212` | `[214]` | Simulation: rising edge; formal: combinational |
| `hw/rtl/cpu_top/cpu_memory_fabric.sv:266` | `[270, 273, 274, 275, 277, 279]` | Simulation: rising edge; formal: combinational |
| `hw/rtl/cpu_top/cpu_uncached_adapter.sv:232` | `[237]` | Formal/proof-only combinational branch; unchanged |
| `hw/rtl/cpu_top/cpu_uncached_adapter.sv:255` | `[257, 259]` | Simulation: rising edge; formal: combinational |
| `hw/rtl/lib/axi/axi_coherent_bridge.sv:1237` | `[1240, 1241, 1243, 1244, 1245, 1247, 1251, 1252, 1254, 1256, 1258, 1259, 1264, 1266, 1268, 1273, 1275, 1283]` | Formal/proof-only combinational branch; unchanged |
| `hw/rtl/lib/axi/axi_coherent_bridge.sv:1366` | `[1370, 1375, 1378, 1379, 1380, 1384, 1386, 1388, 1399, 1412, 1420, 1423, 1426, 1429, 1435, 1441, 1447, 1450, 1455, 1460, 1469, 1472, 1478, 1483, 1486, 1496, 1499, 1506, 1522, 1526, 1532, 1542, 1552, 1557, 1560, 1566]` | Formal/proof-only combinational branch; unchanged |
| `hw/rtl/lib/axi/axi_coherent_bridge.sv:1638` | `[1643, 1648, 1655, 1660, 1664, 1666, 1669, 1672, 1676, 1680, 1683, 1691, 1693, 1700, 1703, 1707]` | Formal/proof-only combinational branch; unchanged |
| `hw/rtl/lib/axi/axi_mux.sv:433` | `[436, 441, 445, 447, 452, 453]` | Formal/proof-only combinational branch; unchanged |
| `hw/rtl/lib/axi/axi_mux.sv:465` | `[467, 471, 473, 477, 481, 483, 486, 490, 492, 498, 499, 502, 503, 504, 506, 508, 509]` | Formal/proof-only combinational branch; unchanged |
| `hw/rtl/lib/cache/coherence_array.sv:542` | `[544]` | Formal/proof-only combinational branch; unchanged |
| `hw/rtl/lib/cache/coherence_array.sv:958` | `[963, 965, 968, 969, 974, 975]` | Formal/proof-only combinational branch; unchanged |
| `hw/rtl/lib/cache/coherence_c_payload.sv:30` | `[34]` | Formal/proof-only combinational branch; unchanged |
| `hw/rtl/lib/cache/coherence_d_arbiter.sv:187` | `[191]` | Formal/proof-only combinational branch; unchanged |
| `hw/rtl/lib/cache/coherence_grant_select.sv:82` | `[93, 95, 96, 97, 98]` | Simulation: rising edge; formal: combinational |
| `hw/rtl/lib/cache/coherence_home.sv:1259` | `[1261, 1267, 1269, 1270, 1274, 1275]` | Simulation: rising edge; formal: combinational |
| `hw/rtl/lib/cache/coherence_home.sv:1438` | `[1442]` | Formal/proof-only combinational branch; unchanged |
| `hw/rtl/lib/cache/coherence_home.sv:1514` | `[1516]` | Simulation: rising edge; formal: combinational |
| `hw/rtl/lib/cache/coherence_home.sv:1694` | `[1700]` | Formal/proof-only combinational branch; unchanged |
| `hw/rtl/lib/cache/coherence_home.sv:1787` | `[1806, 1807, 1808]` | Formal/proof-only combinational branch; unchanged |
| `hw/rtl/lib/cache/coherence_home_array.sv:296` | `[296]` | Registered token copies |
| `hw/rtl/lib/cache/coherence_home_completions.sv:551` | `[553]` | Simulation: rising edge; formal: combinational |
| `hw/rtl/lib/cache/coherence_home_completions.sv:1133` | `[1141]` | Simulation: rising edge; formal: combinational |
| `hw/rtl/lib/cache/coherence_home_completions.sv:1697` | `[1697]` | Formal/proof-only combinational branch; unchanged |
| `hw/rtl/lib/cache/coherence_home_endpoint.sv:225` | `[230]` | Formal/proof-only combinational branch; unchanged |
| `hw/rtl/lib/cache/coherence_l1d.sv:1502` | `[1507, 1509]` | Formal/proof-only combinational branch; unchanged |
| `hw/rtl/lib/cache/coherence_l1d.sv:2204` | `[2206, 2207]` | Simulation: rising edge; formal: combinational |
| `hw/rtl/lib/cache/coherence_l1d.sv:2901` | `[2901]` | Formal/proof-only combinational branch; unchanged |
| `hw/rtl/lib/cache/coherence_l1d.sv:3452` | `[3454]` | Formal/proof-only combinational branch; unchanged |
| `hw/rtl/lib/cache/coherence_l1d.sv:3549` | `[3550, 3551, 3552]` | Formal/proof-only combinational branch; unchanged |
| `hw/rtl/lib/cache/coherence_l1d.sv:4217` | `[4291]` | Simulation: rising edge; formal: combinational |
| `hw/rtl/lib/cache/coherence_link.sv:279` | `[280, 281, 282]` | Formal/proof-only combinational branch; unchanged |
| `hw/rtl/lib/cache/coherence_link.sv:317` | `[320, 321, 323, 327, 329, 331, 332]` | Formal/proof-only combinational branch; unchanged |
| `hw/rtl/lib/cache/coherence_miss_credit.sv:69` | `[75]` | Formal/proof-only combinational branch; unchanged |
| `hw/rtl/lib/cache/coherence_read_flags.sv:84` | `[110]` | Simulation: rising edge; formal: combinational |
| `hw/rtl/lib/cache/coherence_read_owners.sv:54` | `[55]` | Formal/proof-only combinational branch; unchanged |
| `hw/rtl/lib/cache/coherence_read_select.sv:386` | `[391, 392, 393, 394, 398]` | Formal/proof-only combinational branch; unchanged |
| `hw/rtl/lib/cache/coherence_request_endpoint.sv:246` | `[247]` | Formal/proof-only combinational branch; unchanged |
| `hw/rtl/lib/cache/coherence_seat_select.sv:126` | `[135, 136]` | Simulation: rising edge; formal: combinational |
| `hw/rtl/lib/cache/coherence_work_select.sv:100` | `[122, 123, 124]` | Simulation: rising edge; formal: combinational |
| `hw/rtl/lib/cache/frost_cache.sv:480` | `[481, 484]` | Formal/proof-only combinational branch; unchanged |
| `hw/rtl/lib/cache/frost_cache.sv:1212` | `[1214, 1216, 1218, 1221, 1224, 1226]` | Formal/proof-only combinational branch; unchanged |
| `hw/rtl/lib/cache/frost_cache.sv:1717` | `[1748, 1749]` | Formal/proof-only combinational branch; unchanged |
| `hw/rtl/lib/cache/line_port_arbiter.sv:202` | `[210]` | Formal/proof-only combinational branch; unchanged |
| `hw/rtl/lib/cache/line_port_axi_bridge.sv:447` | `[452]` | Formal/proof-only combinational branch; unchanged |
| `hw/rtl/lib/cache/line_size_adapter.sv:218` | `[220, 222, 226, 228, 229, 231, 234]` | Formal/proof-only combinational branch; unchanged |
| `hw/rtl/lib/fifo/async_fifo.sv:276` | `[279]` | Formal/proof-only combinational branch; unchanged |
| `hw/rtl/lib/fifo/async_fifo.sv:282` | `[286, 289, 290, 291, 293, 294, 296]` | Formal/proof-only combinational branch; unchanged |
| `hw/rtl/lib/fifo/async_fifo.sv:337` | `[340]` | Formal/proof-only combinational branch; unchanged |
| `hw/rtl/peripherals/aplic/aplic.sv:841` | `[843, 844, 846, 847]` | Formal/proof-only combinational branch; unchanged |
| `hw/rtl/peripherals/aplic/aplic.sv:852` | `[856, 859, 860, 861, 862, 863]` | Formal/proof-only combinational branch; unchanged |
| `hw/rtl/peripherals/aplic/aplic.sv:870` | `[872, 874, 876]` | Formal/proof-only combinational branch; unchanged |
| `hw/rtl/peripherals/aplic/aplic.sv:884` | `[890, 891, 896, 899, 904, 905, 912, 916, 926, 929, 932, 939, 946, 950, 953, 956, 961, 967, 968, 975, 976, 978, 983, 991, 993]` | Formal/proof-only combinational branch; unchanged |
| `hw/rtl/peripherals/aplic/aplic.sv:1010` | `[1016]` | Formal/proof-only combinational branch; unchanged |
| `hw/rtl/peripherals/aplic/aplic.sv:1137` | `[1139, 1140, 1141, 1143, 1145, 1147, 1148, 1150, 1151, 1152, 1153, 1154, 1155, 1156, 1157, 1159, 1160, 1161, 1162, 1163, 1166, 1167, 1169, 1174, 1176]` | Formal/proof-only combinational branch; unchanged |
| `hw/rtl/peripherals/aplic/aplic.sv:1186` | `[1197, 1200]` | Formal/proof-only combinational branch; unchanged |
| `hw/rtl/peripherals/aplic/aplic.sv:1210` | `[1237]` | Formal/proof-only combinational branch; unchanged |
| `hw/rtl/peripherals/imsic/imsic_decode.sv:123` | `[126, 127, 128, 131]` | Formal/proof-only combinational branch; unchanged |
| `hw/rtl/peripherals/imsic/imsic_file.sv:337` | `[339, 340]` | Formal/proof-only combinational branch; unchanged |
| `hw/rtl/peripherals/imsic/imsic_file.sv:346` | `[348, 350, 351, 352]` | Formal/proof-only combinational branch; unchanged |
| `hw/rtl/peripherals/imsic/imsic_file.sv:369` | `[371, 373, 375, 378]` | Formal/proof-only combinational branch; unchanged |
| `hw/rtl/peripherals/imsic/imsic_file.sv:384` | `[386]` | Formal/proof-only combinational branch; unchanged |
| `hw/rtl/peripherals/imsic/imsic_file.sv:391` | `[392, 393]` | Formal/proof-only combinational branch; unchanged |
| `hw/rtl/peripherals/imsic/imsic_file.sv:397` | `[401, 403, 407, 408, 409, 410, 414, 416, 420, 421, 424]` | Formal/proof-only combinational branch; unchanged |
