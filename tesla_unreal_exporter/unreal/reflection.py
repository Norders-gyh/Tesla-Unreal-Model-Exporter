"""Dynamic UE 5.6 UClass / UStruct reflection schema extractor from libUnreal.so.

Zero binary addresses are hardcoded. We locate ``UECodeGen_Private::ConstructUClass``,
``ConstructUScriptStruct``, and ``GetPrivateStaticClassBody`` by following pointers from
standard Unreal property names in ``.rodata`` -> ``.data.rel.ro`` -> ``.text``, and
extract every class/struct property chain (including custom Tesla ``UnrealApViz`` types).
"""

from __future__ import annotations

import json
import struct
from pathlib import Path
from typing import Any, Dict, List, Tuple

from .binary import Arm64Elf

PROP_GEN_TYPES: Dict[int, str] = {
    0x00: "Byte",
    0x01: "Int8",
    0x02: "Int16",
    0x03: "Int",
    0x04: "Int64",
    0x05: "UInt16",
    0x06: "UInt32",
    0x07: "UInt64",
    0x08: "Int",
    0x09: "UInt32",
    0x0A: "Float",
    0x0B: "Double",
    0x0C: "Bool",
    0x0D: "SoftClass",
    0x0E: "WeakObject",
    0x0F: "LazyObject",
    0x10: "SoftObject",
    0x11: "Class",
    0x12: "Object",
    0x13: "Interface",
    0x14: "Name",
    0x15: "Str",
    0x16: "Array",
    0x17: "Map",
    0x18: "Set",
    0x19: "Struct",
    0x1A: "Delegate",
    0x1B: "MulticastDelegate",
    0x1C: "MulticastDelegate",
    0x1D: "Text",
    0x1E: "Enum",
    0x1F: "FieldPath",
    0x20: "Double",
    0x21: "Optional",
    0x22: "Utf8Str",
    0x23: "AnsiStr",
}


def _decode_bl(ins: int, pc: int) -> int | None:
    if (ins & 0xFC000000) != 0x94000000:
        return None
    imm26 = ins & 0x3FFFFFF
    if imm26 >= (1 << 25):
        imm26 -= 1 << 26
    return pc + imm26 * 4


def _eval_reg(elf: Arm64Elf, call_pc: int, want_reg: int, lookback: int = 28, depth: int = 0) -> int | None:
    ci = (call_pc - elf.text.vaddr) // 4
    lo: int | None = None
    reg = want_reg
    insns = elf.insns
    for k in range(1, lookback + 1):
        if ci - k < 0:
            break
        ins = int(insns[ci - k])
        if ins == 0xD65F03C0:  # RET
            break
        if lo is None and (ins & 0xFFC00000) == 0x91000000 and (ins & 0x1F) == reg:
            lo = (ins >> 10) & 0xFFF
            reg = (ins >> 5) & 0x1F
        elif (ins & 0x9F000000) == 0x90000000 and (ins & 0x1F) == reg:
            imm = (((ins >> 5) & 0x7FFFF) << 2) | ((ins >> 29) & 3)
            if imm >= (1 << 20):
                imm -= 1 << 21
            pc = elf.text.vaddr + (ci - k) * 4
            return ((pc & ~0xFFF) + (imm << 12)) + (lo or 0)
        elif (ins & 0x9F000000) == 0x10000000 and (ins & 0x1F) == reg:
            imm = (((ins >> 5) & 0x7FFFF) << 2) | ((ins >> 29) & 3)
            if imm >= (1 << 20):
                imm -= 1 << 21
            pc = elf.text.vaddr + (ci - k) * 4
            return pc + imm
        elif depth == 0 and (ins & 0xFC000000) == 0x94000000:
            tgt = _decode_bl(ins, elf.text.vaddr + (ci - k) * 4)
            if tgt and elf.text.contains_vaddr(tgt):
                ti = (tgt - elf.text.vaddr) // 4
                for t in range(18):
                    if ti + t >= len(insns):
                        break
                    if int(insns[ti + t]) == 0xD65F03C0:
                        res = _eval_reg(elf, tgt + t * 4, want_reg, lookback=t, depth=1)
                        if res is not None:
                            return res
                        break
    return None


def _find_super_reg_val(elf: Arm64Elf, call_pc: int) -> int | None:
    """Locate the first register stored to [sp, #0x20] before GetPrivateStaticClassBody."""
    ci = (call_pc - elf.text.vaddr) // 4
    insns = elf.insns
    for k in range(1, 28):
        if ci - k < 0:
            break
        ins = int(insns[ci - k])
        if ins == 0xD65F03C0:
            break
        # STP Xt1, Xt2, [sp, #0x20]
        if (ins & 0xFFFF83E0) == 0xA90203E0:
            rt1 = ins & 0x1F
            return _eval_reg(elf, elf.text.vaddr + (ci - k) * 4, rt1, lookback=20)
        # STR Xt, [sp, #0x20]
        if (ins & 0xFFFFFFE0) == 0xF90013E0:
            rt = ins & 0x1F
            return _eval_reg(elf, elf.text.vaddr + (ci - k) * 4, rt, lookback=20)
        # Outlined helper BL
        if (ins & 0xFC000000) == 0x94000000:
            tgt = _decode_bl(ins, elf.text.vaddr + (ci - k) * 4)
            if tgt and elf.text.contains_vaddr(tgt):
                ti = (tgt - elf.text.vaddr) // 4
                for t in range(18):
                    if ti + t >= len(insns):
                        break
                    hins = int(insns[ti + t])
                    if (hins & 0xFFFF83E0) == 0xA90203E0:
                        rt1 = hins & 0x1F
                        res = _eval_reg(elf, tgt + t * 4, rt1, lookback=t, depth=1)
                        if res is None:
                            res = _eval_reg(elf, elf.text.vaddr + (ci - k) * 4, rt1, lookback=20, depth=0)
                        return res
                    if hins == 0xD65F03C0:
                        break
    return None


def _discover_codegen_entries(elf: Arm64Elf) -> Tuple[int, int, int]:
    """Auto-discover (ConstructUClass, ConstructUScriptStruct, GetPrivateStaticClassBody)."""
    # 1. Find "ScalarParameterValues\0" in .rodata -> FPropertyParamsBase -> PropPointers -> FClassParams
    needle = b"\x00ScalarParameterValues\x00"
    dr = elf.data[elf.data_rel_ro.offset : elf.data_rel_ro.offset + elf.data_rel_ro.size]

    construct_class_va: int | None = None
    sample_no_reg_va: int | None = None

    pos = elf.rodata.offset
    while construct_class_va is None:
        pos = elf.data.find(needle, pos, elf.rodata.offset + elf.rodata.size)
        if pos == -1:
            break
        str_va = (pos + 1) + elf.rodata.delta
        pos += 1
        p = 0
        pat = struct.pack("<Q", str_va)
        while construct_class_va is None:
            p = dr.find(pat, p)
            if p == -1:
                break
            prop_va = elf.data_rel_ro.vaddr + p
            p += 8
            # Find prop_va inside PropPointers[]
            pp_pos = dr.find(struct.pack("<Q", prop_va))
            if pp_pos == -1:
                continue
            # Walk back to start of PropPointers[] (all elements point inside .data.rel.ro)
            start = pp_pos
            while start >= 8:
                prev_ptr, = struct.unpack_from("<Q", dr, start - 8)
                if elf.data_rel_ro.contains_vaddr(prev_ptr):
                    # Check if first qword of target is a valid ASCII string in .rodata
                    sp, = struct.unpack_from("<Q", elf.data, prev_ptr - elf.data_rel_ro.delta)
                    if elf.read_cstr(sp) is not None:
                        start -= 8
                        continue
                break
            prop_arr_va = elf.data_rel_ro.vaddr + start
            # Find FClassParams pointing to prop_arr_va at offset +0x28
            cp_pos = dr.find(struct.pack("<Q", prop_arr_va))
            if cp_pos < 0x28:
                continue
            fclass_va = elf.data_rel_ro.vaddr + cp_pos - 0x28
            no_reg_fn, = struct.unpack_from("<Q", dr, cp_pos - 0x28)
            if not elf.text.contains_vaddr(no_reg_fn):
                continue
            xrefs = elf.find_adrp_add_xrefs(fclass_va)
            for x in xrefs:
                ci = (x - elf.text.vaddr) // 4
                for k in range(1, 6):
                    tgt = _decode_bl(int(elf.insns[ci + k]), elf.text.vaddr + (ci + k) * 4)
                    if tgt:
                        resolved = elf.resolve_branch_stub(tgt)
                        construct_class_va = resolved
                        sample_no_reg_va = no_reg_fn
                        break
                if construct_class_va:
                    break

    if not construct_class_va or not sample_no_reg_va:
        raise RuntimeError("Could not auto-discover UECodeGen_Private::ConstructUClass in libUnreal.so")

    # 2. Inside ConstructUClass, find ConstructFProperties: BL right after `ubfx w2, w8, #0xf, #0xb` (0x530f6502)
    fs, fe = elf.func_bounds(construct_class_va)
    construct_props_va: int | None = None
    for va in range(fs, fe, 4):
        ins = int(elf.insns[(va - elf.text.vaddr) // 4])
        # UBFX w2, w*, #0xf, #0xb -> (ins & 0xFFFFFFE0) == 0x530F6402 (actually immr=15, imms=25 -> 0x530F6400 | rn<<5 | rd=2)
        if (ins & 0xFFFFFC1F) == 0x530F6402:
            nxt = int(elf.insns[(va + 4 - elf.text.vaddr) // 4])
            construct_props_va = _decode_bl(nxt, va + 4)
            if construct_props_va:
                break
    if not construct_props_va:
        raise RuntimeError("Could not auto-discover ConstructFProperties in libUnreal.so")

    # 3. Callers of ConstructFProperties include ConstructUScriptStruct (which has `ldrh w2, [x*, #0x28]` right before BL!)
    construct_struct_va: int | None = None
    for pc in elf.bl_callers(construct_props_va):
        fn = elf.func_start(pc)
        if fn == construct_class_va:
            continue
        prev = int(elf.insns[(pc - 4 - elf.text.vaddr) // 4])
        # LDRH w2, [x*, #0x28]: imm12 = 0x28/2 = 0x14 -> (prev & 0xFFFFFC1F) == 0x79405002
        if (prev & 0xFFFFFC1F) == 0x79405002:
            construct_struct_va = fn
            break
    if not construct_struct_va:
        raise RuntimeError("Could not auto-discover ConstructUScriptStruct in libUnreal.so")

    # 4. Inside sample_no_reg_va, find GetPrivateStaticClassBody: BL after `mov w5, #8` or `mov w6, #0x10000000`
    nfs, nfe = elf.func_bounds(sample_no_reg_va)
    static_body_va: int | None = None
    for va in range(nfs, nfe, 4):
        ins = int(elf.insns[(va - elf.text.vaddr) // 4])
        # Look for `mov w2, x19` / `mov x2, x19` (`0xAA1303E2`) followed within 5 insns by BL
        if ins == 0xAA1303E2:
            for k in range(1, 7):
                tgt = _decode_bl(int(elf.insns[(va + k * 4 - elf.text.vaddr) // 4]), va + k * 4)
                if tgt:
                    static_body_va = elf.resolve_branch_stub(tgt)
                    break
            if static_body_va:
                break
    if not static_body_va:
        raise RuntimeError("Could not auto-discover GetPrivateStaticClassBody in libUnreal.so")

    return construct_class_va, construct_struct_va, static_body_va


class ReflectionSchema:
    """Complete UE 5.6 + UnrealApViz UClass/UStruct property schema for unversioned assets."""

    def __init__(
        self,
        classes: Dict[str, Dict[str, Any]],
        structs: Dict[str, Dict[str, Any]],
    ) -> None:
        self.classes = classes
        self.structs = structs
        self._slot_cache: Dict[Tuple[str, bool], List[Tuple[Dict[str, Any], int]]] = {}

    @classmethod
    def from_libunreal(cls, elf: Arm64Elf) -> "ReflectionSchema":
        construct_class_va, construct_struct_va, static_body_va = _discover_codegen_entries(elf)

        def parse_props(prop_ptrs_va: int, num_props: int) -> List[Dict[str, Any]]:
            if not prop_ptrs_va or num_props == 0 or not elf.data_rel_ro.contains_vaddr(prop_ptrs_va):
                return []
            raw_props: List[Dict[str, Any]] = []
            fo = prop_ptrs_va - elf.data_rel_ro.delta
            for i in range(num_props):
                (pp,) = struct.unpack_from("<Q", elf.data, fo + i * 8)
                if not elf.data_rel_ro.contains_vaddr(pp):
                    continue
                pfo = pp - elf.data_rel_ro.delta
                name_va, _rep, prop_flags, gen_flags, _obj_flags = struct.unpack_from("<QQQII", elf.data, pfo)
                arr_dim, _off = struct.unpack_from("<HH", elf.data, pfo + 0x30)
                (extra_fn,) = struct.unpack_from("<Q", elf.data, pfo + 0x38)
                ptype = PROP_GEN_TYPES.get(gen_flags & 0x3F, f"Unk_{hex(gen_flags & 0x3F)}")
                raw_props.append({
                    "name": elf.read_cstr(name_va) or "",
                    "type": ptype,
                    "array_dim": max(1, arr_dim),
                    "_extra_fn": extra_fn,
                })

            idx = len(raw_props) - 1

            def pop_one() -> Dict[str, Any] | None:
                nonlocal idx
                if idx < 0:
                    return None
                p = raw_props[idx]
                idx -= 1
                t = p["type"]
                if t in ("Array", "Set", "Optional"):
                    p["inner"] = pop_one()
                elif t == "Map":
                    p["key"] = pop_one()
                    p["value"] = pop_one()
                elif t == "Enum":
                    if idx >= 0 and raw_props[idx]["name"] == "UnderlyingType":
                        p["underlying"] = pop_one()
                return p

            result: List[Dict[str, Any]] = []
            while idx >= 0:
                p = pop_one()
                if p is not None:
                    result.append(p)
            result.reverse()
            return result

        # 1. Extract all UScriptStructs
        structs: Dict[str, Dict[str, Any]] = {}
        struct_by_fn: Dict[int, Dict[str, Any]] = {}
        for pc in elf.callers_with_trampolines(construct_struct_va):
            p_va = _eval_reg(elf, pc, 1, lookback=12)
            if p_va and elf.data_rel_ro.contains_vaddr(p_va):
                fo = p_va - elf.data_rel_ro.delta
                _outer, super_fn, _ops, name_va, prop_ptrs, num_props = struct.unpack_from(
                    "<QQQQQH", elf.data, fo
                )
                name = elf.read_cstr(name_va)
                if name:
                    fn = elf.func_start(pc)
                    info = {
                        "name": name,
                        "super": None,
                        "_super_fn": super_fn,
                        "props": parse_props(prop_ptrs, num_props),
                    }
                    struct_by_fn[fn] = info
                    structs[name] = info

        for info in structs.values():
            sfn = info.pop("_super_fn", 0)
            if sfn:
                sup = struct_by_fn.get(sfn) or struct_by_fn.get(elf.resolve_branch_stub(sfn))
                if sup:
                    info["super"] = sup["name"]

        # 2. Extract all UClasses
        cls_by_fn: Dict[int, Dict[str, Any]] = {}
        for pc in elf.callers_with_trampolines(static_body_va):
            fn = elf.func_start(pc)
            cname = elf.read_utf16(_eval_reg(elf, pc, 1, lookback=16))
            super_stub = _find_super_reg_val(elf, pc)
            super_fn = elf.resolve_branch_stub(super_stub) if super_stub else None
            if cname:
                cls_by_fn[fn] = {"name": cname, "super": None, "_super_fn": super_fn, "props": []}

        for pc in elf.callers_with_trampolines(construct_class_va):
            p_va = _eval_reg(elf, pc, 1, lookback=12)
            if p_va and elf.data_rel_ro.contains_vaddr(p_va):
                fo = p_va - elf.data_rel_ro.delta
                (no_reg_fn,) = struct.unpack_from("<Q", elf.data, fo)
                (prop_ptrs,) = struct.unpack_from("<Q", elf.data, fo + 0x28)
                (counts,) = struct.unpack_from("<I", elf.data, fo + 0x38)
                num_props = (counts >> 15) & 0x7FF
                if no_reg_fn in cls_by_fn:
                    cls_by_fn[no_reg_fn]["props"] = parse_props(prop_ptrs, num_props)

        classes: Dict[str, Dict[str, Any]] = {}
        for info in cls_by_fn.values():
            sfn = info.pop("_super_fn", None)
            if sfn and sfn in cls_by_fn:
                info["super"] = cls_by_fn[sfn]["name"]
            classes[info["name"]] = info

        # 3. Resolve StructProperty inner struct names and strip internal pointers
        def resolve_prop(p: Dict[str, Any]) -> None:
            efn = p.pop("_extra_fn", 0)
            if p["type"] == "Struct" and efn:
                st = struct_by_fn.get(efn) or struct_by_fn.get(elf.resolve_branch_stub(efn))
                if st:
                    p["struct_name"] = st["name"]
            for sub in ("inner", "key", "value", "underlying"):
                if sub in p and p[sub]:
                    resolve_prop(p[sub])

        for info in list(structs.values()) + list(classes.values()):
            for p in info["props"]:
                resolve_prop(p)

        return cls(classes, structs)

    def save_cache(self, path: Path) -> None:
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(
            json.dumps({"classes": self.classes, "structs": self.structs}, separators=(",", ":")),
            encoding="utf-8",
        )

    @classmethod
    def load_cache(cls, path: Path) -> "ReflectionSchema":
        data = json.loads(path.read_text(encoding="utf-8"))
        return cls(data["classes"], data["structs"])

    def get_unversioned_slots(self, name: str, is_struct: bool = False) -> List[Tuple[Dict[str, Any], int]]:
        """Return property slots in UE5 FUnversionedStructSchema order (Derived -> Base)."""
        key = (name, is_struct)
        cached = self._slot_cache.get(key)
        if cached is not None:
            return cached
        table = self.structs if is_struct else self.classes
        slots: List[Tuple[Dict[str, Any], int]] = []
        cur: str | None = name
        seen: set[str] = set()
        while cur and cur not in seen and cur in table:
            seen.add(cur)
            for p in table[cur]["props"]:
                for ai in range(p.get("array_dim", 1)):
                    slots.append((p, ai))
            cur = table[cur].get("super")
        self._slot_cache[key] = slots
        return slots
