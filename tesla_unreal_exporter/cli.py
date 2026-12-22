"""Command-line and interactive interface for tesla-unreal-model-exporter."""

from __future__ import annotations

import argparse
import json
import sys
from pathlib import Path
from typing import Any, Dict, List, Optional

from . import __version__
from .bundle import ExtractedBundle, open_bundle
from .catalog import discover_paints, discover_vehicles, discover_wheels, match_vehicle
from .export.scene import ExportOptions, export_vehicle

_COMMANDS = {"list", "extract", "wheels", "unpack", "gui", "wizard"}


def _add_common_args(parser: argparse.ArgumentParser) -> None:
    parser.add_argument(
        "source",
        type=Path,
        help="Path to a Tesla Android bundle (.xapk / .apkm / .apks / .apk) or extracted folder",
    )
    parser.add_argument(
        "--cache-dir",
        type=Path,
        default=None,
        help="Cache directory for unpacked paks, AES key, and reflection schema",
    )
    parser.add_argument(
        "--aes-key",
        type=str,
        default=None,
        help="Optional 64-hex-char AES-256 key (auto-recovered from libUnreal.so if omitted)",
    )


def _select_vehicles(vehicles, args) -> List:
    if args.all:
        return list(vehicles)

    if args.models:
        selected = []
        for token in args.models.split(","):
            token = token.strip()
            if not token:
                continue
            vehicle = match_vehicle(vehicles, token)
            if vehicle is None:
                available = ", ".join(v.id for v in vehicles)
                print(f"Unknown vehicle {token!r}. Available: {available}", file=sys.stderr)
                raise ValueError("unknown vehicle")
            if vehicle not in selected:
                selected.append(vehicle)
        return selected

    default = match_vehicle(vehicles, "bayberry") or vehicles[0]
    return [default]


def _run_export(
    selected: List,
    bundle: ExtractedBundle,
    opts: ExportOptions,
    out_root: Path,
    subdirs: bool = False,
) -> List[Dict[str, Any]]:
    results: List[Dict[str, Any]] = []
    for vehicle in selected:
        out_dir = out_root / vehicle.id if len(selected) > 1 or subdirs else out_root
        print(f"Exporting {vehicle.display_name} ({vehicle.id}) -> {out_dir} ...")
        result = export_vehicle(vehicle, bundle.vfs, bundle.schema, out_dir, opts)
        mb = result["glb_bytes"] / (1024 * 1024)
        print(
            f"  OK: {result['glb_path']} ({mb:.2f} MiB, "
            f"{result['total_triangles']:,} tris, {result['materials']} mats, "
            f"{result['textures']} textures, wheel={result['wheel']})"
        )
        results.append(result)
    return results


def _cmd_list(args: argparse.Namespace) -> int:
    bundle = open_bundle(args.source, cache_root=args.cache_dir, aes_key_hex=args.aes_key)
    vehicles = discover_vehicles(bundle.vfs)
    wheels = discover_wheels(bundle.vfs)
    paints = discover_paints(bundle.vfs)

    if args.json:
        payload = {
            "vehicles": [
                {
                    "id": v.id,
                    "name": v.display_name,
                    "codename": v.codename,
                    "aliases": v.aliases,
                    "default_wheel": v.default_wheel,
                    "paints": v.paints,
                }
                for v in vehicles
            ],
            "wheels": [{"id": w.id, "family": w.family, "name": w.name} for w in wheels],
            "paints": sorted(paints.keys()),
        }
        print(json.dumps(payload, indent=2))
        return 0

    print(f"Found {len(vehicles)} vehicles, {len(wheels)} wheels, {len(paints)} global paints:\n")
    print(f"{'ID':20s} {'NAME':34s} {'CODENAME':14s} {'DEFAULT WHEEL':18s} PAINTS")
    print("-" * 104)
    for v in vehicles:
        paint_preview = ", ".join(v.paints[:4]) + (" ..." if len(v.paints) > 4 else "")
        print(f"{v.id:20s} {v.display_name:34s} {v.codename:14s} {v.default_wheel:18s} {paint_preview}")
    return 0


def _cmd_extract(args: argparse.Namespace) -> int:
    bundle = open_bundle(args.source, cache_root=args.cache_dir, aes_key_hex=args.aes_key)
    vehicles = discover_vehicles(bundle.vfs)
    if not vehicles:
        print("No vehicles found in bundle.", file=sys.stderr)
        return 1

    try:
        selected = _select_vehicles(vehicles, args)
    except ValueError:
        return 2

    variants = {v.strip().lower() for v in (args.variant or "").split(",") if v.strip()}
    opts = ExportOptions(
        paint=args.paint,
        paint_brightness=args.paint_brightness,
        variants=variants,
        wheels=args.wheels,
        brakes=args.brakes,
        keep_all=args.keep_all,
        include_rig=not args.no_rig,
        max_texture_size=args.max_texture_size,
        yaw_deg=args.yaw,
        write_metadata=not args.no_metadata,
    )

    results = _run_export(selected, bundle, opts, Path(args.output), subdirs=args.subdirs)
    if args.json:
        print(json.dumps(results, indent=2))
    return 0


def _cmd_unpack(args: argparse.Namespace) -> int:
    bundle = open_bundle(args.source, cache_root=args.cache_dir, aes_key_hex=args.aes_key)
    out_dir = Path(args.output)
    count = bundle.vfs.unpack_all(out_dir)
    print(f"Unpacked {count} files from {len(bundle.pak_paths)} pak archives -> {out_dir}")
    return 0


def _cmd_wheels(args: argparse.Namespace) -> int:
    bundle = open_bundle(args.source, cache_root=args.cache_dir, aes_key_hex=args.aes_key)
    wheels = discover_wheels(bundle.vfs)
    print(f"{'FAMILY':26s} {'NAME':28s} {'RIM':5s} {'CAP':5s}")
    print("-" * 68)
    for wheel in wheels:
        print(
            f"{wheel.family:26s} {wheel.name:28s} "
            f"{'yes' if wheel.rim_path else '-':5s} {'yes' if wheel.cap_path else '-':5s}"
        )
    return 0


def _clean_input_path(raw: str) -> str:
    return raw.strip().strip('"').strip("'")


def _prompt(text: str, default: str = "") -> str:
    answer = input(text).strip()
    return answer if answer else default


def _choose_vehicles_interactive(vehicles) -> List:
    while True:
        raw = input(
            "选择要导出的车型（多个 ID 用逗号分隔，all 导出全部，直接回车默认 bayberry）: "
        ).strip()
        if not raw:
            return [match_vehicle(vehicles, "bayberry") or vehicles[0]]
        if raw.lower() in ("all", "*", "全部"):
            return list(vehicles)

        selected = []
        for token in raw.replace("，", ",").split(","):
            token = token.strip()
            if not token:
                continue
            vehicle = match_vehicle(vehicles, token)
            if vehicle is None:
                print(f"未找到车型 {token!r}，请输入上面列出的车型 ID。")
                selected = []
                break
            if vehicle not in selected:
                selected.append(vehicle)
        if selected:
            return selected


def _interactive_mode(initial_source: Optional[str] = None) -> int:
    """Double-click / drag-and-drop friendly wizard, also used when no arguments are given."""
    print(f"\nTesla Unreal Model Exporter {__version__}")
    print("从 Tesla 安卓安装包提取 3D 车辆模型（.glb）\n")

    try:
        source_raw = initial_source or ""
        while True:
            if not source_raw:
                source_raw = _clean_input_path(
                    input("请拖入或输入 Tesla 安装包路径（.xapk / .apkm / .apks / .apk）: ")
                )
            if source_raw and Path(source_raw).exists():
                break
            print(f"路径不存在：{source_raw or '（空）'}")
            source_raw = ""

        print("\n正在读取安装包（首次读取会建立本地缓存）...")
        bundle = open_bundle(Path(source_raw))
        vehicles = discover_vehicles(bundle.vfs)
        if not vehicles:
            print("安装包中未找到可用车型。", file=sys.stderr)
            return 1
        wheels = discover_wheels(bundle.vfs)

        print(f"\n共找到 {len(vehicles)} 款车型、{len(wheels)} 套轮毂：")
        for v in vehicles:
            print(f"  {v.id:20s} {v.display_name}  (默认轮毂: {v.default_wheel})")
        print()

        try:
            selected = _choose_vehicles_interactive(vehicles)
        except EOFError:
            print("\n已取消。")
            return 1

        try:
            out_raw = _clean_input_path(_prompt("输出目录 [output]: ", "output"))
            paint_raw = _prompt("指定车漆（留空使用默认车漆）: ", "")
            wheels_raw = _prompt("指定轮毂（留空使用默认轮毂，none 不装轮组）: ", "default")
        except EOFError:
            print("\n已取消。")
            return 1

        opts = ExportOptions(
            paint=paint_raw or None,
            wheels=wheels_raw or "default",
        )
        print()
        results = _run_export(selected, bundle, opts, Path(out_raw))
        print("\n导出完成：")
        for result in results:
            print(f"  {Path(result['glb_path']).resolve()}")
        return 0
    except KeyboardInterrupt:
        print("\n已取消。")
        return 130
    except Exception as error:
        print(f"\n提取失败：{error}", file=sys.stderr)
        return 1
    finally:
        if initial_source is not None or not sys.argv[1:]:
            try:
                input("\n按回车键退出...")
            except (EOFError, KeyboardInterrupt):
                pass


def _cmd_gui(args: argparse.Namespace) -> int:
    from .gui import main as gui_main

    argv: List[str] = []
    if args.bundle:
        argv.append(str(args.bundle))
    return gui_main(argv)


def _cmd_wizard(args: argparse.Namespace) -> int:
    return _interactive_mode(str(args.bundle) if args.bundle else None)


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        prog="tesla-unreal-export",
        description=(
            "Extract Blender-ready glTF 2.0 (.glb) vehicle models from "
            "Unreal Engine 5.6 based Tesla Android app bundles (4.63.5 and newer)."
        ),
    )
    parser.add_argument("--version", action="version", version=f"%(prog)s {__version__}")
    sub = parser.add_subparsers(dest="command", required=True)

    p_gui = sub.add_parser("gui", help="Open the native desktop application window")
    p_gui.add_argument("bundle", type=Path, nargs="?", default=None, help="Optional Tesla bundle to load on startup")
    p_gui.set_defaults(func=_cmd_gui)

    p_wizard = sub.add_parser("wizard", help="Run the text-based extraction wizard in a terminal")
    p_wizard.add_argument("bundle", type=Path, nargs="?", default=None, help="Optional Tesla bundle to preload")
    p_wizard.set_defaults(func=_cmd_wizard)

    p_list = sub.add_parser("list", help="List vehicles, paints, and wheels in the bundle")
    _add_common_args(p_list)
    p_list.add_argument("--json", action="store_true", help="Output machine-readable JSON")
    p_list.set_defaults(func=_cmd_list)

    p_extract = sub.add_parser("extract", help="Extract one or more vehicles as .glb files")
    _add_common_args(p_extract)
    p_extract.add_argument("-o", "--output", type=Path, default=Path("output"), help="Output directory")
    p_extract.add_argument("--models", type=str, default=None, help="Comma-separated vehicle IDs or aliases (e.g. bayberry,cybertruck)")
    p_extract.add_argument("--all", action="store_true", help="Extract every vehicle in the bundle")
    p_extract.add_argument("--paint", type=str, default=None, help="Factory paint override (e.g. Quicksilver, UltraRed, StealthGrey)")
    p_extract.add_argument("--paint-brightness", type=float, default=2.8, help="Linear car paint brightness multiplier (default: 2.8)")
    p_extract.add_argument("--variant", type=str, default="", help="Comma-separated variants: performance,rhd,seats_7,seats_6,yoke,plate_eu,plate_us")
    p_extract.add_argument("--wheels", type=str, default="default", help="Wheel choice: default, none, or a wheel name substring")
    p_extract.add_argument("--brakes", type=str, default="default", help="Brakes: default or none")
    p_extract.add_argument("--keep-all", action="store_true", help="Keep hidden variant/helper meshes instead of filtering")
    p_extract.add_argument("--no-rig", action="store_true", help="Export static geometry without armature/skin")
    p_extract.add_argument("--max-texture-size", type=int, default=2048, help="Max texture dimension in pixels (default: 2048)")
    p_extract.add_argument("--yaw", type=float, default=0.0, help="Rotate root vehicle around the vertical axis (degrees)")
    p_extract.add_argument("--subdirs", action="store_true", help="Always write each vehicle into its own subfolder")
    p_extract.add_argument("--no-metadata", action="store_true", help="Skip writing sidecar <vehicle>.json metadata")
    p_extract.add_argument("--json", action="store_true", help="Print export summaries as JSON")
    p_extract.set_defaults(func=_cmd_extract)

    p_wheels = sub.add_parser("wheels", help="List all wheels available in the bundle")
    _add_common_args(p_wheels)
    p_wheels.set_defaults(func=_cmd_wheels)

    p_unpack = sub.add_parser("unpack", help="Decrypt and Oodle-decompress raw .uasset/.uexp/.ubulk files")
    _add_common_args(p_unpack)
    p_unpack.add_argument("-o", "--output", type=Path, default=Path("unpacked"), help="Destination directory")
    p_unpack.set_defaults(func=_cmd_unpack)

    return parser


def main(argv: Optional[List[str]] = None) -> int:
    args_list = list(sys.argv[1:] if argv is None else argv)
    if not args_list:
        from .gui import main as gui_main

        return gui_main([])
    first = args_list[0]
    if (
        first not in _COMMANDS
        and not first.startswith("-")
        and Path(_clean_input_path(first)).is_file()
    ):
        from .gui import main as gui_main

        return gui_main([_clean_input_path(first)])

    parser = build_parser()
    args = parser.parse_args(args_list)
    return int(args.func(args))
