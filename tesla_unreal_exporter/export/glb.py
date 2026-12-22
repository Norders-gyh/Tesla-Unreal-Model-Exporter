"""Pure-Python Khronos glTF 2.0 binary (.glb) writer optimized for Blender import.

Coordinate convention:
- Unreal Engine: Left-handed, Z-up, centimeters (+X forward, +Y right, +Z up).
- glTF 2.0:      Right-handed, Y-up, meters (+X left, +Y up, +Z forward).
- Linear map:    (x_g, y_g, z_g) = (-y_ue * 0.01, z_ue * 0.01, x_ue * 0.01).
  Since det(T) = -1 and UE triangles have CW/inverted RH cross product relative to
  vertex normals, triangle index order (i0, i1, i2) stays CCW outward-facing in glTF!
- In Blender's glTF importer: glTF +Y becomes Blender +Z (Up) and glTF +Z becomes
  Blender -Y (Front), placing the vehicle right-side-up, facing Front, in real meters.
"""

from __future__ import annotations

import json
import math
import struct
from pathlib import Path
from typing import Any, Dict, List, Optional, Tuple

import numpy as np
from PIL import Image

from ..unreal.material import ResolvedMaterial
from ..unreal.mesh import BoneInfo, ParsedMesh
from ..unreal.package import UAssetPackage
from ..unreal.pak import PakVFS
from ..unreal.reflection import ReflectionSchema
from ..unreal.texture import parse_texture2d

# Change-of-basis matrix A: v_gltf = A @ v_ue (ignoring 0.01 cm->m scale)
_A_MAT = np.array(
    [
        [0.0, -1.0, 0.0],
        [0.0, 0.0, 1.0],
        [1.0, 0.0, 0.0],
    ],
    dtype=np.float64,
)


def ue_pos_to_gltf(pos_cm: np.ndarray) -> np.ndarray:
    """Convert (N, 3) UE positions (cm) to glTF meters (float32)."""
    out = np.empty_like(pos_cm, dtype=np.float32)
    out[:, 0] = -pos_cm[:, 1] * 0.01
    out[:, 1] = pos_cm[:, 2] * 0.01
    out[:, 2] = pos_cm[:, 0] * 0.01
    return out


def ue_vec_to_gltf(vec: np.ndarray) -> np.ndarray:
    """Convert (N, 3) UE unit vectors (normals) to glTF space (float32)."""
    out = np.empty_like(vec, dtype=np.float32)
    out[:, 0] = -vec[:, 1]
    out[:, 1] = vec[:, 2]
    out[:, 2] = vec[:, 0]
    norms = np.linalg.norm(out, axis=1, keepdims=True)
    norms = np.where(norms < 1e-6, 1.0, norms)
    return (out / norms).astype(np.float32)


def ue_point_to_gltf(t: Tuple[float, float, float]) -> Tuple[float, float, float]:
    return (-t[1] * 0.01, t[2] * 0.01, t[0] * 0.01)


def _quat_to_mat3(q: Tuple[float, float, float, float]) -> np.ndarray:
    x, y, z, w = q
    n = math.sqrt(x * x + y * y + z * z + w * w)
    if n < 1e-8:
        return np.eye(3, dtype=np.float64)
    x, y, z, w = x / n, y / n, z / n, w / n
    return np.array(
        [
            [1 - 2 * (y * y + z * z), 2 * (x * y - z * w), 2 * (x * z + y * w)],
            [2 * (x * y + z * w), 1 - 2 * (x * x + z * z), 2 * (y * z - x * w)],
            [2 * (x * z - y * w), 2 * (y * z + x * w), 1 - 2 * (x * x + y * y)],
        ],
        dtype=np.float64,
    )


def _mat3_to_quat(m: np.ndarray) -> Tuple[float, float, float, float]:
    tr = float(m[0, 0] + m[1, 1] + m[2, 2])
    if tr > 0.0:
        s = math.sqrt(tr + 1.0) * 2.0
        w = 0.25 * s
        x = (m[2, 1] - m[1, 2]) / s
        y = (m[0, 2] - m[2, 0]) / s
        z = (m[1, 0] - m[0, 1]) / s
    elif m[0, 0] > m[1, 1] and m[0, 0] > m[2, 2]:
        s = math.sqrt(1.0 + m[0, 0] - m[1, 1] - m[2, 2]) * 2.0
        w = (m[2, 1] - m[1, 2]) / s
        x = 0.25 * s
        y = (m[0, 1] + m[1, 0]) / s
        z = (m[0, 2] + m[2, 0]) / s
    elif m[1, 1] > m[2, 2]:
        s = math.sqrt(1.0 + m[1, 1] - m[0, 0] - m[2, 2]) * 2.0
        w = (m[0, 2] - m[2, 0]) / s
        x = (m[0, 1] + m[1, 0]) / s
        y = 0.25 * s
        z = (m[1, 2] + m[2, 1]) / s
    else:
        s = math.sqrt(1.0 + m[2, 2] - m[0, 0] - m[1, 1]) * 2.0
        w = (m[1, 0] - m[0, 1]) / s
        x = (m[0, 2] + m[2, 0]) / s
        y = (m[1, 2] + m[2, 1]) / s
        z = 0.25 * s
    n = math.sqrt(x * x + y * y + z * z + w * w)
    if n < 1e-8:
        return (0.0, 0.0, 0.0, 1.0)
    return (x / n, y / n, z / n, w / n)


def ue_quat_to_gltf(q: Tuple[float, float, float, float]) -> Tuple[float, float, float, float]:
    """Conjugate a UE quaternion rotation matrix by the basis change A: R_g = A @ R_ue @ A^T."""
    r_ue = _quat_to_mat3(q)
    r_g = _A_MAT @ r_ue @ _A_MAT.T
    return _mat3_to_quat(r_g)


def ue_rotator_to_gltf_quat(rot_deg: Tuple[float, float, float]) -> Tuple[float, float, float, float]:
    """Convert UE FRotator(Pitch, Yaw, Roll) in degrees -> glTF quaternion."""
    pitch, yaw, roll = (math.radians(a) for a in rot_deg)
    cp, sp = math.cos(pitch), math.sin(pitch)
    cy, sy = math.cos(yaw), math.sin(yaw)
    cr, sr = math.cos(roll), math.sin(roll)
    # UE FRotationMatrix (row-vector convention transposed to column-vector):
    r_ue = np.array(
        [
            [cp * cy, sr * sp * cy - cr * sy, -(cr * sp * cy + sr * sy)],
            [cp * sy, sr * sp * sy + cr * cy, -(cr * sp * sy - sr * cy)],
            [sp, -sr * cp, cr * cp],
        ],
        dtype=np.float64,
    )
    r_g = _A_MAT @ r_ue @ _A_MAT.T
    return _mat3_to_quat(r_g)


def ue_scale_to_gltf(s: Tuple[float, float, float]) -> Tuple[float, float, float]:
    return (float(s[1]), float(s[2]), float(s[0]))


def _trs_mat4(
    t: Tuple[float, float, float],
    q: Tuple[float, float, float, float],
    s: Tuple[float, float, float],
) -> np.ndarray:
    m = np.eye(4, dtype=np.float64)
    r = _quat_to_mat3(q)
    m[:3, :3] = r * np.array(s, dtype=np.float64)[None, :]
    m[:3, 3] = t
    return m


def ue_trs_to_gltf_mat4(
    translation_ue: Optional[Tuple[float, float, float]] = None,
    rotation_ue_deg: Optional[Tuple[float, float, float]] = None,
    scale_ue: Optional[Tuple[float, float, float]] = None,
) -> np.ndarray:
    """Build a 4x4 glTF node matrix from UE translation (cm), rotator (deg), and scale."""
    t_g = ue_point_to_gltf(translation_ue) if translation_ue else (0.0, 0.0, 0.0)
    q_g = ue_rotator_to_gltf_quat(rotation_ue_deg) if rotation_ue_deg else (0.0, 0.0, 0.0, 1.0)
    s_g = ue_scale_to_gltf(scale_ue) if scale_ue else (1.0, 1.0, 1.0)
    return _trs_mat4(t_g, q_g, s_g)


def decompose_trs_mat4(
    m: np.ndarray,
) -> Tuple[Tuple[float, float, float], Tuple[float, float, float, float], Tuple[float, float, float]]:
    """Decompose an affine 4x4 glTF TRS matrix (without shear) into (translation, rotation_quat, scale)."""
    t = (float(m[0, 3]), float(m[1, 3]), float(m[2, 3]))
    sx = float(np.linalg.norm(m[:3, 0])) or 1.0
    sy = float(np.linalg.norm(m[:3, 1])) or 1.0
    sz = float(np.linalg.norm(m[:3, 2])) or 1.0
    if np.linalg.det(m[:3, :3]) < 0.0:
        sx = -sx
    r = np.column_stack([m[:3, 0] / sx, m[:3, 1] / sy, m[:3, 2] / sz])
    q = _mat3_to_quat(r)
    return t, q, (sx, sy, sz)


class GlbBuilder:
    """Builds a self-contained glTF 2.0 binary (.glb) with meshes, PBR textures, and armature."""

    def __init__(
        self,
        vfs: PakVFS,
        schema: ReflectionSchema,
        max_texture_size: int = 2048,
        flip_normal_y: bool = True,
    ) -> None:
        self.vfs = vfs
        self.schema = schema
        self.max_texture_size = max_texture_size
        self.flip_normal_y = flip_normal_y

        self._bin = bytearray()
        self.buffer_views: List[Dict[str, Any]] = []
        self.accessors: List[Dict[str, Any]] = []
        self.images: List[Dict[str, Any]] = []
        self.textures: List[Dict[str, Any]] = []
        self.samplers: List[Dict[str, Any]] = [
            {"magFilter": 9729, "minFilter": 9987, "wrapS": 10497, "wrapT": 10497}
        ]
        self.materials: List[Dict[str, Any]] = []
        self.meshes: List[Dict[str, Any]] = []
        self.nodes: List[Dict[str, Any]] = []
        self.skins: List[Dict[str, Any]] = []
        self.root_children: List[int] = []
        self.extensions_used: set[str] = set()
        self.node_world_mats: Dict[int, np.ndarray] = {}

        self._tex_cache: Dict[Tuple[str, str], Optional[int]] = {}
        self._mat_cache: Dict[str, int] = {}

    def _add_buffer_view(self, data: bytes, target: Optional[int] = None) -> int:
        # 4-byte align
        pad = (-len(self._bin)) & 3
        if pad:
            self._bin.extend(b"\x00" * pad)
        offset = len(self._bin)
        self._bin.extend(data)
        bv: Dict[str, Any] = {"buffer": 0, "byteOffset": offset, "byteLength": len(data)}
        if target is not None:
            bv["target"] = target
        idx = len(self.buffer_views)
        self.buffer_views.append(bv)
        return idx

    def _add_accessor(
        self,
        arr: np.ndarray,
        component_type: int,
        acc_type: str,
        target: Optional[int] = None,
        include_minmax: bool = False,
    ) -> int:
        raw = np.ascontiguousarray(arr).tobytes()
        bv = self._add_buffer_view(raw, target=target)
        acc: Dict[str, Any] = {
            "bufferView": bv,
            "componentType": component_type,
            "count": int(arr.shape[0]),
            "type": acc_type,
        }
        if include_minmax and arr.size > 0:
            acc["min"] = [float(x) for x in arr.min(axis=0)]
            acc["max"] = [float(x) for x in arr.max(axis=0)]
        idx = len(self.accessors)
        self.accessors.append(acc)
        return idx

    def _add_texture_from_ref(self, tex_ref: Optional[str], mode: str = "color") -> Optional[int]:
        """Decode a UE Texture2D into an embedded glTF PNG image/texture."""
        if not tex_ref:
            return None
        key = (tex_ref.lower(), mode)
        if key in self._tex_cache:
            return self._tex_cache[key]

        vpath = self.vfs.resolve_game_path(tex_ref, ".uasset")
        if not vpath:
            self._tex_cache[key] = None
            return None
        try:
            uasset, uexp, ubulk = self.vfs.read_asset_files(vpath)
            pkg = UAssetPackage(uasset, uexp, ubulk, self.schema)
            dtex = parse_texture2d(pkg)
            img = dtex.image
            if mode == "normal" and self.flip_normal_y:
                # UE stores DirectX normal maps (Y-down); glTF / Blender expects OpenGL (Y-up).
                # Android ASTC normal maps often use NormalLA swizzle (X replicated in R==G==B, Y stored in Alpha!),
                # while BC5/RG normal maps store X in R and Y in G with B near 0/128.
                arr = np.array(img.convert("RGBA"), dtype=np.uint8)
                rg_diff = int(np.abs(arr[:, :, 0].astype(np.int16) - arr[:, :, 1].astype(np.int16)).max())
                rb_diff = int(np.abs(arr[:, :, 0].astype(np.int16) - arr[:, :, 2].astype(np.int16)).max())
                a_span = int(arr[:, :, 3].max()) - int(arr[:, :, 3].min())
                is_normal_la = (rg_diff <= 2 and rb_diff <= 2 and a_span > 4)

                y_src = arr[:, :, 3].copy() if is_normal_la else arr[:, :, 1].copy()
                nx = (arr[:, :, 0].astype(np.float32) / 127.5) - 1.0
                ny = 1.0 - (y_src.astype(np.float32) / 127.5)  # flip Y: DirectX -> OpenGL
                arr[:, :, 1] = 255 - y_src
                if is_normal_la or float(arr[:, :, 2].mean()) < 200.0:
                    nz = np.sqrt(np.clip(1.0 - nx * nx - ny * ny, 0.0, 1.0))
                    arr[:, :, 2] = np.clip((nz * 0.5 + 0.5) * 255.0, 128, 255).astype(np.uint8)
                arr[:, :, 3] = 255
                img = Image.fromarray(arr, mode="RGBA")
            elif mode == "roughness_only":
                # Pack grayscale roughness into glTF metallicRoughness G channel (R=255, G=rough, B=0)
                g = img.convert("L")
                r = Image.new("L", g.size, 255)
                b = Image.new("L", g.size, 0)
                img = Image.merge("RGB", (r, g, b))
            elif mode == "orm":
                # glTF metallicRoughnessTexture requires R=AO, G=Roughness, B=Metallic.
                # Some Tesla Unreal assets pack MRA (R=Metallic, G=Roughness, B=AO) where R~0 and B>60;
                # detect and swizzle R<->B so leather/seats/interiors never turn metallic with black AO.
                rgb = img.convert("RGB")
                arr = np.array(rgb, dtype=np.uint8)
                r_mean = float(arr[:, :, 0].mean())
                b_mean = float(arr[:, :, 2].mean())
                if r_mean < 40.0 and b_mean > 60.0:
                    arr = arr[:, :, [2, 1, 0]].copy()
                # Lift extreme AO floor gently so interiors don't crush to pitch black under standard IBL
                arr[:, :, 0] = np.clip(arr[:, :, 0].astype(np.int32) * 0.65 + 90, 90, 255).astype(np.uint8)
                img = Image.fromarray(arr, mode="RGB")
            elif mode == "orm_metal":
                # Metallic alloy wheels (e.g. Uberhelix 20) where UE stores AO in R, Roughness in G,
                # and relies on scalar MetallicMultiplier (leaving B near 0).
                rgb = img.convert("RGB")
                arr = np.array(rgb, dtype=np.uint8)
                if float(arr[:, :, 2].mean()) < 25.0:
                    arr[:, :, 2] = 225
                arr[:, :, 0] = np.clip(arr[:, :, 0].astype(np.int32) * 0.6 + 102, 102, 255).astype(np.uint8)
                img = Image.fromarray(arr, mode="RGB")
            elif mode == "ao":
                img = img.convert("L").convert("RGB")
            elif mode == "height_to_normal":
                # Derive a 1:1 UV-aligned tangent-space OpenGL normal map directly from a tire tread/sidewall
                # albedo/height map (e.g. T_Wheel_Tire_BC_M3 -> crisp 3D tread blocks, drainage grooves & sidewall text
                # with zero UV seams!).
                gray = np.array(img.convert("L"), dtype=np.float32) / 255.0
                # Lift dark rubber dynamic range (0..0.22 -> 0..1.0) so tread grooves & embossed sidewall text have crisp relief
                hi = float(np.percentile(gray, 99.5))
                if hi > 1e-3:
                    h = np.clip(gray / hi, 0.0, 1.25)
                else:
                    h = gray
                # 3x3 Sobel gradient with wrap-around padding
                hp = np.pad(h, 1, mode="wrap")
                dx = (
                    (hp[:-2, 2:] + 2.0 * hp[1:-1, 2:] + hp[2:, 2:])
                    - (hp[:-2, :-2] + 2.0 * hp[1:-1, :-2] + hp[2:, :-2])
                ) * (3.8 / 8.0)
                dy = (
                    (hp[2:, :-2] + 2.0 * hp[2:, 1:-1] + hp[2:, 2:])
                    - (hp[:-2, :-2] + 2.0 * hp[:-2, 1:-1] + hp[:-2, 2:])
                ) * (3.8 / 8.0)
                nx = -dx
                ny = dy  # OpenGL Y-up convention
                nz = np.ones_like(h)
                inv_len = 1.0 / np.sqrt(nx * nx + ny * ny + nz * nz)
                out = np.empty((h.shape[0], h.shape[1], 3), dtype=np.uint8)
                out[:, :, 0] = np.clip((nx * inv_len * 0.5 + 0.5) * 255.0, 0, 255).astype(np.uint8)
                out[:, :, 1] = np.clip((ny * inv_len * 0.5 + 0.5) * 255.0, 0, 255).astype(np.uint8)
                out[:, :, 2] = np.clip((nz * inv_len * 0.5 + 0.5) * 255.0, 128, 255).astype(np.uint8)
                img = Image.fromarray(out, mode="RGB")

            if self.max_texture_size and (img.width > self.max_texture_size or img.height > self.max_texture_size):
                img = img.copy()
                img.thumbnail((self.max_texture_size, self.max_texture_size), Image.Resampling.LANCZOS)

            import io
            buf = io.BytesIO()
            img.save(buf, format="PNG", optimize=True)
            png_bytes = buf.getvalue()
        except Exception:
            self._tex_cache[key] = None
            return None

        bv = self._add_buffer_view(png_bytes)
        img_idx = len(self.images)
        self.images.append({"bufferView": bv, "mimeType": "image/png", "name": dtex.name})
        tex_idx = len(self.textures)
        self.textures.append({"sampler": 0, "source": img_idx, "name": dtex.name})
        self._tex_cache[key] = tex_idx
        return tex_idx

    def add_material(self, mat: ResolvedMaterial) -> int:
        cache_key = f"{mat.asset_path}|{mat.name}|{mat.base_color}|{mat.metallic:.3f}|{mat.roughness:.3f}"
        if cache_key in self._mat_cache:
            return self._mat_cache[cache_key]

        pbr: Dict[str, Any] = {
            "baseColorFactor": [float(c) for c in mat.base_color],
            "metallicFactor": float(mat.metallic),
            "roughnessFactor": float(mat.roughness),
        }

        uv_ext: Optional[Dict[str, Any]] = None
        if abs(mat.uv_tile[0] - 1.0) > 1e-3 or abs(mat.uv_tile[1] - 1.0) > 1e-3:
            uv_ext = {"KHR_texture_transform": {"scale": [float(mat.uv_tile[0]), float(mat.uv_tile[1])]}}
            self.extensions_used.add("KHR_texture_transform")

        def _tex_info(tidx: int, texcoord: int = 0) -> Dict[str, Any]:
            info: Dict[str, Any] = {"index": tidx}
            if texcoord:
                info["texCoord"] = texcoord
            if uv_ext:
                info["extensions"] = uv_ext
            return info

        bc_tex = self._add_texture_from_ref(mat.base_color_tex, "color")
        if bc_tex is not None:
            pbr["baseColorTexture"] = _tex_info(bc_tex)

        low_mname = mat.name.lower()
        is_metal_wheel = "wheel" in low_mname and "tire" not in low_mname and mat.metallic >= 0.5
        orm_tex = self._add_texture_from_ref(mat.orm_tex, "orm_metal" if is_metal_wheel else "orm")
        is_dielectric = any(
            k in low_mname
            for k in ("seat", "leather", "carpet", "textile", "fabric", "tire", "rubber", "resin", "plastic", "seatbelt")
        )
        if orm_tex is not None:
            pbr["metallicRoughnessTexture"] = _tex_info(orm_tex)
            # glTF multiplies factors by texture channels; keep metallicFactor=0 for known dielectrics
            if is_dielectric and mat.metallic <= 0.08:
                pbr["metallicFactor"] = 0.0
            else:
                pbr["metallicFactor"] = max(float(mat.metallic), 0.15) if mat.metallic > 0.05 else 0.0
            pbr["roughnessFactor"] = max(float(mat.roughness), 0.75) if is_dielectric else 1.0
        elif mat.roughness_tex:
            r_tex = self._add_texture_from_ref(mat.roughness_tex, "roughness_only")
            if r_tex is not None:
                pbr["metallicRoughnessTexture"] = _tex_info(r_tex)
                pbr["roughnessFactor"] = 1.0

        gmat: Dict[str, Any] = {
            "name": mat.name,
            "pbrMetallicRoughness": pbr,
        }
        if mat.double_sided:
            gmat["doubleSided"] = True
        if mat.blend_mode != "OPAQUE":
            gmat["alphaMode"] = mat.blend_mode

        nrm_tex = self._add_texture_from_ref(mat.normal_tex, "normal")
        if nrm_tex is None and "wheel_tire" in low_mname and mat.base_color_tex:
            nrm_tex = self._add_texture_from_ref(mat.base_color_tex, "height_to_normal")
        if nrm_tex is not None:
            gmat["normalTexture"] = _tex_info(nrm_tex)

        if orm_tex is not None:
            gmat["occlusionTexture"] = {"index": orm_tex, "strength": 1.0}
        elif mat.ao_tex and "paint" not in low_mname:
            # Skip raw Unreal Paint_AO (median 127/255 baked shading meant for UE's custom clearcoat shader,
            # which otherwise casts dark grey patches across white doors in standard glTF PBR renderers).
            ao_tex = self._add_texture_from_ref(mat.ao_tex, "ao")
            if ao_tex is not None:
                gmat["occlusionTexture"] = {"index": ao_tex, "texCoord": 1, "strength": 0.55}

        if any(c > 0.01 for c in mat.emissive):
            gmat["emissiveFactor"] = [float(c) for c in mat.emissive]

        if mat.clearcoat > 0.01:
            self.extensions_used.add("KHR_materials_clearcoat")
            gmat.setdefault("extensions", {})["KHR_materials_clearcoat"] = {
                "clearcoatFactor": float(mat.clearcoat),
                "clearcoatRoughnessFactor": float(mat.clearcoat_roughness),
            }

        idx = len(self.materials)
        self.materials.append(gmat)
        self._mat_cache[cache_key] = idx
        return idx

    def add_skeleton(self, bones: List[BoneInfo], prefix: str = "") -> Tuple[int, List[int]]:
        """Create glTF joint nodes and a skin with InverseBindMatrices for a UE skeleton."""
        joint_nodes: List[int] = []
        local_mats: List[np.ndarray] = []
        world_mats: List[np.ndarray] = []

        base_idx = len(self.nodes)
        for i, b in enumerate(bones):
            t_g = ue_point_to_gltf(b.translation)
            q_g = ue_quat_to_gltf(b.rotation)
            s_g = ue_scale_to_gltf(b.scale)
            node: Dict[str, Any] = {
                "name": f"{prefix}{b.name}" if prefix else b.name,
                "translation": list(t_g),
                "rotation": list(q_g),
                "scale": list(s_g),
            }
            self.nodes.append(node)
            joint_nodes.append(base_idx + i)
            lm = _trs_mat4(t_g, q_g, s_g)
            local_mats.append(lm)
            if b.parent >= 0 and b.parent < i:
                wm = world_mats[b.parent] @ lm
            else:
                wm = lm
            world_mats.append(wm)
            self.node_world_mats[base_idx + i] = wm

        # Link parent -> children
        root_joints: List[int] = []
        for i, b in enumerate(bones):
            n_idx = joint_nodes[i]
            if 0 <= b.parent < len(bones):
                p_node = self.nodes[joint_nodes[b.parent]]
                p_node.setdefault("children", []).append(n_idx)
            else:
                root_joints.append(n_idx)
                self.root_children.append(n_idx)

        # Compute column-major float32 InverseBindMatrices
        ibms = np.zeros((len(bones), 16), dtype=np.float32)
        for i, wm in enumerate(world_mats):
            inv = np.linalg.inv(wm)
            # glTF matrices are column-major!
            ibms[i] = inv.T.astype(np.float32).reshape(16)
        ibm_acc = self._add_accessor(ibms, 5126, "MAT4")

        skin_idx = len(self.skins)
        skin_obj: Dict[str, Any] = {
            "name": f"{prefix}Armature" if prefix else "Armature",
            "joints": joint_nodes,
            "inverseBindMatrices": ibm_acc,
        }
        if root_joints:
            skin_obj["skeleton"] = root_joints[0]
        self.skins.append(skin_obj)
        return skin_idx, joint_nodes

    def add_mesh_node(
        self,
        mesh: ParsedMesh,
        material_indices: List[int],
        node_name: Optional[str] = None,
        translation_ue: Optional[Tuple[float, float, float]] = None,
        rotation_ue_deg: Optional[Tuple[float, float, float]] = None,
        scale_ue: Optional[Tuple[float, float, float]] = None,
        skin_idx: Optional[int] = None,
        parent_node: Optional[int] = None,
        local_trs_gltf: Optional[
            Tuple[
                Tuple[float, float, float],
                Tuple[float, float, float, float],
                Tuple[float, float, float],
            ]
        ] = None,
    ) -> int:
        """Add a ParsedMesh (StaticMesh or SkeletalMesh) as a glTF mesh + scene node."""
        pos_g = ue_pos_to_gltf(mesh.positions)
        nrm_g = ue_vec_to_gltf(mesh.normals)

        pos_acc = self._add_accessor(pos_g, 5126, "VEC3", target=34962, include_minmax=True)
        nrm_acc = self._add_accessor(nrm_g, 5126, "VEC3", target=34962)

        uv_accs: List[int] = []
        for uv in mesh.uvs[:2]:
            uv_accs.append(self._add_accessor(uv.astype(np.float32), 5126, "VEC2", target=34962))

        joints_acc: Optional[int] = None
        weights_acc: Optional[int] = None
        if skin_idx is not None and mesh.joints is not None and mesh.weights is not None:
            joints_acc = self._add_accessor(mesh.joints.astype(np.uint16), 5123, "VEC4", target=34962)
            weights_acc = self._add_accessor(mesh.weights.astype(np.float32), 5126, "VEC4", target=34962)

        primitives: List[Dict[str, Any]] = []
        for sec in mesh.sections:
            if sec.num_triangles <= 0:
                continue
            i0 = sec.first_index
            i1 = i0 + sec.num_triangles * 3
            sec_indices = mesh.indices[i0:i1]
            if sec_indices.size == 0:
                continue
            if sec_indices.max() < 65536:
                idx_acc = self._add_accessor(sec_indices.astype(np.uint16), 5123, "SCALAR", target=34963)
            else:
                idx_acc = self._add_accessor(sec_indices.astype(np.uint32), 5125, "SCALAR", target=34963)

            attrs: Dict[str, int] = {"POSITION": pos_acc, "NORMAL": nrm_acc}
            for ch, uacc in enumerate(uv_accs):
                attrs[f"TEXCOORD_{ch}"] = uacc
            if joints_acc is not None and weights_acc is not None:
                attrs["JOINTS_0"] = joints_acc
                attrs["WEIGHTS_0"] = weights_acc

            prim: Dict[str, Any] = {"attributes": attrs, "indices": idx_acc, "mode": 4}
            if 0 <= sec.material_index < len(material_indices):
                prim["material"] = material_indices[sec.material_index]
            primitives.append(prim)

        mesh_idx = len(self.meshes)
        self.meshes.append({"name": mesh.name, "primitives": primitives})

        node: Dict[str, Any] = {"name": node_name or mesh.name, "mesh": mesh_idx}
        if skin_idx is not None:
            node["skin"] = skin_idx
        if local_trs_gltf is not None:
            t_g, q_g, s_g = local_trs_gltf
            if any(abs(x) > 1e-6 for x in t_g):
                node["translation"] = list(t_g)
            if any(abs(x) > 1e-6 for x in q_g[:3]) or abs(q_g[3] - 1.0) > 1e-6:
                node["rotation"] = list(q_g)
            if any(abs(x - 1.0) > 1e-6 for x in s_g):
                node["scale"] = list(s_g)
        else:
            if translation_ue and any(abs(x) > 1e-6 for x in translation_ue):
                node["translation"] = list(ue_point_to_gltf(translation_ue))
            if rotation_ue_deg and any(abs(x) > 1e-6 for x in rotation_ue_deg):
                node["rotation"] = list(ue_rotator_to_gltf_quat(rotation_ue_deg))
            if scale_ue and any(abs(x - 1.0) > 1e-6 for x in scale_ue):
                node["scale"] = list(ue_scale_to_gltf(scale_ue))

        node_idx = len(self.nodes)
        self.nodes.append(node)
        if parent_node is not None:
            self.nodes[parent_node].setdefault("children", []).append(node_idx)
        else:
            self.root_children.append(node_idx)
        return node_idx

    def add_empty_node(
        self,
        name: str,
        translation_ue: Optional[Tuple[float, float, float]] = None,
        rotation_ue_deg: Optional[Tuple[float, float, float]] = None,
        scale_ue: Optional[Tuple[float, float, float]] = None,
        parent_node: Optional[int] = None,
    ) -> int:
        node: Dict[str, Any] = {"name": name}
        if translation_ue and any(abs(x) > 1e-6 for x in translation_ue):
            node["translation"] = list(ue_point_to_gltf(translation_ue))
        if rotation_ue_deg and any(abs(x) > 1e-6 for x in rotation_ue_deg):
            node["rotation"] = list(ue_rotator_to_gltf_quat(rotation_ue_deg))
        if scale_ue and any(abs(x - 1.0) > 1e-6 for x in scale_ue):
            node["scale"] = list(ue_scale_to_gltf(scale_ue))
        idx = len(self.nodes)
        self.nodes.append(node)
        if parent_node is not None:
            self.nodes[parent_node].setdefault("children", []).append(idx)
        else:
            self.root_children.append(idx)
        return idx

    def to_glb_bytes(self, root_name: str = "TeslaVehicle", yaw_deg: float = 0.0) -> bytes:
        # Wrap all top-level nodes under one clean root node
        root_node: Dict[str, Any] = {"name": root_name, "children": list(self.root_children)}
        if abs(yaw_deg) > 1e-4:
            rad = math.radians(yaw_deg) * 0.5
            root_node["rotation"] = [0.0, math.sin(rad), 0.0, math.cos(rad)]
        root_idx = len(self.nodes)
        nodes = self.nodes + [root_node]

        # Pad BIN chunk to 4-byte boundary
        bin_pad = (-len(self._bin)) & 3
        bin_chunk = bytes(self._bin) + (b"\x00" * bin_pad)

        gltf: Dict[str, Any] = {
            "asset": {
                "version": "2.0",
                "generator": "tesla-unreal-model-extractor",
            },
            "scene": 0,
            "scenes": [{"name": root_name, "nodes": [root_idx]}],
            "nodes": nodes,
            "meshes": self.meshes,
            "materials": self.materials,
            "accessors": self.accessors,
            "bufferViews": self.buffer_views,
            "buffers": [{"byteLength": len(bin_chunk)}],
        }
        if self.images:
            gltf["images"] = self.images
        if self.textures:
            gltf["textures"] = self.textures
            gltf["samplers"] = self.samplers
        if self.skins:
            gltf["skins"] = self.skins
        if self.extensions_used:
            gltf["extensionsUsed"] = sorted(self.extensions_used)

        json_bytes = json.dumps(gltf, separators=(",", ":")).encode("utf-8")
        json_pad = (-len(json_bytes)) & 3
        json_chunk = json_bytes + (b" " * json_pad)

        total_len = 12 + 8 + len(json_chunk) + 8 + len(bin_chunk)
        header = struct.pack("<III", 0x46546C67, 2, total_len)
        c_json = struct.pack("<II", len(json_chunk), 0x4E4F534A) + json_chunk
        c_bin = struct.pack("<II", len(bin_chunk), 0x004E4942) + bin_chunk
        return header + c_json + c_bin

    def write_glb(self, out_path: Path, root_name: str = "TeslaVehicle", yaw_deg: float = 0.0) -> int:
        out_path = Path(out_path)
        out_path.parent.mkdir(parents=True, exist_ok=True)
        glb = self.to_glb_bytes(root_name=root_name, yaw_deg=yaw_deg)
        out_path.write_bytes(glb)
        return len(glb)
