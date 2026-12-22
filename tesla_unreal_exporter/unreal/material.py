"""UE 5.6 MaterialInstanceConstant inheritance resolver -> glTF PBR descriptor."""

from __future__ import annotations

from dataclasses import dataclass
from typing import Dict, Optional, Tuple

from .package import UAssetPackage
from .pak import PakVFS
from .reflection import ReflectionSchema


@dataclass
class ResolvedMaterial:
    name: str
    asset_path: str
    base_color: Tuple[float, float, float, float] = (0.5, 0.5, 0.5, 1.0)
    metallic: float = 0.0
    roughness: float = 0.5
    clearcoat: float = 0.0
    clearcoat_roughness: float = 0.1
    emissive: Tuple[float, float, float] = (0.0, 0.0, 0.0)
    blend_mode: str = "OPAQUE"  # OPAQUE | MASK | BLEND
    double_sided: bool = False
    uv_tile: Tuple[float, float] = (1.0, 1.0)
    base_color_tex: Optional[str] = None
    orm_tex: Optional[str] = None
    normal_tex: Optional[str] = None
    ao_tex: Optional[str] = None
    roughness_tex: Optional[str] = None


_UTILITY_TEXTURES = {
    "t_white",
    "tc_black",
    "t_normal_default",
    "t_orm_default",
    "t_linear_gray",
    "t_lineargreyscale_black",
    "zero_alpha",
}


def _is_meaningful_texture(ref: str | None) -> bool:
    if not ref or ref == "None" or not ref.startswith("/Game/"):
        return False
    short = ref.split(".")[-1].lower()
    return short not in _UTILITY_TEXTURES


def resolve_material(
    object_ref: str,
    vfs: PakVFS,
    schema: ReflectionSchema,
    paint_brightness: float = 2.8,
) -> ResolvedMaterial:
    """Walk the MaterialInstanceConstant parent chain and compute glTF PBR parameters."""
    short_name = object_ref.split(".")[-1] if object_ref else "DefaultMaterial"
    scalars: Dict[str, float] = {}
    vectors: Dict[str, Tuple[float, float, float, float]] = {}
    textures: Dict[str, str] = {}
    static_switches: Dict[str, bool] = {}
    blend_mode_id: Optional[int] = None
    shading_model_id: Optional[int] = None
    double_sided = False
    master_name = ""

    # Collect chain child -> parent, then apply parent -> child so child overrides win
    chain = []
    cur: Optional[str] = object_ref
    seen: set[str] = set()
    while cur and cur not in seen and cur != "None":
        seen.add(cur)
        vpath = vfs.resolve_game_path(cur, ".uasset")
        if not vpath:
            break
        try:
            uasset, uexp, ubulk = vfs.read_asset_files(vpath)
            pkg = UAssetPackage(uasset, uexp, ubulk, schema)
        except Exception:
            break
        exp = next((e for e in pkg.exports if "Material" in e.class_name), None)
        if exp is None:
            break
        cname = exp.class_name.split(".")[-1]
        if cname == "Material":
            master_name = exp.name
            break
        try:
            props, _ = pkg.read_export_properties(exp)
        except Exception:
            break
        chain.append((exp.name, props))
        cur = props.get("Parent")

    for _nm, props in reversed(chain):
        bpo = props.get("BasePropertyOverrides") or {}
        if isinstance(bpo, dict):
            if bpo.get("BlendMode") is not None:
                blend_mode_id = bpo["BlendMode"]
            elif bpo.get("bOverride_BlendMode"):
                # In UE 5.6 delta serialization, overriding a translucent parent back to
                # BLEND_Opaque (enum value 0) sets bOverride_BlendMode=True and omits BlendMode!
                blend_mode_id = 0
            if bpo.get("ShadingModel") is not None:
                shading_model_id = bpo["ShadingModel"]
            if bpo.get("TwoSided"):
                double_sided = True

        for item in props.get("ScalarParameterValues") or []:
            if not isinstance(item, dict):
                continue
            pname = (item.get("ParameterInfo") or {}).get("Name")
            val = item.get("ParameterValue")
            if pname and val is not None:
                scalars[pname] = float(val)

        for item in props.get("VectorParameterValues") or []:
            if not isinstance(item, dict):
                continue
            pname = (item.get("ParameterInfo") or {}).get("Name")
            val = item.get("ParameterValue")
            if pname and isinstance(val, (tuple, list)) and len(val) == 4:
                vectors[pname] = (float(val[0]), float(val[1]), float(val[2]), float(val[3]))

        for item in props.get("TextureParameterValues") or []:
            if not isinstance(item, dict):
                continue
            pname = (item.get("ParameterInfo") or {}).get("Name")
            val = item.get("ParameterValue")
            if pname and isinstance(val, str) and val != "None":
                textures[pname] = val

        spr = props.get("StaticParametersRuntime") or {}
        if isinstance(spr, dict):
            for sw in spr.get("StaticSwitchParameters") or []:
                if not isinstance(sw, dict):
                    continue
                if sw.get("bOverride"):
                    sname = (sw.get("ParameterInfo") or {}).get("Name")
                    if sname:
                        static_switches[sname] = bool(sw.get("Value"))

    low_name = (short_name + " " + master_name).lower()
    is_paint = "paint" in low_name or shading_model_id == 4
    # Opaque glossy black glass/screen appliques (e.g. MI_Glass_Screen with bOverride_BlendMode->0,
    # or exterior piano-black glass trim) must remain OPAQUE so taillight visors, right-side
    # chargeport-mirror trim panels, and touchscreens never turn see-through!
    is_opaque_black_glass = (
        blend_mode_id == 0
        or "glass_screen" in low_name
        or "exterior_glass_black" in low_name
    )
    is_glass = (not is_opaque_black_glass) and (
        "glass" in low_name or "window" in low_name or blend_mode_id == 2
    )

    # Base color
    bc = (
        vectors.get("BaseColor")
        or vectors.get("Base Color")
        or vectors.get("BaseColorTint")
        or vectors.get("Color")
        or vectors.get("Tint")
        or (0.5, 0.5, 0.5, 1.0)
    )
    if is_paint:
        # Tesla's paint shader blends BaseColor + BaseColor_Fresnel and is calibrated for
        # a high-intensity studio HDRI; lift gently for standard Blender/glTF lighting.
        fresnel = vectors.get("BaseColor_Fresnel")
        if fresnel:
            bc = (
                0.5 * bc[0] + 0.5 * fresnel[0],
                0.5 * bc[1] + 0.5 * fresnel[1],
                0.5 * bc[2] + 0.5 * fresnel[2],
                1.0,
            )
        bc = (
            min(1.0, bc[0] * paint_brightness),
            min(1.0, bc[1] * paint_brightness),
            min(1.0, bc[2] * paint_brightness),
            1.0,
        )

    metallic = scalars.get("Metallic", scalars.get("MetallicMultiplier", 0.0))
    roughness = scalars.get("Roughness", scalars.get("RoughnessMultiplier", 0.5))
    clearcoat = scalars.get("ClearCoat", 1.0 if is_paint else 0.0)
    clearcoat_rough = scalars.get("ClearCoatRoughness", 0.06 if is_paint else 0.1)

    if is_paint:
        # UE's custom clearcoat paint shader stores high base roughness on some finishes
        # (e.g. UltraRed/DeepBlue/StealthGrey) while relying on specular clearcoat lobes.
        # Normalize to physically plausible automotive clearcoat ranges for glTF / Three.js / Blender.
        roughness = min(roughness, 0.34)
        clearcoat = max(clearcoat, 0.92)
        clearcoat_rough = min(max(clearcoat_rough, 0.04), 0.10)
        if "white" in low_name or "pearl" in low_name:
            metallic = min(metallic, 0.22)
        elif "black" in low_name:
            metallic = min(metallic, 0.55)
        else:
            metallic = max(metallic, 0.60)

    blend_mode = "OPAQUE"
    opacity = 1.0
    is_helper_fx = any(
        k in low_name
        for k in ("lightbeam", "light_beam", "_glow", "light_glow", "shadowplane", "fakeshadow")
    )
    if is_helper_fx:
        # Unreal additive volumetric headlight cones, bloom cards, and ground shadow planes
        # rely on custom UE shaders and would appear as opaque white blobs in glTF/Blender.
        blend_mode = "BLEND"
        opacity = 0.0
        bc = (1.0, 1.0, 1.0, 0.0)
        roughness = 1.0
        metallic = 0.0
        double_sided = True
    elif is_opaque_black_glass and ("glass" in low_name or "screen" in low_name):
        # Solid glossy piano-black glass/acrylic (Model Y Juniper taillight upper visor,
        # chargeport flap & right-side symmetric trim triangle, touchscreens, bumper cameras)
        blend_mode = "OPAQUE"
        opacity = 1.0
        bc = (0.012, 0.014, 0.018, 1.0)
        roughness = min(roughness, 0.05)
        metallic = 0.08
        clearcoat = 1.0
        clearcoat_rough = 0.025
        double_sided = True
    elif is_glass:
        blend_mode = "BLEND"
        # Translucent dark automotive glass suitable for Blender EEVEE/Cycles
        opacity = min(0.55, max(0.18, scalars.get("Opacity", 0.38)))
        bc = (0.04, 0.05, 0.06, opacity)
        roughness = min(roughness, 0.06)
        metallic = 0.05
        clearcoat = 1.0
        clearcoat_rough = 0.03
        double_sided = True
    elif blend_mode_id == 1:
        blend_mode = "MASK"
    elif blend_mode_id == 2:
        blend_mode = "BLEND"
        opacity = scalars.get("Opacity", 0.5)
        bc = (bc[0], bc[1], bc[2], opacity)

    # Emissive lights
    emissive = (0.0, 0.0, 0.0)
    if "emissivecolor" in {k.lower() for k in vectors}:
        for k, v in vectors.items():
            if k.lower() == "emissivecolor":
                emissive = (min(1.0, v[0]), min(1.0, v[1]), min(1.0, v[2]))
                break

    # Textures (respect UE StaticSwitchParameters & ignore dummy white/black utility placeholders)
    bc_tex = (
        None
        if static_switches.get("bUseBaseColorTexture") is False
        else (
            textures.get("BaseColorTexture")
            or textures.get("BaseColor")
            or textures.get("Diffuse")
            or textures.get("LightTexture")
        )
    )
    if not _is_meaningful_texture(bc_tex):
        bc_tex = None
    # Preserve intentional wheel tints (e.g. HelixV2_20 BaseColorTint=0.1406 satin titanium over white/black mask);
    # only lift near-zero unset BaseColor (< 0.02) on non-wheel textured surfaces.
    has_wheel_tint = "BaseColorTint" in vectors or "wheel" in low_name
    if bc_tex is not None and not is_paint and not is_glass and not has_wheel_tint:
        if max(bc[:3]) < 0.25:
            bc = (1.0, 1.0, 1.0, bc[3])

    use_orm = not (
        static_switches.get("bUseORM") is False
        or static_switches.get("bUseORMTexture") is False
    )
    orm_tex = (textures.get("ORMTexture") or textures.get("MRA")) if use_orm else None
    if not _is_meaningful_texture(orm_tex):
        orm_tex = None

    normal_tex = (
        None
        if static_switches.get("bUseNormalTexture") is False
        else (textures.get("NormalTexture") or textures.get("Normal"))
    )
    if not _is_meaningful_texture(normal_tex):
        normal_tex = None

    ao_tex = (
        None
        if static_switches.get("bUseAOTexture") is False
        else (textures.get("AOTexture") or textures.get("AOTexture_Retopo"))
    )
    if not _is_meaningful_texture(ao_tex):
        ao_tex = None

    rough_tex = (
        None
        if static_switches.get("bUseRoughnessTexture") is False
        else textures.get("RoughnessTexture")
    )
    if not _is_meaningful_texture(rough_tex):
        rough_tex = None

    # Preserve _M3 UV-aligned ORM texture (T_Wheel_Tire_MRA_M3) and matte vulcanized rubber roughness
    # on M3/MY tires (do NOT bind legacy T_Wheel_Tire_Normal/Roughness which use Model S/X UVs!).
    if "wheel_tire" in low_name and "cybertruck" not in low_name:
        raw_orm = textures.get("ORMTexture") or textures.get("MRA")
        if orm_tex is None and _is_meaningful_texture(raw_orm) and "_m3" in str(raw_orm).lower():
            orm_tex = raw_orm
        roughness = max(roughness, 0.78)

    uv_tile = (scalars.get("UTile", 1.0), scalars.get("VTile", 1.0))

    return ResolvedMaterial(
        name=short_name,
        asset_path=object_ref,
        base_color=bc,
        metallic=float(max(0.0, min(1.0, metallic))),
        roughness=float(max(0.02, min(1.0, roughness))),
        clearcoat=float(max(0.0, min(1.0, clearcoat))),
        clearcoat_roughness=float(max(0.01, min(1.0, clearcoat_rough))),
        emissive=emissive,
        blend_mode=blend_mode,
        double_sided=double_sided,
        uv_tile=uv_tile,
        base_color_tex=bc_tex,
        orm_tex=orm_tex,
        normal_tex=normal_tex,
        ao_tex=ao_tex,
        roughness_tex=rough_tex,
    )
