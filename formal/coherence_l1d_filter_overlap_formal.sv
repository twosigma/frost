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


// Last source in the single compilation unit. Import the controller's CPU
// and channel contracts without the component-only store buffer assumptions.
`ifndef FORMAL
`define FORMAL
`endif
`define PROBE_FILTER_PROOF
`define FILTER_OVERLAP_PROOF
`define LOCAL_ATOMIC_PROOF
`ifdef JOINT_OVERLAP
`define WRITE_OVERLAP_PROOF
`endif
`include "coherence_array.sv"
`undef SYNTHESIS
`include "coherence_l1d.sv"
