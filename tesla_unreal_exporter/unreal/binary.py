"""Low-level binary reader and ELF64 section helpers."""

from __future__ import annotations

import struct
from dataclasses import dataclass
from typing import Dict, Tuple

import numpy as np


class BinaryReader:
    """Little-endian binary cursor over a bytes-like buffer."""

    __slots__ = ("buf", "pos", "size")

    def __init__(self, buf: bytes | memoryview, pos: int = 0) -> None:
        self.buf = buf
        self.pos = pos
        self.size = len(buf)

    def seek(self, pos: int) -> None:
        self.pos = pos

    def skip(self, n: int) -> None:
        self.pos += n

    def remaining(self) -> int:
        return self.size - self.pos

    def read(self, n: int) -> bytes:
        if n < 0 or self.pos + n > self.size:
            raise EOFError(f"Read of {n} bytes at {self.pos} exceeds buffer size {self.size}")
        out = bytes(self.buf[self.pos : self.pos + n])
        self.pos += n
        return out

    def u8(self) -> int:
        v = self.buf[self.pos]
        self.pos += 1
        return v

    def i8(self) -> int:
        (v,) = struct.unpack_from("<b", self.buf, self.pos)
        self.pos += 1
        return v

    def u16(self) -> int:
        (v,) = struct.unpack_from("<H", self.buf, self.pos)
        self.pos += 2
        return v

    def i16(self) -> int:
        (v,) = struct.unpack_from("<h", self.buf, self.pos)
        self.pos += 2
        return v

    def u32(self) -> int:
        (v,) = struct.unpack_from("<I", self.buf, self.pos)
        self.pos += 4
        return v

    def i32(self) -> int:
        (v,) = struct.unpack_from("<i", self.buf, self.pos)
        self.pos += 4
        return v

    def u64(self) -> int:
        (v,) = struct.unpack_from("<Q", self.buf, self.pos)
        self.pos += 8
        return v

    def i64(self) -> int:
        (v,) = struct.unpack_from("<q", self.buf, self.pos)
        self.pos += 8
        return v

    def f32(self) -> float:
        (v,) = struct.unpack_from("<f", self.buf, self.pos)
        self.pos += 4
        return v

    def f64(self) -> float:
        (v,) = struct.unpack_from("<d", self.buf, self.pos)
        self.pos += 8
        return v

    def fstring(self) -> str:
        length = self.i32()
        if length == 0:
            return ""
        if length > 0:
            raw = self.read(length)
            return raw.decode("utf-8", errors="replace").rstrip("\x00")
        count = -length
        raw = self.read(count * 2)
        return raw.decode("utf-16le", errors="replace").rstrip("\x00")

    def bulk_array(self) -> Tuple[int, int, bytes]:
        elem_size = self.i32()
        elem_count = self.i32()
        return elem_size, elem_count, self.read(elem_size * elem_count)


@dataclass(frozen=True)
class ElfSection:
    name: str
    vaddr: int
    offset: int
    size: int

    @property
    def delta(self) -> int:
        return self.vaddr - self.offset

    def contains_vaddr(self, va: int) -> bool:
        return self.vaddr <= va < self.vaddr + self.size


class Arm64Elf:
    """Minimal ELF64 ARM64 helper for inspecting libUnreal.so without external tools."""

    def __init__(self, data: bytes) -> None:
        if data[:4] != b"\x7fELF" or data[4] != 2:
            raise ValueError("Not a valid 64-bit ELF binary")
        self.data = data
        (e_shoff,) = struct.unpack_from("<Q", data, 40)
        e_shentsize, e_shnum, e_shstrndx = struct.unpack_from("<HHH", data, 58)
        shstr_off, shstr_sz = struct.unpack_from(
            "<QQ", data, e_shoff + e_shstrndx * e_shentsize + 24
        )
        shstr = data[shstr_off : shstr_off + shstr_sz]

        self.sections: Dict[str, ElfSection] = {}
        for i in range(e_shnum):
            o = e_shoff + i * e_shentsize
            sh_name, _sh_type, _sh_flags, sh_addr, sh_offset, sh_size = struct.unpack_from(
                "<IIQQQQ", data, o
            )
            end = shstr.find(b"\x00", sh_name)
            name = shstr[sh_name:end].decode("utf-8", errors="replace")
            if name:
                self.sections[name] = ElfSection(name, sh_addr, sh_offset, sh_size)

        self.rodata = self.sections[".rodata"]
        self.data_rel_ro = self.sections[".data.rel.ro"]
        self.text = self.sections[".text"]
        self.eh_frame_hdr = self.sections[".eh_frame_hdr"]

        self.insns = np.frombuffer(
            data, dtype="<u4", count=self.text.size // 4, offset=self.text.offset
        )

        # Parse .eh_frame_hdr binary search table -> sorted function start addresses
        _, fde_cnt = struct.unpack_from("<ii", data, self.eh_frame_hdr.offset + 4)
        tab = np.frombuffer(
            data, dtype="<i4", count=fde_cnt * 2, offset=self.eh_frame_hdr.offset + 12
        ).reshape(-1, 2)
        self.func_addrs = self.eh_frame_hdr.vaddr + tab[:, 0].astype(np.int64)

        # Pre-index all BL and B branch instructions for instant caller queries
        is_branch = ((self.insns & 0xFC000000) == 0x94000000) | (
            (self.insns & 0xFC000000) == 0x14000000
        )
        b_idx = np.nonzero(is_branch)[0]
        b_ins = self.insns[b_idx]
        imm26 = (b_ins & 0x3FFFFFF).astype(np.int64)
        imm26 = np.where(imm26 >= (1 << 25), imm26 - (1 << 26), imm26)
        self.branch_is_bl = (b_ins & 0xFC000000) == 0x94000000
        self.branch_pc = self.text.vaddr + b_idx.astype(np.int64) * 4
        self.branch_target = self.branch_pc + imm26 * 4

    def vaddr_to_offset(self, va: int) -> int | None:
        for sec in (self.rodata, self.data_rel_ro, self.text):
            if sec.contains_vaddr(va):
                return va - sec.delta
        for sec in self.sections.values():
            if sec.size > 0 and sec.contains_vaddr(va):
                return va - sec.delta
        return None

    def func_bounds(self, va: int) -> Tuple[int, int]:
        idx = int(np.searchsorted(self.func_addrs, va, side="right") - 1)
        if idx < 0:
            return va, va + 64
        start = int(self.func_addrs[idx])
        end = int(self.func_addrs[idx + 1]) if idx + 1 < len(self.func_addrs) else start + 64
        return start, end

    def func_start(self, va: int) -> int:
        return self.func_bounds(va)[0]

    def bl_callers(self, target_va: int) -> list[int]:
        mask = self.branch_is_bl & (self.branch_target == target_va)
        return [int(x) for x in self.branch_pc[mask]]

    def callers_with_trampolines(self, target_va: int) -> list[int]:
        direct_pcs = self.branch_pc[self.branch_target == target_va]
        tramp_entries: set[int] = set()
        callers: list[int] = []
        for pc in direct_pcs:
            pc_i = int(pc)
            fs, fe = self.func_bounds(pc_i)
            if fe - fs <= 32:
                tramp_entries.add(fs)
                tramp_entries.add(pc_i)
                if pc_i - 4 >= fs:
                    tramp_entries.add(pc_i - 4)
            else:
                callers.append(pc_i)
        if tramp_entries:
            tarr = np.array(sorted(tramp_entries), dtype=np.int64)
            for pc in self.branch_pc[np.isin(self.branch_target, tarr)]:
                callers.append(int(pc))
        return callers

    def find_adrp_add_xrefs(self, target_vaddr: int) -> list[int]:
        tpage = target_vaddr & ~0xFFF
        tlo = target_vaddr & 0xFFF
        adrp_idx = np.nonzero((self.insns & 0x9F000000) == 0x90000000)[0]
        adrp_ins = self.insns[adrp_idx]
        imm = (((adrp_ins >> 5) & 0x7FFFF) << 2) | ((adrp_ins >> 29) & 3)
        imm = imm.astype(np.int64)
        imm = np.where(imm >= (1 << 20), imm - (1 << 21), imm)
        pages = ((self.text.vaddr + adrp_idx.astype(np.int64) * 4) & ~0xFFF) + (imm << 12)
        hits = adrp_idx[pages == tpage]
        out: list[int] = []
        for i in hits:
            rd = int(self.insns[i] & 0x1F)
            for j in range(1, 14):
                if i + j >= len(self.insns):
                    break
                ins2 = int(self.insns[i + j])
                if (
                    (ins2 & 0xFFC00000) == 0x91000000
                    and ((ins2 >> 5) & 0x1F) == rd
                    and ((ins2 >> 10) & 0xFFF) == tlo
                ):
                    out.append(self.text.vaddr + int(i) * 4)
                    break
        return out

    def resolve_branch_stub(self, va: int) -> int:
        if not self.text.contains_vaddr(va):
            return va
        ci = (va - self.text.vaddr) // 4
        for k in range(4):
            if ci + k >= len(self.insns):
                break
            ins = int(self.insns[ci + k])
            if (ins & 0xFC000000) == 0x14000000:
                imm26 = ins & 0x3FFFFFF
                if imm26 >= (1 << 25):
                    imm26 -= 1 << 26
                return (va + k * 4) + imm26 * 4
        return va

    def read_cstr(self, va: int | None) -> str | None:
        if va is None or not self.rodata.contains_vaddr(va):
            return None
        off = va - self.rodata.delta
        end = self.data.find(b"\x00", off)
        if end == -1 or end - off > 512:
            return None
        return self.data[off:end].decode("utf-8", errors="replace")

    def read_utf16(self, va: int | None) -> str | None:
        if va is None or not self.rodata.contains_vaddr(va):
            return None
        off = va - self.rodata.delta
        end = off
        while end + 2 <= len(self.data) and self.data[end : end + 2] != b"\x00\x00" and end - off < 512:
            end += 2
        return self.data[off:end].decode("utf-16le", errors="replace")
