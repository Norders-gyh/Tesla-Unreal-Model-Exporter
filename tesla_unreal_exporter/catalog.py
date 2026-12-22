"""Automatic discovery of Tesla vehicles, wheels, and factory paints inside the mounted VFS."""

from __future__ import annotations

from dataclasses import dataclass, field
from typing import Dict, List, Optional

from .unreal.pak import PakVFS


@dataclass
class VehicleEntry:
    id: str
    display_name: str
    codename: str
    aliases: List[str]
    blueprint_path: Optional[str]  # VFS path to BP_*.uasset
    main_skel_path: Optional[str]  # VFS path to primary SK_*.uasset
    wheel_family: str              # e.g. "M3Wheels/Bayberry", "M3Wheels/Model3", "P3Wheels", "CTWheels", "LegacySXWheels"
    default_wheel: str             # Default wheel directory/name substring
    paints: List[str] = field(default_factory=list)
    extra_meshes: List[str] = field(default_factory=list)


@dataclass
class WheelEntry:
    id: str
    family: str
    name: str
    rim_path: Optional[str]
    cap_path: Optional[str]
    tire_path: Optional[str]


# Human-readable metadata & aliases for known Tesla codenames; unknown Ego dirs are also auto-discovered!
_KNOWN_VEHICLES: Dict[str, dict] = {
    "bayberry": {
        "id": "bayberry",
        "display_name": "Model Y (2025+ Juniper)",
        "aliases": ["juniper", "modely2025", "my25", "bayberryego"],
        "wheel_family": "M3Wheels/Bayberry",
        "default_wheel": "Crossflow_19",
    },
    "bayberrye41": {
        "id": "bayberry_e41",
        "display_name": "Model Y (2025+ Standard / E41)",
        "aliases": ["e41", "bayberrye41", "modely_standard"],
        "wheel_family": "M3Wheels/Bayberry",
        "default_wheel": "E41_Aperture_18",
    },
    "bayberrye80": {
        "id": "bayberry_e80",
        "display_name": "Model Y L (Long Wheelbase / E80)",
        "aliases": ["e80", "bayberrye80", "modely_l"],
        "wheel_family": "M3Wheels/Bayberry",
        "default_wheel": "E80_Uberhelix_20",
    },
    "modely": {
        "id": "model_y",
        "display_name": "Model Y (2020-2024)",
        "aliases": ["y", "modely", "y_high"],
        "wheel_family": "M3Wheels/ModelY",
        "default_wheel": "Gemini",
    },
    "poppyseed": {
        "id": "poppyseed",
        "display_name": "Model 3 (2024+ Highland)",
        "aliases": ["highland", "model3_2024", "m3h", "poppyseedego"],
        "wheel_family": "M3Wheels/Poppyseed",
        "default_wheel": "Photon",
    },
    "model3": {
        "id": "model_3",
        "display_name": "Model 3 (2017-2023)",
        "aliases": ["3", "model3", "m3"],
        "wheel_family": "M3Wheels/Model3",
        "default_wheel": "Aero",
    },
    "p3s": {
        "id": "model_s_palladium",
        "display_name": "Model S (2021+ Palladium)",
        "aliases": ["p3s", "s_palladium", "models_plaid", "ms_palladium"],
        "wheel_family": "P3Wheels",
        "default_wheel": "Tempest",
    },
    "models": {
        "id": "model_s",
        "display_name": "Model S (Legacy)",
        "aliases": ["s", "models", "ms"],
        "wheel_family": "LegacySXWheels",
        "default_wheel": "Slipstream",
    },
    "p3x": {
        "id": "model_x_palladium",
        "display_name": "Model X (2021+ Palladium)",
        "aliases": ["p3x", "x_palladium", "modelx_plaid", "mx_palladium"],
        "wheel_family": "P3Wheels",
        "default_wheel": "Cyberstream",
    },
    "modelx": {
        "id": "model_x",
        "display_name": "Model X (Legacy)",
        "aliases": ["x", "modelx", "mx"],
        "wheel_family": "LegacySXWheels",
        "default_wheel": "Slipstream",
    },
    "cybertruck": {
        "id": "cybertruck",
        "display_name": "Cybertruck",
        "aliases": ["ct", "cyber"],
        "wheel_family": "CTWheels",
        "default_wheel": "Core",
    },
}

_SKIP_EGO_DIRS = {
    "common",
    "m3common",
    "p2common",
    "legacysxcommon",
    "m3wheels",
    "p3wheels",
    "ctwheels",
    "legacysxwheels",
    "ghost_car",
    "santacommon",
    "santascene_misc",
    "parkscene",
}


def discover_paints(vfs: PakVFS) -> Dict[str, str]:
    """Return mapping of lowercase paint name -> Game object ref from MaterialLibrary/Instance/Paint."""
    paints: Dict[str, str] = {}
    for vp in vfs.list_files(".uasset"):
        low = vp.lower()
        if "/materiallibrary/instance/paint/mi_paint_" in low:
            stem = vp.rsplit("/", 1)[-1][:-7]
            pname = stem[len("MI_Paint_") :]
            if pname and pname.lower() not in ("base", "colorizer"):
                rel = vp[len("UnrealApViz/Content/") : -7]
                paints[pname.lower()] = f"/Game/{rel}.{stem}"
    return paints


def discover_wheels(vfs: PakVFS) -> List[WheelEntry]:
    """Discover all wheel Rim/Cap/Tire combinations across M3Wheels, P3Wheels, CTWheels, LegacySXWheels."""
    default_tire = vfs.resolve_game_path("/Game/Ego/Common/Wheels/SM_Tire.SM_Tire")
    by_dir: Dict[str, Dict[str, str]] = {}

    for vp in vfs.list_files(".uasset"):
        low = vp.lower()
        if "wheels/" not in low:
            continue
        fname = vp.rsplit("/", 1)[-1]
        if not fname.startswith("SM_"):
            continue
        parent = vp.rsplit("/", 1)[0]
        rec = by_dir.setdefault(parent, {})
        fl = fname.lower()
        if "cap" in fl:
            rec.setdefault("cap", vp)
        elif "tire" in fl:
            rec.setdefault("tire", vp)
        elif "rim" in fl or "wheel" in fl:
            if "rim" not in rec or "dark" not in fl:
                rec["rim"] = vp

    wheels: List[WheelEntry] = []
    for folder, rec in sorted(by_dir.items()):
        if "rim" not in rec and "cap" not in rec:
            continue
        parts = folder.split("/")
        name = parts[-1]
        # Family path relative to Content/Ego/
        try:
            ego_idx = parts.index("Ego")
            family = "/".join(parts[ego_idx + 1 : -1])
        except ValueError:
            family = parts[-2] if len(parts) >= 2 else "Wheels"
        wid = f"{family.replace('/', '_').lower()}_{name.lower()}"
        wheels.append(
            WheelEntry(
                id=wid,
                family=family,
                name=name,
                rim_path=rec.get("rim"),
                cap_path=rec.get("cap"),
                tire_path=rec.get("tire") or default_tire,
            )
        )
    return wheels


def discover_vehicles(vfs: PakVFS) -> List[VehicleEntry]:
    """Auto-discover all Tesla vehicles present in the mounted Unreal pak VFS."""
    ego_prefix = "UnrealApViz/Content/Ego/"
    dirs: Dict[str, List[str]] = {}
    for vp in vfs.list_files(".uasset"):
        if not vp.startswith(ego_prefix):
            continue
        rest = vp[len(ego_prefix) :]
        if "/" not in rest:
            continue
        top = rest.split("/", 1)[0]
        if top.lower() in _SKIP_EGO_DIRS:
            continue
        dirs.setdefault(top, []).append(vp)

    global_paints = discover_paints(vfs)
    vehicles: List[VehicleEntry] = []

    for codename, files in sorted(dirs.items()):
        # Must contain at least one SkeletalMesh or vehicle Blueprint
        sk_files = [f for f in files if f.rsplit("/", 1)[-1].startswith("SK_") and "glass" not in f.lower() and "skeleton" not in f.lower()]
        bp_files = [
            f
            for f in files
            if (
                f.rsplit("/", 1)[-1].startswith("BP_")
                or "blueprint" in f.rsplit("/", 1)[-1].lower()
            )
            and f.count("/") <= 4
        ]
        if not sk_files and not bp_files:
            continue

        # Pick primary SK_ (shortest filename / top-level)
        main_sk = min(sk_files, key=lambda x: (x.count("/"), len(x))) if sk_files else None
        bp = min(bp_files, key=lambda x: (x.count("/"), len(x))) if bp_files else None

        # Discover vehicle-specific paint overrides (MI_Paint_*, excluding translucent overlays)
        veh_paints: List[str] = []
        for f in files:
            fn = f.rsplit("/", 1)[-1][:-7]
            fl = fn.lower()
            if fl.startswith("mi_paint_") and "colorizer" not in fl and "translucent" not in fl:
                p = fn[len("MI_Paint_") :]
                for suf in (
                    f"_{codename}", "_Bayberry", "_Model3", "_ModelY", "_ModelS",
                    "_ModelX", "_Poppyseed", "_E41", "_E80", "_MS", "_MX",
                ):
                    if p.lower().endswith(suf.lower()):
                        p = p[: -len(suf)]
                        break
                if p and p not in veh_paints:
                    veh_paints.append(p)
        if not veh_paints:
            veh_paints = sorted(p.title() for p in global_paints.keys())

        meta = _KNOWN_VEHICLES.get(codename.lower())
        if meta:
            vid = meta["id"]
            dname = meta["display_name"]
            aliases = list(meta["aliases"]) + [codename.lower()]
            wfam = meta["wheel_family"]
            dw = meta["default_wheel"]
        else:
            vid = codename.lower()
            dname = codename
            aliases = [codename.lower()]
            wfam = "M3Wheels"
            dw = ""

        vehicles.append(
            VehicleEntry(
                id=vid,
                display_name=dname,
                codename=codename,
                aliases=sorted(set(aliases)),
                blueprint_path=bp,
                main_skel_path=main_sk,
                wheel_family=wfam,
                default_wheel=dw,
                paints=sorted(veh_paints),
            )
        )

    return vehicles


def match_vehicle(vehicles: List[VehicleEntry], query: str) -> Optional[VehicleEntry]:
    q = query.strip().lower()
    for v in vehicles:
        if v.id.lower() == q or v.codename.lower() == q or q in v.aliases:
            return v
    for v in vehicles:
        if q in v.id.lower() or q in v.display_name.lower():
            return v
    return None
