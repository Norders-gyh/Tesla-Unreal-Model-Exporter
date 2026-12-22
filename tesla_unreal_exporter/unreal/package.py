"""UE 5.6 .uasset / .uexp / .ubulk package reader and unversioned property deserializer."""

from __future__ import annotations

import struct
from dataclasses import dataclass
from typing import Any, Dict, List

from .binary import BinaryReader
from .reflection import ReflectionSchema


@dataclass(frozen=True)
class DataResource:
    flags: int
    serial_offset: int
    serial_size: int
    raw_size: int
    outer_index: int
    legacy_bulk_flags: int

    @property
    def is_in_ubulk(self) -> bool:
        # BULKDATA_PayloadInSeperateFile = 0x0100 (and 0x10501 on UE 5.6 mobile)
        return bool(self.legacy_bulk_flags & 0x0100)


@dataclass(frozen=True)
class ExportEntry:
    index: int
    class_idx: int
    class_name: str
    name: str
    outer: int
    size: int
    uexp_offset: int


def _read_atomic_struct(r: BinaryReader, sname: str, pkg: "UAssetPackage") -> Any:
    if sname == "Guid":
        return r.read(16).hex()
    if sname in ("Vector", "Vector3d"):
        return (r.f64(), r.f64(), r.f64())
    if sname == "Vector3f":
        return (r.f32(), r.f32(), r.f32())
    if sname in ("Vector2D", "Vector2d"):
        return (r.f64(), r.f64())
    if sname == "Vector2f":
        return (r.f32(), r.f32())
    if sname in ("Vector4", "Vector4d"):
        return (r.f64(), r.f64(), r.f64(), r.f64())
    if sname == "Vector4f":
        return (r.f32(), r.f32(), r.f32(), r.f32())
    if sname in ("Rotator", "Rotator3d"):
        return (r.f64(), r.f64(), r.f64())
    if sname == "Rotator3f":
        return (r.f32(), r.f32(), r.f32())
    if sname in ("Quat", "Quat4d"):
        return (r.f64(), r.f64(), r.f64(), r.f64())
    if sname == "Quat4f":
        return (r.f32(), r.f32(), r.f32(), r.f32())
    if sname == "LinearColor":
        return (r.f32(), r.f32(), r.f32(), r.f32())
    if sname == "Color":
        b, g, red, a = r.u8(), r.u8(), r.u8(), r.u8()
        return (red, g, b, a)
    if sname in ("IntPoint", "Int32Point"):
        return (r.i32(), r.i32())
    if sname == "IntVector":
        return (r.i32(), r.i32(), r.i32())
    if sname in ("Box", "Box3d"):
        return {"min": (r.f64(), r.f64(), r.f64()), "max": (r.f64(), r.f64(), r.f64()), "valid": r.u8()}
    if sname == "Box3f":
        return {"min": (r.f32(), r.f32(), r.f32()), "max": (r.f32(), r.f32(), r.f32()), "valid": r.u8()}
    if sname == "PerPlatformInt":
        _b_cooked = r.u32()
        return r.i32()
    if sname == "PerPlatformFloat":
        _b_cooked = r.u32()
        return r.f32()
    if sname == "PerPlatformBool":
        _b_cooked = r.u32()
        return bool(r.u32())
    if sname == "PerQualityLevelInt":
        _b_cooked = r.u32()
        default = r.i32()
        cnt = r.i32()
        for _ in range(cnt):
            r.i32()
            r.i32()
        return default
    if sname == "PerQualityLevelFloat":
        _b_cooked = r.u32()
        default = r.f32()
        cnt = r.i32()
        for _ in range(cnt):
            r.i32()
            r.f32()
        return default
    if sname == "SoftObjectPath":
        pkg_n = pkg.read_fname(r)
        asset_n = pkg.read_fname(r)
        sub = r.fstring()
        return f"{pkg_n}.{asset_n}" + (f":{sub}" if sub else "")
    if sname == "GameplayTag":
        return pkg.read_fname(r)
    if sname == "GameplayTagContainer":
        cnt = r.i32()
        return [pkg.read_fname(r) for _ in range(cnt)]
    if sname == "FrameNumber":
        return r.i32()
    if sname == "RichCurveKey":
        return r.read(28).hex()
    if sname == "SkeletalMeshSamplingLODBuiltData":
        c1 = r.i32()
        r.skip(c1 * 4)
        c2 = r.i32()
        r.skip(c2 * 4)
        r.f32()
        return "<SamplingLODBuiltData>"
    return None


class UAssetPackage:
    """Parsed UE 5.6 cooked .uasset + .uexp (+ optional .ubulk) package."""

    def __init__(
        self,
        uasset: bytes,
        uexp: bytes,
        ubulk: bytes | None,
        schema: ReflectionSchema,
    ) -> None:
        self.schema = schema
        self.uasset = uasset
        self.uexp = uexp
        self.ubulk = ubulk

        magic, legacy_ver = struct.unpack_from("<Ii", uasset, 0)
        if magic != 0x9E2A83C1:
            raise ValueError(f"Invalid uasset magic: {hex(magic)}")

        # UE 5.6 (legacy_ver == -9): 24-byte header + 20-byte SavedHash + TotalHeaderSize(4) + CustomVersions
        pos = 44 if legacy_ver <= -9 else 24
        if legacy_ver <= -9:
            self.total_hdr_sz, cv_cnt = struct.unpack_from("<ii", uasset, pos)
            pos += 8 + cv_cnt * 20
        else:
            (cv_cnt,) = struct.unpack_from("<i", uasset, pos)
            pos += 4 + cv_cnt * 20
            (self.total_hdr_sz,) = struct.unpack_from("<i", uasset, pos)
            pos += 4

        r = BinaryReader(uasset, pos)
        self.pkg_name = r.fstring()
        self.pkg_flags = r.u32()
        name_cnt, name_off = r.i32(), r.i32()
        hdr_after_names = r.pos

        exp_cnt, exp_off, imp_cnt, imp_off = struct.unpack_from("<iiii", uasset, hdr_after_names + 16)
        (depends_off,) = struct.unpack_from("<i", uasset, hdr_after_names + 44)
        (data_res_off,) = struct.unpack_from("<i", uasset, hdr_after_names + 176)

        # NameMap
        self.names: List[str] = []
        nr = BinaryReader(uasset, name_off)
        for _ in range(name_cnt):
            self.names.append(nr.fstring())
            nr.skip(4)  # hashes

        # ImportMap
        imp_stride = (exp_off - imp_off) // imp_cnt if imp_cnt else 0
        self.imports: List[Dict[str, Any]] = []
        for i in range(imp_cnt):
            o = imp_off + i * imp_stride
            _cp_i, _cp_n, cn_i, cn_n, outer, on_i, on_n = struct.unpack_from("<iiiiiii", uasset, o)
            self.imports.append({
                "class": self.fname(cn_i, cn_n),
                "name": self.fname(on_i, on_n),
                "outer": outer,
            })

        # ExportMap
        exp_stride = (depends_off - exp_off) // exp_cnt if exp_cnt else 0
        self.exports: List[ExportEntry] = []
        for i in range(exp_cnt):
            o = exp_off + i * exp_stride
            cls_i, _sup_i, _tmpl_i, outer_i, on_i, on_n, _obj_flags = struct.unpack_from("<iiiiiiI", uasset, o)
            ser_sz, ser_off = struct.unpack_from("<qq", uasset, o + 28)
            self.exports.append(
                ExportEntry(
                    index=i + 1,
                    class_idx=cls_i,
                    class_name=self.ref_name(cls_i),
                    name=self.fname(on_i, on_n),
                    outer=outer_i,
                    size=ser_sz,
                    uexp_offset=ser_off - self.total_hdr_sz,
                )
            )

        # DataResourceMap (UE 5.4+ FObjectDataResource = 45 bytes each)
        self.data_resources: List[DataResource] = []
        if data_res_off > 0 and data_res_off + 8 <= len(uasset):
            _ver, cnt = struct.unpack_from("<ii", uasset, data_res_off)
            p = data_res_off + 8
            for _ in range(cnt):
                if p + 45 > len(uasset):
                    break
                fl, soff, _dsoff, ssz, rsz, outer, lfl = struct.unpack_from("<Iqqqqii", uasset, p + 1)
                p += 45
                self.data_resources.append(DataResource(fl, soff, ssz, rsz, outer, lfl))

    def fname(self, idx: int, num: int) -> str:
        s = self.names[idx] if 0 <= idx < len(self.names) else f"?{idx}"
        return f"{s}_{num - 1}" if num > 0 else s

    def read_fname(self, r: BinaryReader) -> str:
        return self.fname(r.i32(), r.i32())

    def ref_name(self, idx: int) -> str:
        if idx == 0:
            return "None"
        if idx < 0:
            imp = self.imports[-idx - 1]
            if imp["outer"] < 0:
                parent = self.imports[-imp["outer"] - 1]["name"]
                if parent.startswith("/"):
                    return f"{parent}.{imp['name']}"
            return imp["name"]
        if idx - 1 < len(self.exports):
            return f"Export:{self.exports[idx - 1].name}"
        return f"Export#{idx}"

    def _read_ftext(self, r: BinaryReader) -> str:
        _flags = r.u32()
        htype = r.i8()
        if htype == -1:
            has_cult = r.u32()
            return r.fstring() if has_cult else ""
        if htype == 0:
            _ns = r.fstring()
            _key = r.fstring()
            return r.fstring()
        return f"<FText:{htype}>"

    def read_unversioned_struct(
        self, r: BinaryReader, name: str, is_struct: bool = False
    ) -> Dict[str, Any]:
        frags: List[tuple[int, int, bool]] = []
        total_zero_bits = 0
        while True:
            packed = r.u16()
            skip = packed & 0x7F
            has_zeroes = bool((packed >> 7) & 1)
            is_last = bool((packed >> 8) & 1)
            val_num = (packed >> 9) & 0x7F
            frags.append((skip, val_num, has_zeroes))
            if has_zeroes:
                total_zero_bits += val_num
            if is_last:
                break

        if total_zero_bits == 0:
            zero_mask = b""
        elif total_zero_bits <= 8:
            zero_mask = r.read(1)
        elif total_zero_bits <= 16:
            zero_mask = r.read(2)
        else:
            zero_mask = r.read(((total_zero_bits + 31) // 32) * 4)

        zbit = 0
        slots = self.schema.get_unversioned_slots(name, is_struct=is_struct)
        out: Dict[str, Any] = {}
        prop_idx = 0
        for skip, val_num, has_zeroes in frags:
            prop_idx += skip
            for _ in range(val_num):
                is_zero = False
                if has_zeroes:
                    is_zero = bool((zero_mask[zbit >> 3] >> (zbit & 7)) & 1)
                    zbit += 1
                if prop_idx >= len(slots):
                    raise IndexError(f"Unversioned slot {prop_idx} out of range for {name} ({len(slots)})")
                prop, arr_i = slots[prop_idx]
                prop_idx += 1
                val = None if is_zero else self._read_prop_value(r, prop, in_map_key=False)
                key = prop["name"] if prop.get("array_dim", 1) == 1 else f"{prop['name']}[{arr_i}]"
                out[key] = val
        return out

    def _read_prop_value(self, r: BinaryReader, prop: Dict[str, Any], in_map_key: bool = False) -> Any:
        t = prop["type"]
        if t == "Bool":
            return bool(r.u8())
        if t == "Byte":
            return r.u8()
        if t == "Int8":
            return r.i8()
        if t == "Int16":
            return r.i16()
        if t == "UInt16":
            return r.u16()
        if t == "Int":
            return r.i32()
        if t == "UInt32":
            return r.u32()
        if t == "Int64":
            return r.i64()
        if t == "UInt64":
            return r.u64()
        if t == "Float":
            return r.f32()
        if t == "Double":
            return r.f64()
        if t == "Enum":
            # In UE 5.6 cooked packages, Enum keys inside TMap serialize as FName (8 bytes),
            # whereas regular unversioned Enum properties serialize as their UnderlyingType!
            if in_map_key:
                return self.read_fname(r)
            u = prop.get("underlying")
            return self._read_prop_value(r, u) if u else r.u8()
        if t == "Name":
            return self.read_fname(r)
        if t in ("Str", "Utf8Str", "AnsiStr"):
            return r.fstring()
        if t == "Text":
            return self._read_ftext(r)
        if t in ("Object", "Class", "WeakObject", "Interface"):
            return self.ref_name(r.i32())
        if t in ("SoftObject", "SoftClass"):
            pkg_n = self.read_fname(r)
            asset_n = self.read_fname(r)
            sub = r.fstring()
            return f"{pkg_n}.{asset_n}" + (f":{sub}" if sub else "")
        if t == "Array":
            cnt = r.i32()
            inner = prop["inner"]
            return [self._read_prop_value(r, inner) for _ in range(cnt)]
        if t == "Set":
            num_rem = r.i32()
            inner = prop["inner"]
            for _ in range(num_rem):
                self._read_prop_value(r, inner, in_map_key=True)
            cnt = r.i32()
            return [self._read_prop_value(r, inner, in_map_key=True) for _ in range(cnt)]
        if t == "Map":
            num_rem = r.i32()
            kp, vp = prop["key"], prop["value"]
            for _ in range(num_rem):
                self._read_prop_value(r, kp, in_map_key=True)
            cnt = r.i32()
            d: Dict[str, Any] = {}
            for _ in range(cnt):
                k = self._read_prop_value(r, kp, in_map_key=True)
                v = self._read_prop_value(r, vp)
                d[str(k)] = v
            return d
        if t == "Optional":
            has = r.u32()
            return self._read_prop_value(r, prop["inner"]) if has else None
        if t == "Struct":
            sname = prop.get("struct_name", "")
            atomic = _read_atomic_struct(r, sname, self)
            if atomic is not None:
                return atomic
            return self.read_unversioned_struct(r, sname, is_struct=True)
        raise NotImplementedError(f"Unsupported UE property type {t!r} on {prop.get('name')}")

    def read_export_properties(self, exp: ExportEntry) -> tuple[Dict[str, Any], BinaryReader]:
        cname = exp.class_name.split(".")[-1]
        r = BinaryReader(self.uexp, exp.uexp_offset)
        props = self.read_unversioned_struct(r, cname)
        return props, r
