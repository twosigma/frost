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


"""Bounded mixed-width loops with nested calls and aliasing branches."""

from random import Random


def program(seed: int) -> str:
    """Generate an integer-only payload for the Spike retirement checker."""
    rng = Random(seed)
    regs = ("a0", "a1", "a2", "a3", "a4", "a5")
    # a0-a5 are all usable in the compressed register field. Chaining
    # through the previous destination stresses both slots on one edge.
    previous = "a0"

    def chain(length: int) -> list[str]:
        nonlocal previous
        body = []
        for _ in range(length):
            left = previous if rng.randrange(4) else rng.choice(regs)
            right = rng.choice(regs)
            dest = left if rng.randrange(2) else rng.choice(regs)
            op = rng.choice(
                (
                    "add",
                    "sll",
                    "sub",
                    "xor",
                    "mul",
                    "mulw",
                    "sra",
                    "remu",
                    "div",
                    "slt",
                    "subw",
                    "srlw",
                    "addw",
                    "addi",
                    "addi",
                    "c.addi",
                    "c.add",
                )
            )
            if op == "c.addi":
                dest = left
                body.append(f"c.addi {dest}, {rng.choice((-31, -1, 1, 7, 31))}")
            elif op == "c.add":
                dest = left
                body.append(f"c.add {dest}, {right}")
            elif op == "addi":
                body.append(f"addi {dest}, {left}, {rng.randrange(-2048, 2048)}")
            else:
                body.append(f"{op} {dest}, {left}, {right}")
            previous = dest
        return body

    repeat = rng.randrange(4, 15)
    lines = [
        ".text",
        ".globl _start",
        ".option norelax",
        "_start:",
        "csrr s4, instret",
        "csrr s5, instret",
        "sub s6, s5, s4",
        f"li s0, {repeat}",
        "li s1, 1",
        *(f"li {reg}, {rng.randrange(-2048, 2048)}" for reg in regs),
        "loop:",
        "andi s1, s0, 1",
    ]
    for _ in range(rng.randrange(4, 11)):
        lines.extend(chain(rng.randrange(1, 5)))
        # Several fall-through redirects can resolve behind one divide.
        if rng.randrange(2):
            lines.append(f"divu t2, {previous}, s0")
            for _ in range(rng.randrange(2, 9)):
                lines.append(rng.choice(("c.beqz s0, 1f", "bne s1, s1, 1f")))
        lines.extend(
            [
                rng.choice(
                    (
                        "c.beqz s1, 1f",
                        "c.bnez s1, 1f",
                        f"blt {previous}, zero, 1f",
                        f"bgeu {previous}, a3, 1f",
                        f"c.bnez {previous}, 1f",
                    )
                ),
                *chain(rng.randrange(1, 4)),
                "1:",
            ]
        )

    # The first return consumes ra and writes t0. The caller uses the
    # other link register to re-enter the helper immediately after it.
    lines.extend(
        [
            "jal ra, swap_links",
            "c.jalr t0",
            *chain(3),
            "lla t3, alternatives",
            "slli t4, s1, 2",
            "add t3, t3, t4",
            "jalr t0, 1(t3)",
            *chain(2),
            "jal ra, nested",
            *chain(3),
            "c.addi s0, -1",
            "bnez s0, loop",
            "csrr s7, instret",
            "sub s8, s7, s4",
            ".word 0x0000006f",
            "swap_links:",
            *chain(3),
            "jalr t0, 0(ra)",
            *chain(4),
            "c.jr ra",
            "alternatives:",
            "c.addi a0, -3",
            "c.jr t0",
            "c.addi a0, 7",
            "c.jr t0",
        ]
    )
    # Both helpers have a branch at the same bimodal index. The first
    # condition is the complement of the second, with a distinct target.
    offset = 1024 + 2 * rng.randrange(32)
    lines.extend(
        [
            f".org {offset}",
            "nested:",
            "c.beqz s1, 1f",
            *chain(4),
            "1:",
            "jal t0, inner",
            *chain(2),
            "c.jr ra",
            f".org {offset + 2048}",
            "inner:",
            "c.bnez s1, 1f",
            *chain(3),
            "1:",
            *chain(6),
            "c.jr t0",
        ]
    )
    return "\n".join(lines) + "\n"
