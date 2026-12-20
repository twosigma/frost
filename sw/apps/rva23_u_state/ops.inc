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

    .globl op_spin, op_cooperate, site_yield, site_exit, spin_begin, spin_end
    .globl op_load, op_gate0, op_gate1, op_gate2, op_vector, op_vfp, op_fp
    .globl op_dirty, site_dirty
op_cooperate:
    ld t0,0(t0)
site_yield:
    ecall
    j site_exit
op_spin:
    ld t0,0(t0)
spin_begin:
    lui t2,0x40000
    ld t2,72(t2)
    bnez t2,site_exit
    addi t1,t1,-1
    bnez t1,spin_begin
spin_end:
    unimp
site_exit:
    ecall
end_spin:
op_load:
site_load:
    ld t0,0(a1)
    sd t0,0(a0)
    ret
end_load:
op_gate0:
site_gate0:
    vsetivli t0,8,e32,m1,tu,mu
    ret
end_gate0:
op_gate1:
site_gate1:
    csrr t0,vlenb
    ret
end_gate1:
op_gate2:
site_gate2:
    vle32.v v8,(a1)
    ret
end_gate2:
op_vector:
    /* Aligned control for the same high-bit word loaded across sectors. */
site_signed:
    lw t0,96(a0)
site_signed_result:
    addi t2,t0,0
    sd t2,104(a0)
site_vl:
    vsetivli t0,8,e32,m1,tu,mu
site_vl_value:
    addi t1,t0,0
site_len:
    csrr t0,vlenb
site_len_value:
    addi t1,t0,0
site_vload:
    vle32.v v8,(a1)
    addi t2,a0,64
    vse32.v v8,(t2)
    .irp i,0,1,2,3,4,5,6,7
site_lane\i:
    lwu t0,4*\i(t2)
    .endr
    vid.v v8
    li t1,0x12340000
site_config:
    vsetivli zero,8,e32,m1,tu,mu
site_seed:
    vmv.s.x v0,zero
site_mask:
    vmset.m v0
site_add:
    vadd.vx v9,v8,t1,v0.t
site_extract:
    vmv.x.s t0,v0
site_byte:
    andi t0,t0,255
    sd t0,0(a0)
    addi t2,a0,8
    vse32.v v9,(t2)
    ret
end_vector:
op_dirty:
    csrwi vcsr,3
site_dirty:
    ecall
op_vfp:
site_vfp:
    vfadd.vv v16,v12,v14
    ret
end_vfp:
op_fp:
site_fp:
    fadd.s f0,f1,f2,rne
    ret
end_fp:
