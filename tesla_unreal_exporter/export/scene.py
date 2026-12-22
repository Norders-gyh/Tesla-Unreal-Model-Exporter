"""Vehicle Blueprint assembler and exporter (body, glass, interior, trim variants, paints, wheels)."""

from __future__ import annotations

import json
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, Dict, List, Optional, Set, Tuple

import numpy as np

from ..catalog import VehicleEntry, WheelEntry, discover_paints, discover_wheels
from ..unreal.material import ResolvedMaterial, resolve_material
from ..unreal.mesh import MeshSection, ParsedMesh, parse_skeletal_mesh, parse_static_mesh, subdivide_tire_mesh
from ..unreal.package import UAssetPackage
from ..unreal.pak import PakVFS
from ..unreal.reflection import ReflectionSchema
from .glb import GlbBuilder, decompose_trs_mat4, ue_trs_to_gltf_mat4


@dataclass
class ExportOptions:
    paint: Optional[str] = None
    paint_brightness: float = 2.8
    variants: Set[str] = field(default_factory=set)  # performance, rhd, seats_7, plate_eu, plate_us
    wheels: str = "default"  # "default" | "none" | <wheel name substring>
    brakes: str = "default"  # "default" | "none"
    keep_all: bool = False
    include_rig: bool = True
    max_texture_size: int = 2048
    yaw_deg: float = 0.0
    write_metadata: bool = True


# Component names that are VFX, collision, debug shadows, or UI planes (excluded unless --keep-all)
_EXCLUDED_COMPONENT_TOKENS = (
    "shadow",
    "lightplane",
    "lightbeam",
    "seatbelt",
    "parkassist",
    "climatefx",
    "collision",
    "marker",
    "locator",
    "hover",
    "glow",
    "projection",
    "plane",
)


def _should_include_component(
    comp_name: str,
    mesh_ref: str,
    default_visible: bool,
    opts: ExportOptions,
) -> bool:
    low = comp_name.lower()
    mlow = mesh_ref.lower()
    if "/engine/basicshapes/" in mlow:
        return False
    if not opts.keep_all:
        if any(tok in low for tok in _EXCLUDED_COMPONENT_TOKENS):
            return False
        if any(tok in mlow for tok in ("shadow", "lightplane", "lightbeam", "climatefx", "projection")):
            return False

        # Handle mutually exclusive trim/drive/seat/plate/console variants across all Tesla vehicles
        is_perf = "performance" in opts.variants or "perf" in opts.variants
        is_rhd = "rhd" in opts.variants
        is_7s = "seats_7" in opts.variants or "7s" in opts.variants
        is_6s = "seats_6" in opts.variants or "6s" in opts.variants
        is_yoke = "yoke" in opts.variants
        is_plate_eu = "plate_eu" in opts.variants
        is_plate_us = "plate_us" in opts.variants

        if any(k in low for k in ("fascia_perf", "bumper_perf", "seats_perf", "seat_perf", "spoiler_p3", "plaidbadge")):
            return is_perf
        if any(k in low for k in ("fascia_base", "bumper_base", "seats_base", "seat_base", "spoiler_p2")):
            return not is_perf
        if "_rhd" in low or low == "rhd" or low.endswith("_r"):
            if "mirror" not in low and "wheel" not in low or "wheel_yoke_r" in low or "wheel_standard_r" in low:
                if "_rhd" in low or low == "rhd" or "wheel_yoke_r" in low or "wheel_standard_r" in low:
                    return is_rhd
        if "_lhd" in low or low == "lhd" or "wheel_yoke_l" in low or "wheel_standard_l" in low:
            if "wheel_yoke_" in low:
                return is_yoke and (is_rhd if "_r" in low[-4:] else not is_rhd)
            if "wheel_standard_" in low:
                return (not is_yoke) and (is_rhd if "_r" in low[-4:] else not is_rhd)
            return not is_rhd
        if "7s" in low or "seats_rear_7s" in low or "7_seater" in low or "seats_7" in low:
            return is_7s
        if "6_seater" in low or "seats_6" in low:
            return is_6s
        if "5_seater" in low or "seats_5" in low:
            return not (is_6s or is_7s)
        if low.startswith("seats_rear") and "7s" not in low:
            return not is_7s
        if "executive" in low:
            return False
        if "centerconsole_d50" in low or "_rwd" in low or "manualtonneau" in low:
            return False
        if low.startswith("decal_") and not is_perf:
            return False
        if "taillight_trunk_global" in low or "chargeport_cap_global" in low:
            return is_plate_eu
        if "taillight_trunk_na" in low or "chargeport_cap_na" in low:
            return not is_plate_eu
        if "plate_eu" in low:
            return is_plate_eu
        if "plate_us" in low:
            return is_plate_us or (not is_plate_eu and default_visible)

        return default_visible
    return True


def _resolve_paint_material(
    vehicle: VehicleEntry,
    paint_name: Optional[str],
    vfs: PakVFS,
) -> Optional[str]:
    if not paint_name:
        return None
    q = paint_name.strip().lower().replace(" ", "").replace("_", "").replace("-", "")

    # 1. Prefer vehicle-specific MI_Paint_<Paint>_<Vehicle>
    veh_prefix = f"UnrealApViz/Content/Ego/{vehicle.codename}/".lower()
    for vp in vfs.list_files(".uasset"):
        if not vp.lower().startswith(veh_prefix):
            continue
        stem = vp.rsplit("/", 1)[-1][:-7]
        sl = stem.lower()
        if sl.startswith("mi_paint_") and "translucent" not in sl and "colorizer" not in sl:
            cand = sl[len("mi_paint_") :].replace("_", "")
            if q in cand:
                rel = vp[len("UnrealApViz/Content/") : -7]
                return f"/Game/{rel}.{stem}"

    # 2. Fallback to global MaterialLibrary paint instance
    for pname, ref in discover_paints(vfs).items():
        if q in pname.replace("_", ""):
            return ref
    return None


def _pick_wheel(vehicle: VehicleEntry, wheel_spec: str, all_wheels: List[WheelEntry]) -> Optional[WheelEntry]:
    if not wheel_spec or wheel_spec.lower() == "none":
        return None
    q = wheel_spec.strip().lower()
    fam_low = vehicle.wheel_family.lower()

    if q == "default":
        dq = vehicle.default_wheel.lower()
        # Match default wheel inside vehicle's family first
        if dq:
            for w in all_wheels:
                if fam_low in w.family.lower() and dq in w.name.lower():
                    return w
        # Fallback: first wheel in vehicle's family
        for w in all_wheels:
            if fam_low in w.family.lower():
                return w
        # Broader family match (e.g. M3Wheels)
        top_fam = fam_low.split("/")[0]
        for w in all_wheels:
            if top_fam in w.family.lower():
                return w
        return all_wheels[0] if all_wheels else None

    # User-specified wheel name
    for w in all_wheels:
        if q == w.name.lower() or q == w.id.lower():
            return w
    for w in all_wheels:
        if fam_low in w.family.lower() and q in w.name.lower():
            return w
    for w in all_wheels:
        if q in w.name.lower() or q in w.id.lower():
            return w
    return None


def _infer_panel_bone_for_world_component(
    comp_name: str,
    codename: str,
    bone_map: Dict[str, int],
) -> Optional[int]:
    """Find the moving closure bone node for vehicle-root-space StaticMeshes mounted on hinged panels."""
    clow = comp_name.lower()
    code_low = codename.lower()

    def _bone(base: str) -> Optional[int]:
        if base in bone_map:
            return bone_map[base]
        if f"j_{base}" in bone_map:
            return bone_map[f"j_{base}"]
        return None

    if (
        clow
        in (
            "spoiler",
            "spoiler_p2",
            "spoiler_p3",
            "wordmark_trunk",
            "wordmark_rear",
            "light_trunk",
            "taillight_trunk_na",
            "taillight_trunk_global",
        )
        or "_liftgate" in clow
    ):
        return _bone("trunk")
    if clow == "light_rear" and (code_low.startswith("bayberry") or code_low == "poppyseed"):
        return _bone("trunk")

    if clow in ("tbadge", "light_hood"):
        return _bone("hood")

    for side in ("lf", "rf", "lr", "rr"):
        if clow == f"door_{side}" or clow.startswith(f"windowswitch_{side}"):
            return _bone(f"door_{side}")

    return None


def _split_chmsl_from_rear_light(mesh: ParsedMesh) -> Tuple[ParsedMesh, Optional[ParsedMesh]]:
    """Separate high-mount rear-window CHMSL brake triangles (UE Z > 125cm) from main C-taillight sections."""
    if mesh.bones:
        return mesh, None

    new_indices_parts: List[np.ndarray] = []
    new_sections: List[MeshSection] = []
    chmsl_tris_list: List[np.ndarray] = []
    chmsl_mat: Optional[Tuple[str, str]] = None
    cursor = 0

    for sec in mesh.sections:
        if sec.num_triangles <= 0:
            continue
        i0 = sec.first_index
        i1 = i0 + sec.num_triangles * 3
        tris = mesh.indices[i0:i1].reshape(-1, 3)
        slot, mref = mesh.materials[sec.material_index] if 0 <= sec.material_index < len(mesh.materials) else ("", "")
        if "brake" in slot.lower() and len(tris) > 0:
            tri_min_z = mesh.positions[tris, 2].min(axis=1)
            hi_mask = tri_min_z > 125.0
            lo_mask = ~hi_mask
            if bool(np.any(hi_mask)) and bool(np.any(lo_mask)):
                chmsl_tris_list.append(tris[hi_mask])
                chmsl_mat = (slot, mref)
                lo_flat = tris[lo_mask].reshape(-1)
                new_sections.append(
                    MeshSection(
                        material_index=sec.material_index,
                        first_index=cursor,
                        num_triangles=int(len(lo_flat) // 3),
                    )
                )
                new_indices_parts.append(lo_flat)
                cursor += int(len(lo_flat))
                continue

        flat = tris.reshape(-1)
        new_sections.append(
            MeshSection(
                material_index=sec.material_index,
                first_index=cursor,
                num_triangles=int(len(flat) // 3),
            )
        )
        new_indices_parts.append(flat)
        cursor += int(len(flat))

    if not chmsl_tris_list or chmsl_mat is None:
        return mesh, None

    main_indices = np.concatenate(new_indices_parts).astype(np.uint32) if new_indices_parts else np.zeros(0, dtype=np.uint32)
    main_mesh = ParsedMesh(
        name=mesh.name,
        positions=mesh.positions,
        normals=mesh.normals,
        uvs=mesh.uvs,
        indices=main_indices,
        sections=new_sections,
        materials=mesh.materials,
    )

    chmsl_all = np.concatenate(chmsl_tris_list, axis=0).reshape(-1)
    uniq_v, inv_idx = np.unique(chmsl_all, return_inverse=True)
    chmsl_mesh = ParsedMesh(
        name=f"{mesh.name}_CHMSL",
        positions=mesh.positions[uniq_v],
        normals=mesh.normals[uniq_v],
        uvs=[uv[uniq_v] for uv in mesh.uvs],
        indices=inv_idx.astype(np.uint32),
        sections=[MeshSection(material_index=0, first_index=0, num_triangles=int(len(inv_idx) // 3))],
        materials=[("Light_Brake", chmsl_mat[1])],
    )
    return main_mesh, chmsl_mesh


def _load_mesh(vpath: str, vfs: PakVFS, schema: ReflectionSchema) -> Optional[ParsedMesh]:
    try:
        uasset, uexp, ubulk = vfs.read_asset_files(vpath)
        pkg = UAssetPackage(uasset, uexp, ubulk, schema)
    except Exception:
        return None
    if any(e.class_name.endswith("SkeletalMesh") for e in pkg.exports):
        try:
            return parse_skeletal_mesh(pkg)
        except Exception:
            return None
    if any(e.class_name.endswith("StaticMesh") for e in pkg.exports):
        try:
            return parse_static_mesh(pkg)
        except Exception:
            return None
    return None


def export_vehicle(
    vehicle: VehicleEntry,
    vfs: PakVFS,
    schema: ReflectionSchema,
    out_dir: Path,
    opts: Optional[ExportOptions] = None,
) -> Dict[str, Any]:
    """Assemble a Tesla vehicle from its Blueprint/meshes and write a Blender-ready .glb."""
    opts = opts or ExportOptions()
    out_dir = Path(out_dir)
    out_dir.mkdir(parents=True, exist_ok=True)

    glb = GlbBuilder(vfs, schema, max_texture_size=opts.max_texture_size)
    paint_override_ref = _resolve_paint_material(vehicle, opts.paint, vfs)

    _INTERIOR_PART_TOKENS = (
        "interior",
        "center_console",
        "centerconsole",
        "steering",
        "seat",
        "screen_",
        "ip_",
        "windowswitch",
        "subwoofer",
    )

    def _build_materials(
        mesh: ParsedMesh,
        comp_name: str = "",
        override_mats: Optional[List[str]] = None,
    ) -> List[int]:
        mat_ids: List[int] = []
        comp_low = comp_name.lower()
        is_interior_part = any(tok in comp_low for tok in _INTERIOR_PART_TOKENS) or comp_low == "ip"
        for idx, (slot, mref) in enumerate(mesh.materials):
            chosen = mref
            if override_mats and idx < len(override_mats) and override_mats[idx] and override_mats[idx] != "None":
                chosen = override_mats[idx]
            slot_low = slot.lower()
            chosen_low = chosen.lower()
            # Guard exterior black resin trim slots (e.g. SK_Bayberry Sec[5] `Resin_TeslaBlack` side-mirror
            # lower mounts, which UE mistakenly points at `MI_Bayberry_Interior_Textile_MammothBlack`!)
            # so switching interior colors never turns exterior mirror stalks white!
            if (not is_interior_part) and "teslablack" in slot_low and "interior" in chosen_low:
                rmat = ResolvedMaterial(
                    name="MI_Exterior_Resin_TeslaBlack",
                    asset_path=f"{chosen}#ExteriorResinTeslaBlack",
                    base_color=(0.015, 0.016, 0.019, 1.0),
                    metallic=0.0,
                    roughness=0.38,
                )
                mat_ids.append(glb.add_material(rmat))
                continue

            # Swap exterior body paint slot ONLY on exterior components (never Cybertruck steering wheel/seats!)
            is_exterior_paint_slot = (not is_interior_part) and (
                "mi_paint_" in chosen_low
                or slot_low in ("paint", "body_paint", "exterior_paint", "paint_skullcap")
            )
            if paint_override_ref and is_exterior_paint_slot:
                chosen = paint_override_ref
            rmat = resolve_material(chosen, vfs, schema, paint_brightness=opts.paint_brightness)

            # Solid opaque matte-black ceramic roof frit & roof B-pillar crossbar under panoramic glass
            # (`Trim_Fade` on SM_Bayberry_Interior_Roof / `Exterior_Fade` on SK_Poppyseed):
            # Keep intact and tag cleanly so it renders 100% opaque black with recessed depth offset (zero wireframe/hole, zero Z-fighting!).
            if slot_low in ("trim_fade", "exterior_fade"):
                rmat = ResolvedMaterial(
                    name="MI_Roof_Black_Ceramic_Frit",
                    asset_path=f"{chosen}#RoofBlackCeramicFrit",
                    base_color=(0.006, 0.007, 0.009, 1.0),
                    metallic=0.0,
                    roughness=0.90,
                    double_sided=True,
                )
                mat_ids.append(glb.add_material(rmat))
                continue
            if comp_low == "roof":
                rmat.double_sided = True
            # so steering wheel, upper/lower dash, cupholder doors, headliner, seat back shells & trunk stay dark charcoal!
            is_primary_body_skel = bool(mesh.bones) and ("glass" not in comp_low)
            is_console = "centerconsole" in comp_low or "center_console" in comp_low
            is_dash_or_door_decor = (
                comp_low in ("ip", "ip_lhd", "ip_rhd", "ip_wing", "door_lf", "door_rf", "door_lr", "door_rr")
            )
            if is_primary_body_skel and slot_low in ("interior", "thread_spacegrey"):
                rmat.name = "MI_Cabin_DoorInsert_Trim"
                rmat.asset_path = f"{rmat.asset_path}#CabinDoorInsert"
            elif is_primary_body_skel and slot_low == "textile_mammothblack":
                rmat.name = "MI_Cabin_DoorUpperSuede_Trim"
                rmat.asset_path = f"{rmat.asset_path}#CabinDoorUpperSuede"
            elif is_console and "leather" in slot_low:
                rmat.name = "MI_Cabin_ConsoleLeather_Trim"
                rmat.asset_path = f"{rmat.asset_path}#CabinConsoleLeather"
            elif is_dash_or_door_decor and (slot_low == "decor" or "ip_wing" in chosen_low):
                rmat.name = "MI_Cabin_DashWing_Textile"
                rmat.asset_path = f"{rmat.asset_path}#CabinDashWing"
            elif slot_low in ("seats", "seats_7s", "seats_perf", "pvc_black_seats", "pur_seats", "seats_decor_pur_perforated"):
                rmat.name = "MI_Cabin_SeatCushion_Trim"
                rmat.asset_path = f"{rmat.asset_path}#CabinSeatCushion"

            mat_ids.append(glb.add_material(rmat))
        return mat_ids

    # 1. Inspect Blueprint (if available) to gather component meshes, transforms, SCS hierarchy, and wheel locations
    components: List[Dict[str, Any]] = []
    wheel_locations: Dict[str, Tuple[float, float, float]] = {}
    scs_attach_map: Dict[str, Dict[str, Optional[str]]] = {}  # export_template_name -> {parent_tmpl, attach_to}

    if vehicle.blueprint_path:
        uasset, uexp, ubulk = vfs.read_asset_files(vehicle.blueprint_path)
        bp_pkg = UAssetPackage(uasset, uexp, ubulk, schema)

        # First pass: reconstruct SimpleConstructionScript (SCS_Node) parent-child & socket attachment tree
        scs_nodes: Dict[str, Dict[str, Any]] = {}
        for exp in bp_pkg.exports:
            if exp.class_name.split(".")[-1] == "SCS_Node" and "SCS_Node" in schema.classes:
                try:
                    sprops, _ = bp_pkg.read_export_properties(exp)
                except Exception:
                    continue
                tmpl = str(sprops.get("ComponentTemplate") or "").removeprefix("Export:")
                attach_to = sprops.get("AttachToName")
                if attach_to in ("None", ""):
                    attach_to = None
                children = [str(c).removeprefix("Export:") for c in (sprops.get("ChildNodes") or []) if c]
                scs_nodes[exp.name] = {
                    "tmpl": tmpl,
                    "attach_to": str(attach_to) if attach_to else None,
                    "children": children,
                    "parent_var": sprops.get("ParentComponentOrVariableName"),
                }
        for sname, sinfo in scs_nodes.items():
            if sinfo["tmpl"]:
                scs_attach_map.setdefault(sinfo["tmpl"], {"parent_tmpl": None, "attach_to": sinfo["attach_to"]})
                if sinfo["attach_to"]:
                    scs_attach_map[sinfo["tmpl"]]["attach_to"] = sinfo["attach_to"]
            for ch_name in sinfo["children"]:
                ch = scs_nodes.get(ch_name)
                if ch and ch["tmpl"]:
                    rec = scs_attach_map.setdefault(ch["tmpl"], {"parent_tmpl": None, "attach_to": ch["attach_to"]})
                    rec["parent_tmpl"] = sinfo["tmpl"]
                    if ch["attach_to"]:
                        rec["attach_to"] = ch["attach_to"]

        for exp in bp_pkg.exports:
            cname = exp.class_name.split(".")[-1]
            if cname not in schema.classes or cname in ("Function", "BlueprintGeneratedClass"):
                continue
            try:
                props, _ = bp_pkg.read_export_properties(exp)
            except Exception:
                continue

            if cname == "EgoWheelAssemblyControllerComponent":
                wmap = props.get("WheelLocalLocations") or {}
                if isinstance(wmap, dict):
                    for k, v in wmap.items():
                        if isinstance(v, (tuple, list)) and len(v) == 3:
                            wheel_locations[str(k)] = (float(v[0]), float(v[1]), float(v[2]))

            elif cname in ("StaticMeshComponent", "SkeletalMeshComponent", "PoseableMeshComponent"):
                mref = props.get("StaticMesh") or props.get("SkeletalMesh") or props.get("SkinnedAsset")
                if not mref or mref == "None":
                    continue
                vis = props.get("bVisible", True)
                if vis is None:
                    vis = True
                comp_name = exp.name.replace("_GEN_VARIABLE", "")
                att_info = scs_attach_map.get(exp.name) or {}
                parent_tmpl = att_info.get("parent_tmpl")
                parent_comp = parent_tmpl.replace("_GEN_VARIABLE", "") if parent_tmpl else None
                components.append({
                    "name": comp_name,
                    "class": "SkeletalMeshComponent" if cname == "PoseableMeshComponent" else cname,
                    "mesh_ref": mref,
                    "visible": bool(vis),
                    "loc": props.get("RelativeLocation"),
                    "rot": props.get("RelativeRotation"),
                    "scale": props.get("RelativeScale3D"),
                    "overrides": props.get("OverrideMaterials"),
                    "parent_comp": parent_comp,
                    "attach_to": att_info.get("attach_to"),
                })

    # Also ensure glass SK meshes in the vehicle folder are included if not explicitly referenced in BP
    seen_mesh_paths: Set[str] = set()
    for c in components:
        vp = vfs.resolve_game_path(c["mesh_ref"])
        if vp:
            seen_mesh_paths.add(vp.lower())

    veh_dir_prefix = f"UnrealApViz/Content/Ego/{vehicle.codename}/"
    # If Blueprint had no mesh components (or vehicle had no BP), discover meshes directly from its folder
    if not components:
        for vp in vfs.list_files(".uasset"):
            if not vp.startswith(veh_dir_prefix):
                continue
            stem = vp.rsplit("/", 1)[-1][:-7]
            if stem.startswith(("SK_", "SM_")) and "skeleton" not in stem.lower():
                rel = vp[len("UnrealApViz/Content/") : -7]
                components.append({
                    "name": stem,
                    "class": "SkeletalMeshComponent" if stem.startswith("SK_") else "StaticMeshComponent",
                    "mesh_ref": f"/Game/{rel}.{stem}",
                    "visible": True,
                    "loc": None,
                    "rot": None,
                    "scale": None,
                    "overrides": None,
                })
                seen_mesh_paths.add(vp.lower())
    else:
        # Ensure vehicle exterior/interior glass skeletal meshes are attached (some BPs bind them dynamically)
        for vp in vfs.list_files(".uasset"):
            if not vp.startswith(veh_dir_prefix):
                continue
            stem = vp.rsplit("/", 1)[-1][:-7]
            if stem.startswith("SK_") and "glass" in stem.lower() and vp.lower() not in seen_mesh_paths:
                rel = vp[len("UnrealApViz/Content/") : -7]
                components.append({
                    "name": stem,
                    "class": "SkeletalMeshComponent",
                    "mesh_ref": f"/Game/{rel}.{stem}",
                    "visible": True,
                    "loc": None,
                    "rot": None,
                    "scale": None,
                    "overrides": None,
                })
                seen_mesh_paths.add(vp.lower())

    # 2. Load primary SkeletalMesh first so its Armature & SkeletalMeshSockets can parent attached sub-meshes!
    primary_skin_idx: Optional[int] = None
    primary_comp_name: Optional[str] = None
    primary_bones: Dict[str, Tuple[float, float, float]] = {}
    bone_node_map: Dict[str, int] = {}
    socket_node_map: Dict[str, int] = {}
    comp_node_map: Dict[str, int] = {}
    exported_parts: List[Dict[str, Any]] = []
    total_triangles = 0
    total_vertices = 0

    def _register_skeleton_sockets(skel_mesh_vpath: str) -> None:
        """Read SkeletalMeshSocket definitions from SkeletalMesh and its referenced Skeleton asset."""
        socket_defs: List[Dict[str, Any]] = []
        try:
            sk_pkg = UAssetPackage(*vfs.read_asset_files(skel_mesh_vpath), schema)
        except Exception:
            return
        skel_ref: Optional[str] = None
        for e in sk_pkg.exports:
            cn = e.class_name.split(".")[-1]
            if cn == "SkeletalMesh" and cn in schema.classes:
                try:
                    p, _ = sk_pkg.read_export_properties(e)
                    skel_ref = p.get("Skeleton")
                except Exception:
                    pass
            elif "Socket" in cn and cn in schema.classes:
                try:
                    p, _ = sk_pkg.read_export_properties(e)
                    socket_defs.append(p)
                except Exception:
                    pass
        if skel_ref:
            svp = vfs.resolve_game_path(skel_ref)
            if svp:
                try:
                    spkg = UAssetPackage(*vfs.read_asset_files(svp), schema)
                    for e in spkg.exports:
                        cn = e.class_name.split(".")[-1]
                        if "Socket" in cn and cn in schema.classes:
                            p, _ = spkg.read_export_properties(e)
                            socket_defs.append(p)
                except Exception:
                    pass
        for sdef in socket_defs:
            sname = str(sdef.get("SocketName") or "").strip()
            bname = str(sdef.get("BoneName") or "").strip()
            if not sname or not bname:
                continue
            bnode = bone_node_map.get(bname.lower())
            if bnode is None:
                continue
            snode = glb.add_empty_node(
                name=sname,
                translation_ue=sdef.get("RelativeLocation"),
                rotation_ue_deg=sdef.get("RelativeRotation"),
                scale_ue=sdef.get("RelativeScale"),
                parent_node=bnode,
            )
            socket_node_map[sname.lower()] = snode

    def _resolve_attachment_parent(comp: Dict[str, Any]) -> Optional[int]:
        """Resolve a Blueprint component's parent glTF node (socket -> bone -> non-primary parent component)."""
        att = (comp.get("attach_to") or "").strip()
        if att:
            alow = att.lower()
            if alow in socket_node_map:
                return socket_node_map[alow]
            if alow in bone_node_map:
                return bone_node_map[alow]
            stripped = alow.removesuffix("socket")
            if stripped in bone_node_map:
                return bone_node_map[stripped]
        pcomp = comp.get("parent_comp")
        if pcomp and pcomp != primary_comp_name and pcomp in comp_node_map:
            return comp_node_map[pcomp]
        return None

    # Sort topologically: primary SkeletalMesh first, then non-child components, then child components
    comp_names = {c["name"] for c in components}

    def _comp_depth(c: Dict[str, Any]) -> int:
        d = 0
        cur = c.get("parent_comp")
        seen: Set[str] = set()
        while cur and cur in comp_names and cur not in seen:
            seen.add(cur)
            d += 1
            nxt = next((x for x in components if x["name"] == cur), None)
            cur = nxt.get("parent_comp") if nxt else None
        return d

    components.sort(
        key=lambda c: (
            0 if c["class"] == "SkeletalMeshComponent" and "glass" not in c["name"].lower() else 1,
            _comp_depth(c),
            c["name"],
        )
    )

    for comp in components:
        if not _should_include_component(comp["name"], comp["mesh_ref"], comp["visible"], opts):
            continue
        vpath = vfs.resolve_game_path(comp["mesh_ref"])
        if not vpath:
            continue
        mesh = _load_mesh(vpath, vfs, schema)
        if mesh is None or len(mesh.positions) == 0:
            continue

        skin_idx: Optional[int] = None
        if opts.include_rig and mesh.bones:
            if primary_skin_idx is None:
                primary_skin_idx, joint_nodes = glb.add_skeleton(mesh.bones)
                primary_comp_name = comp["name"]
                skin_idx = primary_skin_idx
                for b, jnode in zip(mesh.bones, joint_nodes):
                    primary_bones[b.name] = b.translation
                    bone_node_map[b.name.lower()] = jnode
                _register_skeleton_sockets(vpath)
            elif len(mesh.bones) == len(glb.skins[primary_skin_idx]["joints"]):
                skin_idx = primary_skin_idx
            else:
                skin_idx, _ = glb.add_skeleton(mesh.bones, prefix=f"{comp['name']}_")

        parent_gltf_node = None if skin_idx is not None else _resolve_attachment_parent(comp)
        local_trs_gltf = None
        if skin_idx is None and parent_gltf_node is None and bone_node_map:
            inferred_bone = _infer_panel_bone_for_world_component(comp["name"], vehicle.codename, bone_node_map)
            if inferred_bone is not None and inferred_bone in glb.node_world_mats:
                w_bone = glb.node_world_mats[inferred_bone]
                m_comp = ue_trs_to_gltf_mat4(comp.get("loc"), comp.get("rot"), comp.get("scale"))
                l_comp = np.linalg.inv(w_bone) @ m_comp
                local_trs_gltf = decompose_trs_mat4(l_comp)
                parent_gltf_node = inferred_bone

        chmsl_mesh: Optional[ParsedMesh] = None
        if comp["name"].lower() == "light_rear":
            mesh, chmsl_mesh = _split_chmsl_from_rear_light(mesh)

        mat_ids = _build_materials(mesh, comp["name"], comp.get("overrides"))
        n_idx = glb.add_mesh_node(
            mesh=mesh,
            material_indices=mat_ids,
            node_name=comp["name"],
            translation_ue=comp.get("loc"),
            rotation_ue_deg=comp.get("rot"),
            scale_ue=comp.get("scale"),
            skin_idx=skin_idx,
            parent_node=parent_gltf_node,
            local_trs_gltf=local_trs_gltf,
        )
        comp_node_map[comp["name"]] = n_idx
        ntris = sum(s.num_triangles for s in mesh.sections)
        total_triangles += ntris
        total_vertices += int(mesh.positions.shape[0])
        exported_parts.append({
            "name": comp["name"],
            "mesh": mesh.name,
            "vertices": int(mesh.positions.shape[0]),
            "triangles": ntris,
            "bones": len(mesh.bones),
        })

        if chmsl_mesh is not None and len(chmsl_mesh.positions) > 0:
            chmsl_mat_ids = _build_materials(chmsl_mesh, "Light_CHMSL")
            glb.add_mesh_node(
                mesh=chmsl_mesh,
                material_indices=chmsl_mat_ids,
                node_name="Light_CHMSL",
                translation_ue=comp.get("loc"),
                rotation_ue_deg=comp.get("rot"),
                scale_ue=comp.get("scale"),
                parent_node=parent_gltf_node,
                local_trs_gltf=local_trs_gltf,
            )
            ctris = sum(s.num_triangles for s in chmsl_mesh.sections)
            total_triangles += ctris
            total_vertices += int(chmsl_mesh.positions.shape[0])
            exported_parts.append({
                "name": "Light_CHMSL",
                "mesh": chmsl_mesh.name,
                "vertices": int(chmsl_mesh.positions.shape[0]),
                "triangles": ctris,
                "bones": 0,
            })

    # 3. Attach Wheels & Brakes at exact Blueprint WheelLocalLocations (fallback to skeleton Wheel_* bones)
    all_wheels = discover_wheels(vfs)
    chosen_wheel = _pick_wheel(vehicle, opts.wheels, all_wheels)
    attached_wheel_name: Optional[str] = None

    if chosen_wheel is not None:
        # Build 4 corner positions (in UE cm)
        corners: Dict[str, Tuple[float, float, float]] = {}
        if wheel_locations:
            for k, loc in wheel_locations.items():
                kl = k.lower()
                if "lf" in kl or "fl" in kl or "frontleft" in kl:
                    corners["Wheel_LF"] = loc
                elif "rf" in kl or "fr" in kl or "frontright" in kl:
                    corners["Wheel_RF"] = loc
                elif "lr" in kl or "rl" in kl or "rearleft" in kl:
                    corners["Wheel_LR"] = loc
                elif "rr" in kl or "rearright" in kl:
                    corners["Wheel_RR"] = loc
        if not corners:
            for bname, pos in primary_bones.items():
                bl = bname.lower()
                if bl in ("wheel_lf", "wheel_rf", "wheel_lr", "wheel_rr"):
                    corners[bname] = pos

        if corners:
            attached_wheel_name = chosen_wheel.name
            wheel_meshes: List[Tuple[str, ParsedMesh, List[int]]] = []
            for part_label, mpath in (
                ("Tire", chosen_wheel.tire_path),
                ("Rim", chosen_wheel.rim_path),
                ("Cap", chosen_wheel.cap_path),
            ):
                if mpath:
                    wm = _load_mesh(mpath, vfs, schema)
                    if wm is not None and len(wm.positions) > 0:
                        if part_label == "Tire":
                            wm = subdivide_tire_mesh(wm, levels=2)
                        wheel_meshes.append((part_label, wm, _build_materials(wm)))

            brake_f = None
            brake_r = None
            if opts.brakes.lower() != "none":
                bf_vp = vfs.resolve_game_path("/Game/Ego/Common/Components/Brake/SM_Brake_Perf_F.SM_Brake_Perf_F")
                br_vp = vfs.resolve_game_path("/Game/Ego/Common/Components/Brake/SM_Brake_Perf_R.SM_Brake_Perf_R")
                if bf_vp:
                    bm = _load_mesh(bf_vp, vfs, schema)
                    if bm is not None:
                        brake_f = (bm, _build_materials(bm))
                if br_vp:
                    bm = _load_mesh(br_vp, vfs, schema)
                    if bm is not None:
                        brake_r = (bm, _build_materials(bm))

            for cname, loc in sorted(corners.items()):
                is_right = cname.endswith("RF") or cname.endswith("RR")
                is_front = cname.endswith("LF") or cname.endswith("RF")
                # Rotate right-side wheels 180 deg around UE Z axis so rim faces outward
                rot_ue = (0.0, 180.0, 0.0) if is_right else (0.0, 0.0, 0.0)
                pivot = glb.add_empty_node(cname, translation_ue=loc, rotation_ue_deg=rot_ue)
                for part_label, wm, mids in wheel_meshes:
                    glb.add_mesh_node(wm, mids, node_name=f"{cname}_{part_label}", parent_node=pivot)
                    ntris = sum(s.num_triangles for s in wm.sections)
                    total_triangles += ntris
                    total_vertices += int(wm.positions.shape[0])
                brake = brake_f if is_front else brake_r
                if brake is not None:
                    bm, bmids = brake
                    glb.add_mesh_node(bm, bmids, node_name=f"{cname}_Brake", parent_node=pivot)
                    total_triangles += sum(s.num_triangles for s in bm.sections)
                    total_vertices += int(bm.positions.shape[0])

    # 4. Write GLB + optional metadata JSON
    glb_path = out_dir / f"{vehicle.id}.glb"
    glb_size = glb.write_glb(glb_path, root_name=vehicle.codename, yaw_deg=opts.yaw_deg)

    summary = {
        "vehicle_id": vehicle.id,
        "display_name": vehicle.display_name,
        "codename": vehicle.codename,
        "glb_path": str(glb_path),
        "glb_bytes": glb_size,
        "paint": opts.paint or "default",
        "wheel": attached_wheel_name or "none",
        "variants": sorted(opts.variants),
        "total_vertices": total_vertices,
        "total_triangles": total_triangles,
        "materials": len(glb.materials),
        "textures": len(glb.textures),
        "parts": exported_parts,
    }
    if opts.write_metadata:
        meta_path = out_dir / f"{vehicle.id}.json"
        meta_path.write_text(json.dumps(summary, indent=2), encoding="utf-8")
    return summary
