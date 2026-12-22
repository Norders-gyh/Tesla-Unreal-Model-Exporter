"""UE 5.6 StaticMesh and SkeletalMesh LOD0 binary geometry & skeleton parsers."""

from __future__ import annotations

import struct
from dataclasses import dataclass, field
from typing import List, Optional, Tuple

import numpy as np

from .binary import BinaryReader
from .package import UAssetPackage


@dataclass
class MeshSection:
    material_index: int
    first_index: int
    num_triangles: int
    base_vertex: int = 0
    num_vertices: int = 0
    bone_map: List[int] = field(default_factory=list)


@dataclass
class BoneInfo:
    name: str
    parent: int
    rotation: Tuple[float, float, float, float]  # UE quaternion (x, y, z, w)
    translation: Tuple[float, float, float]  # UE cm (x, y, z)
    scale: Tuple[float, float, float]


@dataclass
class ParsedMesh:
    name: str
    positions: np.ndarray  # (N, 3) float32 in UE cm
    normals: np.ndarray  # (N, 3) float32 unit normals in UE space
    uvs: List[np.ndarray]  # list of (N, 2) float32 UV channels
    indices: np.ndarray  # (M,) uint32 triangle indices
    sections: List[MeshSection]
    materials: List[Tuple[str, str]]  # (slot_name, material_ref)
    bones: List[BoneInfo] = field(default_factory=list)
    joints: Optional[np.ndarray] = None  # (N, 4) uint16 global bone indices
    weights: Optional[np.ndarray] = None  # (N, 4) float32 normalized bone weights


def _decode_normals(tan_raw: bytes, num_verts: int, high_prec: bool) -> np.ndarray:
    if num_verts == 0 or not tan_raw:
        return np.zeros((num_verts, 3), dtype=np.float32)
    if high_prec:
        # FPackedRGBA16N x 2 = 16 bytes per vertex; TangentZ (normal) is bytes 8..16
        arr = np.frombuffer(tan_raw, dtype="<i2").reshape(num_verts, 8)
        n = arr[:, 4:7].astype(np.float32) / 32767.0
    else:
        # FPackedNormal x 2 = 8 bytes per vertex; TangentZ (normal) is bytes 4..8 (signed int8)
        arr = np.frombuffer(tan_raw, dtype="<i1").reshape(num_verts, 8)
        n = arr[:, 4:7].astype(np.float32) / 127.0
    norms = np.linalg.norm(n, axis=1, keepdims=True)
    norms = np.where(norms < 1e-6, 1.0, norms)
    return (n / norms).astype(np.float32)


def _decode_uvs(uv_raw: bytes, num_verts: int, num_uvs: int, full_prec: bool) -> List[np.ndarray]:
    if num_verts == 0 or num_uvs == 0 or not uv_raw:
        return []
    dtype = "<f4" if full_prec else "<f2"
    arr = np.frombuffer(uv_raw, dtype=dtype).reshape(num_verts, num_uvs, 2).astype(np.float32)
    # Replace NaN/Inf UVs cleanly
    arr = np.nan_to_num(arr, nan=0.0, posinf=0.0, neginf=0.0)
    return [arr[:, ch, :].copy() for ch in range(num_uvs)]


def parse_static_mesh(pkg: UAssetPackage) -> ParsedMesh:
    """Parse LOD0 of a UE 5.6 cooked UStaticMesh."""
    exp = next((e for e in pkg.exports if e.class_name.endswith("StaticMesh")), None)
    if exp is None:
        raise ValueError(f"No StaticMesh export in {pkg.pkg_name}")
    props, r = pkg.read_export_properties(exp)

    materials: List[Tuple[str, str]] = []
    for sm in props.get("StaticMaterials") or []:
        if isinstance(sm, dict):
            slot = str(sm.get("MaterialSlotName") or f"Slot_{len(materials)}")
            mref = str(sm.get("MaterialInterface") or "None")
            materials.append((slot, mref))

    if r.u32():  # bHasGuid
        r.skip(16)
    r.u16()  # strip flags
    _b_cooked = r.u32()
    _body_setup = r.i32()
    _nav_col = r.i32()
    r.skip(16)  # LightingGuid
    for _ in range(r.i32()):
        r.i32()  # Sockets

    num_lods = r.i32()
    if num_lods <= 0:
        raise ValueError(f"StaticMesh {exp.name} has 0 LODs")

    # LOD 0
    _lod_strip = r.u16()
    num_sec = r.i32()
    sections: List[MeshSection] = []
    max_vert_idx = 0
    for _ in range(num_sec):
        mat_i = r.i32()
        first_i = r.u32()
        num_t = r.u32()
        min_v = r.u32()
        max_v = r.u32()
        r.skip(20)  # 5 uint32 bool flags
        max_vert_idx = max(max_vert_idx, max_v)
        sections.append(MeshSection(material_index=mat_i, first_index=first_i, num_triangles=num_t))

    # Bounds(56) + MaxDeviation(4) + flags (12 bytes) -> verify PositionVertexBuffer stride=12
    r.skip(56)
    _max_dev = r.f32()
    # Locate PositionVertexBuffer right after inline flags (handles minor UE 5.x flag padding variations)
    expected_verts = max_vert_idx + 1
    p_inline = pkg.uexp.find(struct.pack("<II", 12, expected_verts), r.pos, min(len(pkg.uexp), r.pos + 96))
    if p_inline != -1:
        r.seek(p_inline)
        br = r
    elif pkg.ubulk is not None and len(pkg.ubulk) > 32:
        p_bulk = pkg.ubulk.find(struct.pack("<II", 12, expected_verts), 0, min(len(pkg.ubulk), 128))
        if p_bulk == -1:
            raise ValueError(f"Could not locate PositionVertexBuffer for StaticMesh {exp.name}")
        br = BinaryReader(pkg.ubulk, p_bulk)
    else:
        raise ValueError(f"Could not locate PositionVertexBuffer for StaticMesh {exp.name}")

    # PositionVertexBuffer
    _p_stride = br.i32()
    p_cnt = br.i32()
    _, _, p_raw = br.bulk_array()
    positions = np.frombuffer(p_raw, dtype="<f4").reshape(p_cnt, 3).copy()

    # StaticMeshVertexBuffer
    _vb_strip = br.u16()
    num_uvs = br.i32()
    vb_verts = br.i32()
    full_uv = bool(br.u32())
    hi_tan = bool(br.u32())
    _, _, tan_raw = br.bulk_array()
    _, _, uv_raw = br.bulk_array()
    normals = _decode_normals(tan_raw, vb_verts, hi_tan)
    uvs = _decode_uvs(uv_raw, vb_verts, num_uvs, full_uv)

    # ColorVertexBuffer
    _col_strip = br.u16()
    _col_stride = br.i32()
    col_verts = br.i32()
    if col_verts > 0:
        br.bulk_array()

    # FRawStaticIndexBuffer
    is_32bit = bool(br.u32())
    _, _, idx_raw = br.bulk_array()
    indices = np.frombuffer(idx_raw, dtype="<u4" if is_32bit else "<u2").astype(np.uint32)

    return ParsedMesh(
        name=exp.name,
        positions=positions,
        normals=normals,
        uvs=uvs,
        indices=indices,
        sections=sections,
        materials=materials,
    )


def _parse_skel_lod_buffers(
    buf: bytes,
    start_pos: int,
    sections: List[MeshSection],
    num_bones: int,
) -> Tuple[np.ndarray, np.ndarray, List[np.ndarray], np.ndarray, Optional[np.ndarray], Optional[np.ndarray]]:
    br = BinaryReader(buf, start_pos)
    _b_strip = br.u16()

    # MultiSizeIndexContainer
    idx_data_sz = br.u8()
    _, _, idx_raw = br.bulk_array()
    indices = np.frombuffer(idx_raw, dtype="<u4" if idx_data_sz == 4 else "<u2").astype(np.uint32)

    # PositionVertexBuffer
    _p_stride = br.i32()
    p_cnt = br.i32()
    _, _, p_raw = br.bulk_array()
    positions = np.frombuffer(p_raw, dtype="<f4").reshape(p_cnt, 3).copy()

    # StaticMeshVertexBuffer
    _vb_strip = br.u16()
    num_uvs = br.i32()
    vb_verts = br.i32()
    full_uv = bool(br.u32())
    hi_tan = bool(br.u32())
    _, _, tan_raw = br.bulk_array()
    _, _, uv_raw = br.bulk_array()
    normals = _decode_normals(tan_raw, vb_verts, hi_tan)
    uvs = _decode_uvs(uv_raw, vb_verts, num_uvs, full_uv)

    # SkinWeightVertexBuffer
    joints: Optional[np.ndarray] = None
    weights: Optional[np.ndarray] = None
    if br.remaining() >= 34 and num_bones > 0:
        try:
            _sw_strip = br.u16()
            b_var = bool(br.u32())
            max_inf = br.u32()
            _num_bw = br.u32()
            sw_verts = br.u32()
            use_16_idx = bool(br.u32())
            use_16_wt = bool(br.u32())
            _, _, sw_raw = br.bulk_array()
            if not b_var and sw_verts == p_cnt and max_inf in (4, 8):
                idx_bytes = 2 if use_16_idx else 1
                wt_bytes = 2 if use_16_wt else 1
                stride = max_inf * (idx_bytes + wt_bytes)
                if len(sw_raw) >= sw_verts * stride:
                    raw_mat = np.frombuffer(sw_raw[: sw_verts * stride], dtype=np.uint8).reshape(sw_verts, stride)
                    idx_part = raw_mat[:, : max_inf * idx_bytes]
                    wt_part = raw_mat[:, max_inf * idx_bytes :]
                    local_j = (
                        np.frombuffer(idx_part.tobytes(), dtype="<u2" if use_16_idx else "<u1")
                        .reshape(sw_verts, max_inf)[:, :4]
                        .astype(np.uint16)
                    )
                    w_raw = (
                        np.frombuffer(wt_part.tobytes(), dtype="<u2" if use_16_wt else "<u1")
                        .reshape(sw_verts, max_inf)[:, :4]
                        .astype(np.float32)
                    )
                    w_raw /= 65535.0 if use_16_wt else 255.0
                    # Map section-local bone indices through each section's BoneMap -> global skeleton indices
                    global_j = np.zeros_like(local_j)
                    for sec in sections:
                        if not sec.bone_map or sec.num_vertices == 0:
                            continue
                        bmap = np.array(sec.bone_map, dtype=np.uint16)
                        v0 = sec.base_vertex
                        v1 = min(sw_verts, v0 + sec.num_vertices)
                        clipped = np.clip(local_j[v0:v1], 0, len(bmap) - 1)
                        global_j[v0:v1] = bmap[clipped]
                    # Normalize weights so each vertex sums to 1.0 (required by glTF 2.0)
                    w_sum = w_raw.sum(axis=1, keepdims=True)
                    zero_mask = w_sum[:, 0] < 1e-6
                    w_raw[zero_mask, 0] = 1.0
                    w_sum = np.where(w_sum < 1e-6, 1.0, w_sum)
                    weights = (w_raw / w_sum).astype(np.float32)
                    joints = global_j
        except Exception:
            joints = None
            weights = None

    return positions, normals, uvs, indices, joints, weights


def parse_skeletal_mesh(pkg: UAssetPackage) -> ParsedMesh:
    """Parse LOD0 of a UE 5.6 cooked USkeletalMesh (both .ubulk-streamed and inline .uexp)."""
    exp = next((e for e in pkg.exports if e.class_name.endswith("SkeletalMesh")), None)
    if exp is None:
        raise ValueError(f"No SkeletalMesh export in {pkg.pkg_name}")
    _props, r = pkg.read_export_properties(exp)

    if r.u32():  # bHasGuid
        r.skip(16)
    r.u16()  # strip
    r.skip(56)  # ImportedBounds (7 doubles)

    # FSkeletalMaterial[] (44 bytes each in UE 5.6)
    num_mats = r.i32()
    materials: List[Tuple[str, str]] = []
    for _ in range(num_mats):
        mat_i = r.i32()
        slot = pkg.read_fname(r)
        _b_shad = r.u32()
        r.skip(24)  # FMeshUVChannelInfo
        _overlay = r.i32()
        materials.append((slot, pkg.ref_name(mat_i)))

    # FReferenceSkeleton
    num_bones = r.i32()
    bones: List[BoneInfo] = []
    raw_bones = [(pkg.read_fname(r), r.i32()) for _ in range(num_bones)]
    num_poses = r.i32()
    for i in range(num_poses):
        rot = (r.f64(), r.f64(), r.f64(), r.f64())
        trans = (r.f64(), r.f64(), r.f64())
        scale = (r.f64(), r.f64(), r.f64())
        bname, parent = raw_bones[i]
        bones.append(BoneInfo(name=bname, parent=parent, rotation=rot, translation=trans, scale=scale))
    num_map = r.i32()
    for _ in range(num_map):
        pkg.read_fname(r)
        r.i32()

    _b_cooked = r.u32()
    num_lods = r.i32()
    if num_lods <= 0:
        raise ValueError(f"SkeletalMesh {exp.name} has 0 LODs")

    # LOD 0 metadata
    _lod_strip = r.u16()
    r.skip(8)
    req_cnt = r.i32()
    r.skip(req_cnt * 2)  # RequiredBones

    sec_cnt = r.i32()
    sections: List[MeshSection] = []
    for _ in range(sec_cnt):
        _s_strip = r.u16()
        mat_i = r.u16()
        base_idx = r.u32()
        num_tris = r.u32()
        _b_recomp = r.u32()
        _recomp_mask = r.u8()
        _b_cast_shad = r.u32()
        _b_vis_rt = r.u32()
        base_v = r.u32()
        cloth_cnt = r.i32()
        if cloth_cnt > 0:
            raise NotImplementedError(f"ClothMappingData not supported in {exp.name}")
        bm_cnt = r.i32()
        bone_map = list(struct.unpack_from(f"<{bm_cnt}H", r.buf, r.pos))
        r.skip(bm_cnt * 2)
        num_verts = r.u32()
        _max_inf = r.i32()
        _corresp_cloth = r.i16()
        r.skip(20)  # ClothingData
        _dup_or_flags = r.u32()
        sections.append(
            MeshSection(
                material_index=mat_i,
                first_index=base_idx,
                num_triangles=num_tris,
                base_vertex=base_v,
                num_vertices=num_verts,
                bone_map=bone_map,
            )
        )

    # ActiveBoneIndices
    act_cnt = r.i32()
    r.skip(act_cnt * 2)

    # Determine whether LOD0 buffers are streamed in .ubulk or inlined in .uexp
    if pkg.data_resources:
        res0 = pkg.data_resources[0]
        if res0.is_in_ubulk and pkg.ubulk is not None and res0.serial_size > 0:
            buf = pkg.ubulk[res0.serial_offset : res0.serial_offset + res0.serial_size]
            positions, normals, uvs, indices, joints, weights = _parse_skel_lod_buffers(
                buf, 0, sections, len(bones)
            )
        elif not res0.is_in_ubulk and res0.serial_size > 0:
            buf = pkg.uexp[res0.serial_offset : res0.serial_offset + res0.serial_size]
            # Inline LOD0 DataResources in UE 5.6 begin with a 6-byte inline header
            # before _b_strip (u16) + MultiSizeIndexContainer (u8 data_sz + u32 elem_sz + u32 count).
            total_idx = sum(s.num_triangles * 3 for s in sections)
            pat_u32 = struct.pack("<BII", 4, 4, total_idx)
            pat_u16 = struct.pack("<BII", 2, 2, total_idx)
            hit = buf.find(pat_u32, 0, min(len(buf), 64))
            if hit == -1:
                hit = buf.find(pat_u16, 0, min(len(buf), 64))
            if hit >= 2:
                start = hit - 2
            elif len(buf) > 8 and buf[6:8] == b"\x05\x00":
                start = 6
            else:
                start = 0
            positions, normals, uvs, indices, joints, weights = _parse_skel_lod_buffers(
                buf, start, sections, len(bones)
            )
        else:
            raise ValueError(f"Empty LOD0 DataResource for SkeletalMesh {exp.name}")
    else:
        # Inline LOD0 right inside .uexp (e.g. SK_Bayberry_Glass_Exterior which has no .ubulk!)
        # Locate MultiSizeIndexContainer right after LOD0 metadata
        total_idx = sum(s.num_triangles * 3 for s in sections)
        pat_u16 = struct.pack("<BII", 2, 2, total_idx)
        pat_u32 = struct.pack("<BII", 4, 4, total_idx)
        p_hit = pkg.uexp.find(pat_u32, r.pos, min(len(pkg.uexp), r.pos + 512))
        if p_hit == -1:
            p_hit = pkg.uexp.find(pat_u16, r.pos, min(len(pkg.uexp), r.pos + 512))
        if p_hit == -1:
            raise ValueError(f"Could not locate inline LOD0 buffers for SkeletalMesh {exp.name}")
        positions, normals, uvs, indices, joints, weights = _parse_skel_lod_buffers(
            pkg.uexp, p_hit - 2, sections, len(bones)
        )

    return ParsedMesh(
        name=exp.name,
        positions=positions,
        normals=normals,
        uvs=uvs,
        indices=indices,
        sections=sections,
        materials=materials,
        bones=bones,
        joints=joints,
        weights=weights,
    )


def subdivide_tire_mesh(mesh: ParsedMesh, levels: int = 2) -> ParsedMesh:
    """Cylindrically subdivide a low-poly tire StaticMesh around its UE Y axle into a smooth circular profile."""
    if levels <= 0 or mesh.bones or len(mesh.positions) == 0:
        return mesh

    pos = mesh.positions.astype(np.float64)
    nrm = mesh.normals.astype(np.float64)
    uvs = [u.astype(np.float64) for u in mesh.uvs]
    sections = list(mesh.sections)
    indices = mesh.indices.astype(np.uint32)

    for _ in range(levels):
        nv = len(pos)
        new_sec_indices: List[np.ndarray] = []
        new_sections: List[MeshSection] = []
        edge_map: dict[Tuple[int, int], int] = {}
        e_a: List[int] = []
        e_b: List[int] = []
        cursor = 0

        for sec in sections:
            if sec.num_triangles <= 0:
                continue
            tris = indices[sec.first_index : sec.first_index + sec.num_triangles * 3].reshape(-1, 3)
            nt = len(tris)
            m01 = np.empty(nt, dtype=np.uint32)
            m12 = np.empty(nt, dtype=np.uint32)
            m20 = np.empty(nt, dtype=np.uint32)

            for ti in range(nt):
                i0, i1, i2 = int(tris[ti, 0]), int(tris[ti, 1]), int(tris[ti, 2])
                for slot_arr, a, b in ((m01, i0, i1), (m12, i1, i2), (m20, i2, i0)):
                    key = (a, b) if a < b else (b, a)
                    mid_idx = edge_map.get(key)
                    if mid_idx is None:
                        mid_idx = nv + len(e_a)
                        edge_map[key] = mid_idx
                        e_a.append(a)
                        e_b.append(b)
                    slot_arr[ti] = mid_idx

            v0, v1, v2 = tris[:, 0], tris[:, 1], tris[:, 2]
            sub_tris = np.empty((nt * 4, 3), dtype=np.uint32)
            sub_tris[0::4] = np.column_stack([v0, m01, m20])
            sub_tris[1::4] = np.column_stack([m01, v1, m12])
            sub_tris[2::4] = np.column_stack([m20, m12, v2])
            sub_tris[3::4] = np.column_stack([m01, m12, m20])
            flat = sub_tris.reshape(-1)
            new_sections.append(
                MeshSection(
                    material_index=sec.material_index,
                    first_index=cursor,
                    num_triangles=nt * 4,
                )
            )
            new_sec_indices.append(flat)
            cursor += len(flat)

        if not e_a:
            break

        ia = np.array(e_a, dtype=np.int64)
        ib = np.array(e_b, dtype=np.int64)
        pa, pb = pos[ia], pos[ib]
        ra = np.hypot(pa[:, 0], pa[:, 2])
        rb = np.hypot(pb[:, 0], pb[:, 2])
        rmid = 0.5 * (ra + rb)
        ymid = 0.5 * (pa[:, 1] + pb[:, 1])

        # Project midpoint radially onto exact circular arc of radius rmid around UE Y-axis
        ua_x = np.where(ra > 1e-5, pa[:, 0] / np.maximum(ra, 1e-5), 1.0)
        ua_z = np.where(ra > 1e-5, pa[:, 2] / np.maximum(ra, 1e-5), 0.0)
        ub_x = np.where(rb > 1e-5, pb[:, 0] / np.maximum(rb, 1e-5), 1.0)
        ub_z = np.where(rb > 1e-5, pb[:, 2] / np.maximum(rb, 1e-5), 0.0)
        ux = ua_x + ub_x
        uz = ua_z + ub_z
        ulen = np.hypot(ux, uz)
        ux = np.where(ulen > 1e-5, ux / np.maximum(ulen, 1e-5), ua_x)
        uz = np.where(ulen > 1e-5, uz / np.maximum(ulen, 1e-5), ua_z)
        pmid = np.column_stack([rmid * ux, ymid, rmid * uz])

        # Cylindrical normal interpolation (radial, axial, tangential) so tire sidewalls & shoulders are silky-smooth
        na, nb = nrm[ia], nrm[ib]
        nra = na[:, 0] * ua_x + na[:, 2] * ua_z
        nta = -na[:, 0] * ua_z + na[:, 2] * ua_x
        nrb = nb[:, 0] * ub_x + nb[:, 2] * ub_z
        ntb = -nb[:, 0] * ub_z + nb[:, 2] * ub_x
        nr = 0.5 * (nra + nrb)
        nt_c = 0.5 * (nta + ntb)
        ny = 0.5 * (na[:, 1] + nb[:, 1])
        nmid = np.column_stack([nr * ux - nt_c * uz, ny, nr * uz + nt_c * ux])
        nlen = np.linalg.norm(nmid, axis=1, keepdims=True)
        nmid = nmid / np.maximum(nlen, 1e-6)

        pos = np.vstack([pos, pmid])
        nrm = np.vstack([nrm, nmid])
        uvs = [np.vstack([u, 0.5 * (u[ia] + u[ib])]) for u in uvs]
        indices = np.concatenate(new_sec_indices).astype(np.uint32)
        sections = new_sections

    return ParsedMesh(
        name=mesh.name,
        positions=pos.astype(np.float32),
        normals=nrm.astype(np.float32),
        uvs=[u.astype(np.float32) for u in uvs],
        indices=indices,
        sections=sections,
        materials=mesh.materials,
    )
