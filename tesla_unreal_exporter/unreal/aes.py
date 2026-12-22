"""Dynamic AES-256 pak encryption key recovery from libUnreal.so.

Zero keys or binary addresses are hardcoded. Instead, we locate Unreal Engine's
``FCoreDelegates::GetPakEncryptionKeyDelegate()`` registration inside the user's
own ``libUnreal.so`` and emulate the tiny ARM64 key-copy routine, then verify
the derived 32-byte key against a pak file's SHA-1 index checksum.
"""

from __future__ import annotations

import hashlib
import struct
from pathlib import Path

from cryptography.hazmat.primitives.ciphers import Cipher, algorithms, modes

from .binary import Arm64Elf


def _emulate_arm64_key_func(elf: Arm64Elf, func_va: int, max_steps: int = 2048) -> bytes | None:
    """Tiny ARM64 interpreter for UE's GetPakEncryptionKey(uint8 OutKey[32])."""
    if not elf.text.contains_vaddr(func_va):
        return None
    out_buf = bytearray(64)
    out_base = 0x1000_0000_0000_0000
    regs = [0] * 32
    regs[0] = out_base  # x0 = uint8 OutKey[32]
    qregs: dict[int, bytes] = {}
    flag_z = False

    pc = func_va
    for _ in range(max_steps):
        if not elf.text.contains_vaddr(pc):
            return None
        ins = int(elf.insns[(pc - elf.text.vaddr) // 4])
        next_pc = pc + 4

        # RET
        if ins == 0xD65F03C0:
            return bytes(out_buf[:32])
        # NOP
        if ins == 0xD503201F:
            pc = next_pc
            continue
        # ADRP Xd, page
        if (ins & 0x9F000000) == 0x90000000:
            rd = ins & 0x1F
            imm = (((ins >> 5) & 0x7FFFF) << 2) | ((ins >> 29) & 3)
            if imm >= (1 << 20):
                imm -= 1 << 21
            regs[rd] = (pc & ~0xFFF) + (imm << 12)
        # ADR Xd, label
        elif (ins & 0x9F000000) == 0x10000000:
            rd = ins & 0x1F
            imm = (((ins >> 5) & 0x7FFFF) << 2) | ((ins >> 29) & 3)
            if imm >= (1 << 20):
                imm -= 1 << 21
            regs[rd] = pc + imm
        # ADD Xd, Xn, #imm12 (64-bit or 32-bit)
        elif (ins & 0x7FC00000) == 0x11000000:
            rd = ins & 0x1F
            rn = (ins >> 5) & 0x1F
            imm12 = (ins >> 10) & 0xFFF
            shift = 12 if ((ins >> 22) & 1) else 0
            val = regs[rn] + (imm12 << shift)
            regs[rd] = val & (0xFFFFFFFFFFFFFFFF if (ins >> 31) else 0xFFFFFFFF)
        # SUBS / CMP Xn, #imm12 (64-bit or 32-bit)
        elif (ins & 0x7FC00000) == 0x71000000:
            rd = ins & 0x1F
            rn = (ins >> 5) & 0x1F
            imm12 = (ins >> 10) & 0xFFF
            mask = 0xFFFFFFFFFFFFFFFF if (ins >> 31) else 0xFFFFFFFF
            res = (regs[rn] - imm12) & mask
            flag_z = res == 0
            if rd != 31:
                regs[rd] = res
        # MOVZ (64/32)
        elif (ins & 0x7F800000) == 0x52800000:
            rd = ins & 0x1F
            hw = (ins >> 21) & 3
            imm16 = (ins >> 5) & 0xFFFF
            regs[rd] = imm16 << (hw * 16)
        # MOVK (64/32)
        elif (ins & 0x7F800000) == 0x72800000:
            rd = ins & 0x1F
            hw = (ins >> 21) & 3
            imm16 = (ins >> 5) & 0xFFFF
            mask = ~(0xFFFF << (hw * 16))
            regs[rd] = (regs[rd] & mask) | (imm16 << (hw * 16))
        # MOVN (64/32)
        elif (ins & 0x7F800000) == 0x12800000:
            rd = ins & 0x1F
            hw = (ins >> 21) & 3
            imm16 = (ins >> 5) & 0xFFFF
            width = 0xFFFFFFFFFFFFFFFF if (ins >> 31) else 0xFFFFFFFF
            regs[rd] = (~(imm16 << (hw * 16))) & width
        # AND (immediate): e.g. AND Xd, Xn, #0x1f -> 0x9240112b
        elif (ins & 0x7F800000) == 0x12000000:
            rd = ins & 0x1F
            rn = (ins >> 5) & 0x1F
            imms = (ins >> 10) & 0x3F
            immr = (ins >> 16) & 0x3F
            # Simple contiguous bitmask (immr == 0 -> (1 << (imms + 1)) - 1)
            if immr == 0:
                bitmask = (1 << (imms + 1)) - 1
            else:
                bitmask = ((1 << (imms + 1)) - 1) >> immr
            regs[rd] = regs[rn] & bitmask
        # B.cond
        elif (ins & 0xFF000010) == 0x54000000:
            cond = ins & 0xF
            imm19 = (ins >> 5) & 0x7FFFF
            if imm19 >= (1 << 18):
                imm19 -= 1 << 19
            taken = (cond == 0 and flag_z) or (cond == 1 and not flag_z)
            if taken:
                next_pc = pc + imm19 * 4
        # B imm26
        elif (ins & 0xFC000000) == 0x14000000:
            imm26 = ins & 0x3FFFFFF
            if imm26 >= (1 << 25):
                imm26 -= 1 << 26
            next_pc = pc + imm26 * 4
        # LDRB Wt, [Xn, Xm] (register offset): (ins & 0xFFE0EC00) == 0x38606800
        elif (ins & 0xFFE0EC00) == 0x38606800:
            rt = ins & 0x1F
            rn = (ins >> 5) & 0x1F
            rm = (ins >> 16) & 0x1F
            addr = regs[rn] + regs[rm]
            fo = elf.vaddr_to_offset(addr)
            if fo is None or fo >= len(elf.data):
                return None
            regs[rt] = elf.data[fo]
        # LDRB Wt, [Xn, #pimm]
        elif (ins & 0xFFC00000) == 0x39400000:
            rt = ins & 0x1F
            rn = (ins >> 5) & 0x1F
            imm12 = (ins >> 10) & 0xFFF
            fo = elf.vaddr_to_offset(regs[rn] + imm12)
            if fo is None or fo >= len(elf.data):
                return None
            regs[rt] = elf.data[fo]
        # EOR Wd/Xd, Wn/Xn, Wm/Xm (shifted reg, no shift)
        elif (ins & 0x7F200000) == 0x4A000000:
            rd = ins & 0x1F
            rn = (ins >> 5) & 0x1F
            rm = (ins >> 16) & 0x1F
            regs[rd] = regs[rn] ^ regs[rm]
        # STRB Wt, [Xn], #simm9 (post-index)
        elif (ins & 0xFFE00C00) == 0x38000400:
            rt = ins & 0x1F
            rn = (ins >> 5) & 0x1F
            simm9 = (ins >> 12) & 0x1FF
            if simm9 >= 256:
                simm9 -= 512
            off = regs[rn] - out_base
            if 0 <= off < len(out_buf):
                out_buf[off] = regs[rt] & 0xFF
            regs[rn] += simm9
        # STRB Wt, [Xn, #pimm]
        elif (ins & 0xFFC00000) == 0x39000000:
            rt = ins & 0x1F
            rn = (ins >> 5) & 0x1F
            imm12 = (ins >> 10) & 0xFFF
            off = (regs[rn] + imm12) - out_base
            if 0 <= off < len(out_buf):
                out_buf[off] = regs[rt] & 0xFF
        # STR Xt, [Xn, #pimm*8]
        elif (ins & 0xFFC00000) == 0xF9000000:
            rt = ins & 0x1F
            rn = (ins >> 5) & 0x1F
            off = (regs[rn] + ((ins >> 10) & 0xFFF) * 8) - out_base
            if 0 <= off <= len(out_buf) - 8:
                struct.pack_into("<Q", out_buf, off, regs[rt] & 0xFFFFFFFFFFFFFFFF)
        # LDR Qt, [Xn, #pimm*16]
        elif (ins & 0xFFC00000) == 0x3DC00000:
            rt = ins & 0x1F
            rn = (ins >> 5) & 0x1F
            fo = elf.vaddr_to_offset(regs[rn] + ((ins >> 10) & 0xFFF) * 16)
            if fo is None or fo + 16 > len(elf.data):
                return None
            qregs[rt] = elf.data[fo : fo + 16]
        # LDP Qt1, Qt2, [Xn, #simm7*16]
        elif (ins & 0xFFC00000) == 0xAD400000:
            rt1 = ins & 0x1F
            rn = (ins >> 5) & 0x1F
            rt2 = (ins >> 10) & 0x1F
            imm7 = (ins >> 15) & 0x7F
            if imm7 >= 64:
                imm7 -= 128
            fo = elf.vaddr_to_offset(regs[rn] + imm7 * 16)
            if fo is None or fo + 32 > len(elf.data):
                return None
            qregs[rt1] = elf.data[fo : fo + 16]
            qregs[rt2] = elf.data[fo + 16 : fo + 32]
        # STP Qt1, Qt2, [Xn, #simm7*16]
        elif (ins & 0xFFC00000) == 0xAD000000:
            rt1 = ins & 0x1F
            rn = (ins >> 5) & 0x1F
            rt2 = (ins >> 10) & 0x1F
            imm7 = (ins >> 15) & 0x7F
            if imm7 >= 64:
                imm7 -= 128
            off = (regs[rn] + imm7 * 16) - out_base
            if rt1 in qregs and rt2 in qregs and 0 <= off <= len(out_buf) - 32:
                out_buf[off : off + 16] = qregs[rt1]
                out_buf[off + 16 : off + 32] = qregs[rt2]
        else:
            return None

        pc = next_pc
    return None


def verify_key_against_pak(key: bytes, pak_path: Path) -> bool:
    """Return True if ``key`` decrypts the pak index and matches its SHA-1 checksum."""
    if len(key) != 32:
        return False
    with open(pak_path, "rb") as f:
        f.seek(0, 2)
        size = f.tell()
        f.seek(max(0, size - 256))
        tail = f.read()
        idx = tail.rfind(b"\xe1\x12\x6f\x5a")
        if idx == -1:
            return False
        b_enc = tail[idx - 1]
        if not b_enc:
            return True
        _ver, idx_off, idx_sz = struct.unpack_from("<IQQ", tail, idx + 4)
        expected_sha1 = tail[idx + 24 : idx + 44]
        f.seek(idx_off)
        raw = f.read(idx_sz)
    dec = Cipher(algorithms.AES(key), modes.ECB()).decryptor()
    plain = dec.update(raw) + dec.finalize()
    return hashlib.sha1(plain).digest() == expected_sha1


def _decode_bl(ins: int, pc: int) -> int | None:
    if (ins & 0xFC000000) != 0x94000000:
        return None
    imm26 = ins & 0x3FFFFFF
    if imm26 >= (1 << 25):
        imm26 -= 1 << 26
    return pc + imm26 * 4


def _decode_adr(ins: int, pc: int) -> tuple[int, int] | None:
    if (ins & 0x9F000000) != 0x10000000:
        return None
    rd = ins & 0x1F
    imm = (((ins >> 5) & 0x7FFFF) << 2) | ((ins >> 29) & 3)
    if imm >= (1 << 20):
        imm -= 1 << 21
    return rd, pc + imm


def extract_aes_key_from_libunreal(
    elf: Arm64Elf, verify_pak: Path | None = None
) -> bytes:
    """Dynamically locate and extract the 32-byte AES pak key from ``libUnreal.so``."""
    # Step 1: Locate "Failed to decrypt TOC signature" (UTF-16LE) in .rodata
    needle = "Failed to decrypt TOC signature".encode("utf-16le")
    pos = elf.data.find(needle, elf.rodata.offset, elf.rodata.offset + elf.rodata.size)
    if pos == -1:
        raise RuntimeError("Could not locate UE Pak signature string in libUnreal.so")
    str_va = pos + elf.rodata.delta

    # Step 2: Find the function referencing it -> callers (FPakFile::LoadIndexInternal)
    toc_xrefs = elf.find_adrp_add_xrefs(str_va)
    if not toc_xrefs:
        raise RuntimeError("Could not locate xrefs to Failed to decrypt TOC signature")
    toc_fn = elf.func_start(toc_xrefs[0])

    # Step 3: Inside FPakFile caller, right after `bl toc_fn`, find `bl GetKeyChain()`
    # Pattern: `tbz w8, #1, ...; bl GetKeyChain; ...; bl GetKey`
    keychain_candidates: list[int] = []
    for call_pc in elf.bl_callers(toc_fn):
        ci = (call_pc - elf.text.vaddr) // 4
        for k in range(1, 60):
            if ci + k >= len(elf.insns):
                break
            ins = int(elf.insns[ci + k])
            # TBZ w*, #1, target: (ins & 0xFFF80000) == 0x36080000
            if (ins & 0xFFF80000) == 0x36080000 and ci + k + 1 < len(elf.insns):
                tgt = _decode_bl(int(elf.insns[ci + k + 1]), elf.text.vaddr + (ci + k + 1) * 4)
                if tgt:
                    keychain_candidates.append(tgt)
                    break

    # Step 4: Inside GetKeyChain(), find `bl KeyStore::KeyStore()`, then find
    # `GetPakEncryptionKeyDelegate()` (called twice inside KeyStore ctor!)
    delegate_candidates: list[int] = []
    for kc_fn in keychain_candidates:
        fs, fe = elf.func_bounds(kc_fn)
        # Scan all BL targets inside GetKeyChain -> inspect each as potential KeyStore ctor
        for va in range(fs, fe, 4):
            ins = int(elf.insns[(va - elf.text.vaddr) // 4])
            sub = _decode_bl(ins, va)
            if not sub:
                continue
            sfs, sfe = elf.func_bounds(sub)
            if not (120 <= sfe - sfs <= 400):
                continue
            bl_counts: dict[int, int] = {}
            for sva in range(sfs, sfe, 4):
                t = _decode_bl(int(elf.insns[(sva - elf.text.vaddr) // 4]), sva)
                if t:
                    bl_counts[t] = bl_counts.get(t, 0) + 1
            for t, cnt in bl_counts.items():
                if cnt == 2:
                    delegate_candidates.append(t)

    # Step 5: For every caller of GetPakEncryptionKeyDelegate(), check for
    # `adr x1, <GetPakEncryptionKey>` immediately after the BL and emulate!
    tried: set[int] = set()
    for del_fn in delegate_candidates:
        for call_pc in elf.bl_callers(del_fn):
            ci = (call_pc - elf.text.vaddr) // 4
            for k in range(1, 6):
                if ci + k >= len(elf.insns):
                    break
                res = _decode_adr(int(elf.insns[ci + k]), elf.text.vaddr + (ci + k) * 4)
                if res and res[0] == 1:
                    key_fn = res[1]
                    if key_fn in tried:
                        continue
                    tried.add(key_fn)
                    key = _emulate_arm64_key_func(elf, key_fn)
                    if key and any(key):
                        if verify_pak is None or verify_key_against_pak(key, verify_pak):
                            return key

    raise RuntimeError(
        "Failed to dynamically recover AES-256 key from libUnreal.so. "
        "You can supply --aes-key <64-hex-chars> manually."
    )
