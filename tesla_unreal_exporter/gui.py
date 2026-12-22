"""Native Tkinter desktop application for Tesla Unreal Model Exporter."""

from __future__ import annotations

import json
import locale
import os
import queue
import re
import subprocess
import sys
import threading
import tkinter as tk
import zipfile
from dataclasses import dataclass
from pathlib import Path
from tkinter import filedialog, messagebox, ttk
from typing import Any, Callable, Dict, List, Optional, Tuple

from PIL import Image, ImageChops, ImageFilter, ImageTk

from . import __version__
from .widgets import (
    ASSETS, BG, BLUE, BODY, GREEN, INK, LINE, MUTED, PALE, RED, WHITE,
    Action, ScrollPanel, Surface, Theme,
)
from .bundle import ExtractedBundle, open_bundle
from .catalog import VehicleEntry, WheelEntry, discover_paints, discover_vehicles, discover_wheels
from .export.scene import ExportOptions, export_vehicle

APP_NAME = "Tesla Unreal Model Exporter"
ALLOWED_SUFFIXES = (".xapk", ".apkm", ".apks", ".apk")

# Viewports in the configurator's 720 × 405 canvas. Keep the same scale for
# all Model Y variants, including the longer wheelbase, and allow for shadows.
DEFAULT_PROFILE_BOX = (125, 93, 595, 289)
PROFILE_BOXES = {
    "bayberry_e80": (132, 93, 602, 289),
    "cybertruck": (87, 77, 637, 306),
    "model_3": (68, 66, 660, 313),
    "model_s": (62, 62, 658, 311),
}


class UserError(Exception):
    """Validation or extraction error with a user-facing message."""


def default_data_dir() -> Path:
    if sys.platform == "win32":
        root = os.environ.get("LOCALAPPDATA") or os.environ.get("APPDATA")
        if root:
            return Path(root) / "TeslaUnrealModelExporter"
    elif sys.platform == "darwin":
        return Path.home() / "Library" / "Application Support" / "TeslaUnrealModelExporter"
    return Path(os.environ.get("XDG_DATA_HOME") or (Path.home() / ".local" / "share")) / "tesla-unreal-model-exporter"


def default_output_dir() -> Path:
    return (Path.home() / "TeslaUnrealModels").resolve()


def manifest_for_bundle(path: Path) -> Optional[Dict[str, str]]:
    try:
        with zipfile.ZipFile(path, "r") as archive:
            try:
                entry = archive.getinfo("manifest.json")
            except KeyError:
                return None
            if entry.file_size > 128 * 1024:
                return None
            data = json.loads(archive.read("manifest.json").decode("utf-8"))
    except Exception:
        return None
    package_name = data.get("package_name")
    version_name = data.get("version_name")
    version_code = str(data.get("version_code") or "")
    if (
        not isinstance(package_name, str)
        or len(package_name) > 200
        or not re.fullmatch(r"[a-zA-Z0-9_]+(?:\.[a-zA-Z0-9_]+)+", package_name)
    ):
        return None
    return {
        "id": package_name,
        "version": version_name
        if isinstance(version_name, str) and re.fullmatch(r"[\w.+-]{1,60}", version_name)
        else "",
        "build": version_code if re.fullmatch(r"\d{1,12}", version_code) else "",
    }


@dataclass
class InspectedBundle:
    path: Path
    name: str
    size: int
    app: Optional[Dict[str, str]]
    bundle: ExtractedBundle
    vehicles: List[VehicleEntry]
    wheels: List[WheelEntry]
    paints: List[str]


def validate_bundle_path(path: Path) -> Path:
    target = Path(path).expanduser()
    if not target.is_file():
        raise UserError("Bundle file is missing.")
    if target.suffix.lower() not in ALLOWED_SUFFIXES:
        raise UserError("Unsupported bundle type.")
    return target.resolve()


def inspect_bundle(path: Path, cache_root: Path) -> InspectedBundle:
    target = validate_bundle_path(path)
    try:
        bundle = open_bundle(target, cache_root=cache_root)
    except Exception as exc:
        raise UserError(str(exc)) from exc
    vehicles = discover_vehicles(bundle.vfs)
    if not vehicles:
        raise UserError("No vehicles found in bundle.")
    wheels = discover_wheels(bundle.vfs)
    global_paints = discover_paints(bundle.vfs)

    paint_names: Dict[str, str] = {}
    for vehicle in vehicles:
        for paint in vehicle.paints:
            paint_names.setdefault(paint.lower(), paint)
    for key in global_paints:
        paint_names.setdefault(key.lower(), key)
    paints = sorted(paint_names.values(), key=lambda value: value.lower())

    return InspectedBundle(
        path=target,
        name=target.name,
        size=target.stat().st_size,
        app=manifest_for_bundle(target),
        bundle=bundle,
        vehicles=vehicles,
        wheels=wheels,
        paints=paints,
    )


def export_models(
    inspected: InspectedBundle,
    vehicle_ids: List[str],
    output_dir_value: str,
    paint: Optional[str],
    wheels: str,
    include_rig: bool,
    variants: List[str],
    progress: Optional[Callable[[int, int, VehicleEntry], None]] = None,
) -> Dict[str, Any]:
    if not vehicle_ids:
        raise UserError("No vehicles selected.")
    by_id = {vehicle.id: vehicle for vehicle in inspected.vehicles}
    selected: List[VehicleEntry] = []
    for vid in vehicle_ids:
        vehicle = by_id.get(str(vid))
        if vehicle is None:
            raise UserError(f"Unknown vehicle: {vid}")
        if vehicle not in selected:
            selected.append(vehicle)
    if not selected:
        raise UserError("No vehicles selected.")

    raw_dir = str(output_dir_value or "").strip()
    output_dir = Path(raw_dir).expanduser() if raw_dir else default_output_dir()
    if not output_dir.is_absolute():
        output_dir = Path.home() / output_dir
    try:
        output_dir = output_dir.resolve()
        output_dir.mkdir(parents=True, exist_ok=True)
    except OSError as exc:
        raise UserError("Invalid output folder.") from exc
    if not output_dir.is_dir():
        raise UserError("Invalid output folder.")

    options = ExportOptions(
        paint=(paint.strip() if paint and paint.strip() else None),
        variants={str(v).strip().lower() for v in variants if str(v).strip()},
        wheels=wheels or "default",
        include_rig=bool(include_rig),
    )

    results: List[Dict[str, Any]] = []
    errors: List[Dict[str, str]] = []
    total = len(selected)
    for index, vehicle in enumerate(selected, start=1):
        target_dir = output_dir / vehicle.id if total > 1 else output_dir
        try:
            summary = export_vehicle(vehicle, inspected.bundle.vfs, inspected.bundle.schema, target_dir, options)
        except Exception as exc:  # keep exporting the other selected models
            errors.append({"vehicle_id": vehicle.id, "error": str(exc)})
        else:
            results.append({
                "vehicle_id": vehicle.id,
                "display_name": vehicle.display_name,
                "glb_path": str(Path(summary["glb_path"]).resolve()),
                "glb_bytes": int(summary["glb_bytes"]),
                "total_triangles": int(summary["total_triangles"]),
                "materials": int(summary["materials"]),
                "textures": int(summary["textures"]),
                "wheel": summary["wheel"],
            })
        if progress is not None:
            progress(index, total, vehicle)
    if not results and not errors:
        raise UserError("No vehicles selected.")
    return {
        "output_dir": str(output_dir),
        "results": results,
        "errors": errors,
    }


# ---------------------------------------------------------------------------
# Localized text
# ---------------------------------------------------------------------------

TEXTS: Dict[str, Dict[str, str]] = {
    "en": {
        "brand_sub": "Model Exporter",
        "subtitle": "Export GLB models from Tesla Android 4.63.5+ packages.",
        "settings": "Export settings",
        "selected": "{n} of {total} selected",
        "results": "Export results",
        "back": "Back to models",
        "view_results": "View results",
        "reparse": "Parse again",
        "runs_locally": "Runs locally",
        "title": "Export vehicle models",
        "intro": "Choose a Tesla Android 4.63.5 or newer package with Unreal Engine 5.6 assets. Previous compatible releases are listed on APKPure.\n\nAll processing takes place on this device. Only use packages you are authorized to process.",
        "source_files": "Source package",
        "clear": "Clear",
        "choose_bundle_title": "Choose a Tesla package",
        "formats": "XAPK   ·   APKM   ·   APKS   ·   APK",
        "browse_files": "Browse",
        "change_bundle": "Change",
        "output_folder": "Output folder",
        "paint": "Paint",
        "factory_default": "Factory default",
        "wheels": "Wheels",
        "default_wheels": "Default wheels",
        "no_wheels": "No wheels",
        "include_rig": "Include armature and skin",
        "trim_options": "Trim options",
        "variant_performance": "Performance",
        "variant_rhd": "Right-hand drive",
        "variant_seats_7": "7 seats",
        "variant_seats_6": "6 seats",
        "variant_yoke": "Yoke steering",
        "variant_plate_eu": "EU plate",
        "variant_plate_us": "US plate",
        "start_parsing": "Start parsing",
        "parsing": "Parsing…",
        "export_files": "Vehicle models",
        "select_all": "Select all",
        "export_glb": "Export GLB",
        "exporting": "Exporting…",
        "open_output_folder": "Open output folder",
        "waiting_title": "No models yet",
        "waiting_detail": "Choose a package and start parsing to see its models.",
        "ready_to_parse_title": "Package selected",
        "ready_to_parse_detail": "Start parsing to load the vehicle list.",
        "extracting_title": "Extracting models",
        "extracting_detail": "Reading the vehicle list. The first run may take a while.",
        "parsing_failed": "Parsing failed",
        "export_failed": "Export failed",
        "footer": "Files stay on this device. Only use packages you are authorized to process.",
        "unsupported_title": "Unsupported file",
        "choose_dialog_title": "Choose a Tesla bundle",
        "output_dialog_title": "Choose output folder",
        "bundle_filter": "Tesla bundle",
        "all_files": "All files",
        "inventory": "{v} models · {w} wheels · {p} paints",
        "vehicle_info": "{codename}   ·   {wheel}   ·   {paints} paints",
        "vehicle_info_one": "{codename}   ·   {wheel}   ·   1 paint",
        "export_action_multi": "Export GLB ({n})",
        "export_summary": "Exported {n} models",
        "export_one": "Exported 1 model",
        "result_info": "{tris} tris · {m} materials · {tx} textures",
    },
    "zh-CN": {
        "brand_sub": "模型导出工具",
        "subtitle": "从 Tesla Android 4.63.5 及以上版本的安装包中导出 GLB 模型。",
        "settings": "导出设置",
        "selected": "已选 {n} / {total} 款车型",
        "results": "导出结果",
        "back": "返回车型",
        "view_results": "查看结果",
        "reparse": "重新解析",
        "runs_locally": "本地运行",
        "title": "导出车辆模型",
        "intro": "支持 Tesla Android 4.63.5 及以上版本（Unreal Engine 5.6）。可在 APKPure 查看符合版本要求的历史安装包。\n\n所有文件均在本机处理，请仅使用你有权处理的安装包。",
        "source_files": "安装包",
        "clear": "清空",
        "choose_bundle_title": "选择 Tesla 安装包",
        "formats": "XAPK   ·   APKM   ·   APKS   ·   APK",
        "browse_files": "浏览",
        "change_bundle": "更换",
        "output_folder": "输出目录",
        "paint": "车漆",
        "factory_default": "原厂默认",
        "wheels": "轮毂",
        "default_wheels": "默认轮毂",
        "no_wheels": "不装轮组",
        "include_rig": "包含骨骼与蒙皮",
        "trim_options": "选装配置",
        "variant_performance": "性能版",
        "variant_rhd": "右舵",
        "variant_seats_7": "7 座",
        "variant_seats_6": "6 座",
        "variant_yoke": "Yoke 方向盘",
        "variant_plate_eu": "欧标车牌",
        "variant_plate_us": "美标车牌",
        "start_parsing": "开始解析",
        "parsing": "解析中…",
        "export_files": "车型列表",
        "select_all": "全选",
        "export_glb": "导出 GLB",
        "exporting": "导出中…",
        "open_output_folder": "打开输出目录",
        "waiting_title": "等待载入车型",
        "waiting_detail": "选择安装包并开始解析后，车型会显示在这里。",
        "ready_to_parse_title": "已选择安装包",
        "ready_to_parse_detail": "点击「开始解析」载入车型列表。",
        "extracting_title": "正在提取模型",
        "extracting_detail": "正在读取车型列表，首次解析可能需要一些时间。",
        "parsing_failed": "解析失败",
        "export_failed": "导出失败",
        "footer": "所有文件均在本机处理，请仅使用你有权处理的安装包。",
        "unsupported_title": "不支持的文件",
        "choose_dialog_title": "选择 Tesla 安装包",
        "output_dialog_title": "选择输出目录",
        "bundle_filter": "Tesla 安装包",
        "all_files": "所有文件",
        "inventory": "{v} 款车型 · {w} 套轮毂 · {p} 种车漆",
        "vehicle_info": "{codename}   ·   {wheel}   ·   {paints} 种车漆",
        "export_action_multi": "导出 GLB  ({n})",
        "export_summary": "已导出 {n} 个模型",
        "result_info": "{tris} 个三角面 · {m} 种材质 · {tx} 张贴图",
    },
}

ERRORS_ZH = {
    "Bundle file is missing.": "安装包文件不存在。",
    "Unsupported bundle type.": "不支持的安装包类型，请选择 .xapk、.apkm、.apks 或 .apk。",
    "No vehicles found in bundle.": "安装包中未找到可用车型。",
    "No vehicles selected.": "请至少选择一个车型。",
    "Invalid output folder.": "输出目录无效。",
    "Failed to open output folder.": "无法打开输出目录。",
    "No Unreal Engine .pak files found in bundle.": "安装包中未找到 Unreal Engine .pak 文件。",
}

VARIANTS = [
    ("performance", "variant_performance"),
    ("rhd", "variant_rhd"),
    ("seats_7", "variant_seats_7"),
    ("seats_6", "variant_seats_6"),
    ("yoke", "variant_yoke"),
    ("plate_eu", "variant_plate_eu"),
    ("plate_us", "variant_plate_us"),
]


def _file_size(num: int) -> str:
    if num >= 1048576:
        return f"{num / 1048576:.1f} MiB"
    if num >= 1024:
        return f"{num / 1024:.1f} KiB"
    return f"{num} B"


class ExporterApp:
    def __init__(
        self,
        root: tk.Tk,
        initial_bundle: Optional[Path] = None,
        data_dir: Optional[Path] = None,
        cache_root: Optional[Path] = None,
    ) -> None:
        self.root = root
        self.data_dir = Path(data_dir) if data_dir else default_data_dir()
        self.cache_dir = Path(cache_root) if cache_root else self.data_dir / "cache"
        self.data_dir.mkdir(parents=True, exist_ok=True)

        self.language = self._load_language()
        self.bundle_path: Optional[Path] = None
        self.inspected: Optional[InspectedBundle] = None
        self.selected: set[str] = set()
        self.busy = False
        self.phase = "idle"
        self.status_title = "waiting_title"
        self.status_detail: Any = "waiting_detail"
        self.warnings: List[Tuple[str, str]] = []
        self.export_result: Optional[Dict[str, Any]] = None
        self.export_progress: Optional[Tuple[int, int]] = None
        self.show_variants = False
        self._labels: list[tuple[tk.Label, str]] = []
        self._row_vars: Dict[str, tk.BooleanVar] = {}
        self._row_checks: list[tk.Checkbutton] = []
        self._show_results = False
        self._queue: "queue.Queue[Tuple[str, Any]]" = queue.Queue()
        self._paint_value = ""
        self._wheels_value = "default"
        self._paint_map: Dict[str, str] = {}
        self._wheel_map: Dict[str, str] = {}

        self.root.title(APP_NAME)
        self.root.configure(bg=BG)
        self.theme = Theme(root)
        px = self.theme.px
        w = min(px(1140), root.winfo_screenwidth() - px(36))
        h = min(px(800), root.winfo_screenheight() - px(100))
        self.root.geometry(f"{w}x{h}")
        self.root.minsize(min(w, px(920)), min(h, px(590)))
        self._load_artwork()
        self._build_ui()
        self._apply_language()
        self.root.protocol("WM_DELETE_WINDOW", self.root.destroy)
        self.root.after(50, self._poll_queue)

        if initial_bundle is not None:
            self._set_bundle(Path(initial_bundle), auto_parse=True)

    def _load_artwork(self):
        px = self.theme.px
        icon = Path(getattr(sys, "_MEIPASS", ASSETS.parents[1] / "packaging")) / "icon.ico"
        with Image.open(ASSETS / "icon.png") as source:
            self.logo = ImageTk.PhotoImage(source.resize((px(35), px(35)), Image.Resampling.LANCZOS))
            if sys.platform == "win32" and icon.is_file():
                # The small ICO frames have fewer lines and heavier strokes.
                self.root.iconbitmap(default=str(icon))
            else:
                self.root.iconphoto(True, self.logo)
        with Image.open(ASSETS / "vehicle.png") as source:
            self.car = ImageTk.PhotoImage(source.resize((px(378), px(126)), Image.Resampling.LANCZOS))
            self.compact_car = ImageTk.PhotoImage(source.resize((px(231), px(77)), Image.Resampling.LANCZOS))
        with Image.open(ASSETS / "empty.png") as source:
            self.empty_art = ImageTk.PhotoImage(source.resize((px(200), px(140)), Image.Resampling.LANCZOS))
        self.thumbnails = {}
        self.previews = {}
        self._preview_id = None
        self._compact_banner = False
        # Match by catalog ID even if two trims have the same localized label.
        for path in (ASSETS / "vehicles").glob("*.png"):
            with Image.open(path) as source:
                # Palette PNGs must be expanded before antialiasing.
                profile = source.convert("RGBA").crop(PROFILE_BOXES.get(path.stem, DEFAULT_PROFILE_BOX))
            if path.stem in {"model_3", "model_s", "model_x"}:
                # The earlier studio views have floor shadows wider than the
                # viewport. Soften the widget edges to avoid a rectangular seam.
                mask = Image.new("L", profile.size)
                inset = round(profile.width * 0.024)
                mask.paste(255, (inset, 0, profile.width - inset, profile.height - inset))
                mask = mask.filter(ImageFilter.BoxBlur(inset))
                profile.putalpha(ImageChops.multiply(profile.getchannel("A"), mask))
            self.thumbnails[path.stem] = self._profile_image(profile, px(108))
            for compact, width in ((True, 208), (False, 336)):
                self.previews[path.stem, compact] = self._profile_image(profile, px(width))

    @staticmethod
    def _profile_image(profile, width):
        height = round(width * profile.height / profile.width)
        return ImageTk.PhotoImage(profile.resize((width, height), Image.Resampling.LANCZOS))

    def t(self, key: str) -> str:
        return TEXTS.get(self.language, TEXTS["en"]).get(key, TEXTS["en"].get(key, key))

    def fmt(self, key: str, **values: Any) -> str:
        return self.t(key).format(**values)

    def error_text(self, message: str) -> str:
        if self.language != "zh-CN":
            return message
        if message in ERRORS_ZH:
            return ERRORS_ZH[message]
        if message.startswith("No Unreal Engine .pak files found inside"):
            return "安装包中未找到 Unreal Engine .pak 文件。"
        return "处理失败：" + message

    def _load_language(self) -> str:
        settings = self.data_dir / "settings.json"
        try:
            data = json.loads(settings.read_text(encoding="utf-8"))
            if data.get("language") in TEXTS:
                return data["language"]
        except Exception:
            pass
        region = locale.getlocale()[0] or ""
        return "zh-CN" if region.lower().startswith(("zh", "chinese")) else "en"

    def _save_language(self) -> None:
        try:
            settings = self.data_dir / "settings.json"
            settings.write_text(json.dumps({"language": self.language}), encoding="utf-8")
        except Exception:
            pass

    # Layout -----------------------------------------------------------------
    def _text(self, parent, text="", size=14, color=BODY, bold=False, latin=False, **kwargs):
        return tk.Label(parent, text=text, bg=parent["bg"], fg=color, padx=kwargs.pop("padx", 0), pady=0, bd=0,
                        font=self.theme.font(size, bold, latin), **kwargs)

    def _label(self, parent, key, *args, **kwargs):
        label = self._text(parent, self.t(key), *args, **kwargs)
        self._labels.append((label, key))
        return label

    def _heading(self, parent, key, icon):
        self._text(parent, image=self.theme.icon(icon, 22)).pack(side="left", padx=(0, self.theme.px(9)))
        label = self._label(parent, key, 18, INK, True)
        label.pack(side="left")
        return label

    def _check(self, parent, variable, command=None, switch=False):
        icon = self.theme.icon
        off = icon("switch_off", 38, "#b9c3d2") if switch else icon("unchecked", 19, "#adb9cb")
        on = icon("switch_on", 38) if switch else icon("checked", 19)
        return tk.Checkbutton(parent, image=off, selectimage=on, indicatoron=False, variable=variable,
                              command=command, cursor="hand2", bd=0, relief="flat", overrelief="flat",
                              offrelief="flat", padx=0, pady=0, bg=WHITE, activebackground=WHITE,
                              selectcolor=WHITE, highlightbackground=WHITE, highlightcolor=BLUE,
                              highlightthickness=1)

    def _build_ui(self):
        px = self.theme.px
        self._build_header()
        footer = tk.Frame(self.root, bg=BG)
        footer.pack(side="bottom", fill="x", padx=px(34), pady=px(13))
        self._text(footer, image=self.theme.icon("shield", 16, MUTED)).pack(side="left")
        self._label(footer, "footer", 12, MUTED).pack(side="left", padx=px(7))
        self._text(footer, f"v{__version__}", 13, MUTED, latin=True).pack(side="right")

        self.workspace = tk.Frame(self.root, bg=BG)
        self.workspace.pack(fill="both", expand=True, padx=px(32))
        self.workspace.grid_rowconfigure(0, weight=1)
        panels = []
        for col, weight in enumerate((44, 56)):
            self.workspace.grid_columnconfigure(col, weight=weight, uniform="panel")
            card = Surface(self.workspace, self.theme, radius=17, border="#dfe5ef")
            card.grid(row=0, column=col, sticky="nsew", padx=(px(10*col), px(10*(1-col))))
            content = tk.Frame(card, bg=WHITE)
            content.pack(fill="both", expand=True, padx=px(10), pady=px(10))
            panels.append(content)
        self._build_left(panels[0])
        self._build_right(panels[1])
        self.root.bind("<Configure>", self._resize)
        for event in ("<MouseWheel>", "<Button-4>", "<Button-5>"):
            self.root.bind(event, self._wheel)
        self.root.bind("<FocusIn>", self._reveal)

    def _build_header(self):
        ui, px = self.theme, self.theme.px
        bar = tk.Frame(self.root, bg=WHITE, height=px(66))
        bar.pack(fill="x")
        bar.pack_propagate(False)
        self._text(bar, image=self.logo).pack(side="left", padx=(px(34), px(11)))
        self._text(bar, "Tesla Unreal", 19, INK, True, latin=True).pack(side="left")
        self._label(bar, "brand_sub", 17, BODY).pack(side="left", padx=px(7))
        toggle = Surface(bar, ui, radius=9, fill=BG, border=LINE)
        toggle.pack(side="right", padx=(px(23), px(34)))
        self.lang_buttons = {}
        for code, name in (("zh-CN", "中文"), ("en", "EN")):
            btn = Action(toggle, ui, lambda c=code: self._switch_language(c),
                         name, width=49, height=27, size=13, radius=7)
            btn.configure(bg=BG)
            btn.pack(side="left", padx=px(2), pady=px(3))
            self.lang_buttons[code] = btn
        self._label(bar, "runs_locally", 13, BODY).pack(side="right")
        self._text(bar, image=ui.icon("status", 15)).pack(side="right", padx=px(7))
        tk.Frame(self.root, bg=LINE, height=1).pack(fill="x")

        self.banner = tk.Canvas(self.root, bg=BG, height=px(154), highlightthickness=0, bd=0)
        self.banner.pack(fill="x", padx=px(36))
        self.banner.bind("<Configure>", self._banner_art)
        title = tk.Frame(self.banner, bg=BG)
        title.place(relx=0, rely=.5, anchor="w")
        self._label(title, "title", 32, INK, True).pack(anchor="w")
        info = tk.Frame(title, bg=BG)
        info.pack(anchor="w", pady=(px(7), 0))
        self._label(info, "subtitle", 14, MUTED).pack(side="left")
        Action(info, ui, lambda: messagebox.showinfo(APP_NAME, self.t("intro"), parent=self.root),
               icon="info", width=26, height=25).pack(side="left", padx=px(2))

    def _banner_art(self, event):
        b, px = self.banner, self.theme.px
        b.delete("all")
        if event.width < px(765):
            return
        compact = self._compact_banner = event.height < px(130) or event.width < px(920)
        # Construction lines behind the wireframe fade into the workspace.
        cx, cy = event.width - px(197 if compact else 245), event.height // 2
        for i in range(-10, 11):
            for j in range(-2, 3):
                x, y = cx + i*px(26), cy + j*px(26)
                shade = "#cfdbed" if abs(i) + abs(j) < 10 else "#e1e8f2"
                r = px(2) if i % 4 == 0 and j % 2 == 0 else 1
                b.create_line(x-r, y, x+r+1, y, fill=shade)
                b.create_line(x, y-r, x, y+r+1, fill=shade)
        b.create_image(cx, cy, tags="vehicle")
        self._show_vehicle(self._preview_id)

    def _show_vehicle(self, vehicle_id=None):
        self._preview_id = vehicle_id
        default = self.compact_car if self._compact_banner else self.car
        image = self.previews.get((vehicle_id, self._compact_banner), default)
        self.banner.itemconfigure("vehicle", image=image)

    def _resize(self, event):
        if event.widget is self.root:
            px = self.theme.px
            height = px(154 if event.height >= px(767) else 96)
            if int(self.banner["height"]) != height:
                self.banner.configure(height=height)

    def _wheel(self, event):
        if isinstance(event.widget, ttk.Combobox):
            return
        for panel in (self.settings_panel, self.models_panel):
            if str(event.widget).startswith(str(panel) + "."):
                panel.scroll(event)

    def _reveal(self, event):
        for panel in (self.settings_panel, self.models_panel):
            if str(event.widget).startswith(str(panel.body) + "."):
                panel.reveal(event.widget)

    def _build_left(self, card):
        ui, px = self.theme, self.theme.px
        self.settings_panel = ScrollPanel(card, ui)
        self.settings_panel.pack(fill="both", expand=True)
        inner = tk.Frame(self.settings_panel.body, bg=WHITE)
        inner.pack(fill="x", padx=px(14), pady=px(8))
        head = tk.Frame(inner, bg=WHITE)
        head.pack(fill="x")
        self._heading(head, "source_files", "package")
        self.clear_btn = Action(head, ui, self.reset, size=13, height=27)

        self.file_box = Surface(inner, ui, radius=11, fill="#f6f9ff", border="#dce6fa")
        self.file_box.pack(fill="x", pady=(px(14), px(11)))
        file_row = tk.Frame(self.file_box, bg=self.file_box.fill)
        file_row.pack(fill="x", padx=px(14), pady=px(15))
        self.file_icon = self._text(file_row)
        self.file_icon.pack(side="left", padx=(0, px(12)))
        self.file_btn = Action(file_row, ui, self._choose_bundle, width=76, height=34, size=13)
        self.file_btn.pack(side="right", padx=(px(5), 0))
        file_info = tk.Frame(file_row, bg=file_row["bg"])
        file_info.pack(fill="x", expand=True)
        self.file_title = self._text(file_info, size=14, color=INK, bold=True, anchor="w")
        self.file_title.pack(fill="x")
        self.file_sub = self._text(file_info, size=12, color=MUTED, anchor="w", latin=True)
        self.file_sub.pack(fill="x", pady=(px(3), 0))
        file_info.bind("<Configure>", lambda e: self._fit_file(e.width))
        self.file_targets = [self.file_box, file_row, file_info, self.file_icon, self.file_title, self.file_sub]
        for widget in self.file_targets:
            widget.bind("<Button-1>", lambda e: self._choose_bundle())

        actions = tk.Frame(inner, bg=WHITE)
        actions.pack(fill="x")
        self.start_btn = Action(actions, ui, self.start_parse, icon="scan", height=39, bold=True)
        self.inventory = Surface(actions, ui, fill=PALE, border=None)
        self.retry_btn = Action(self.inventory, ui, self.start_parse, style="link", height=31, size=12)
        self.retry_btn.configure(bg=PALE)
        self.retry_btn.pack(side="right", padx=px(6), pady=px(4))
        self.stats = self._text(self.inventory, size=12, color=BODY, compound="left",
                                image=ui.icon("success", 16, BLUE))
        self.stats.configure(bg=PALE)
        self.stats.pack(side="left", padx=(px(10), 0))
        tk.Frame(inner, height=1, bg=LINE).pack(fill="x", pady=px(19))
        heading = tk.Frame(inner, bg=WHITE)
        heading.pack(fill="x")
        self._heading(heading, "settings", "sliders")
        self._label(inner, "output_folder", 13).pack(anchor="w", pady=(px(16), px(6)))
        out = Surface(inner, ui, radius=9)
        out.pack(fill="x")
        self.outdir_var = tk.StringVar(value=str(default_output_dir()))
        self.browse_out_btn = Action(out, ui, self._choose_output_dir, icon="folder", width=35, height=32)
        self.browse_out_btn.pack(side="right", padx=px(4), pady=px(4))
        self.outdir_entry = tk.Entry(out, textvariable=self.outdir_var, font=ui.font(14), fg=INK, bg=WHITE,
                                     relief="flat", bd=0, highlightthickness=0, insertbackground=BLUE)
        self.outdir_entry.pack(side="left", fill="x", expand=True, padx=(px(12), 0))
        out.focus_outline(self.outdir_entry)

        pair = tk.Frame(inner, bg=WHITE)
        pair.pack(fill="x", pady=(px(14), px(17)))
        combos = []
        for col, (label, select) in enumerate((("paint", self._on_paint_selected),
                                               ("wheels", self._on_wheel_selected))):
            pair.grid_columnconfigure(col, weight=1, uniform="opt")
            group = tk.Frame(pair, bg=WHITE)
            group.grid(row=0, column=col, sticky="ew", padx=(px(7*col), px(7*(1-col))))
            self._label(group, label, 13).pack(anchor="w", pady=(0, px(6)))
            field = Surface(group, ui, radius=9)
            field.pack(fill="x")
            field.configure(height=px(40))
            combo = ttk.Combobox(field, state="readonly", style="Picker.TCombobox",
                                 font=ui.font(14), height=12, width=1, cursor="hand2")
            combo.place(x=px(12), relwidth=1, width=-px(23), rely=.5, anchor="w")
            field.focus_outline(combo)
            combo.bind("<<ComboboxSelected>>", select)
            field.bind("<Button-1>", lambda e, c=combo: c.event_generate("<Button-1>"))
            combos.append(combo)
        self.paint_combo, self.wheels_combo = combos
        rig = tk.Frame(inner, bg=WHITE)
        rig.pack(fill="x")
        self.rig_var = tk.BooleanVar(value=True)
        self.rig_check = self._check(rig, self.rig_var, switch=True)
        self.rig_check.pack(side="right")
        rig_label = self._label(rig, "include_rig", cursor="hand2")
        rig_label.pack(side="left")
        rig_label.bind("<Button-1>", lambda e: self.rig_check.invoke())
        tk.Frame(inner, height=1, bg=LINE).pack(fill="x", pady=(px(16), px(9)))
        trim = tk.Frame(inner, bg=WHITE)
        trim.pack(fill="x")
        self.variants_toggle = Action(trim, ui, self._toggle_variants, width=32, height=30)
        self.variants_toggle.pack(side="right")
        trim_label = self._label(trim, "trim_options", cursor="hand2", anchor="w")
        trim_label.pack(side="left", expand=True, fill="both")
        trim_label.bind("<Button-1>", lambda e: self.variants_toggle.invoke())

        self.variants_frame = tk.Frame(inner, bg=WHITE)
        self.variant_vars = {}
        self.variant_checks = []
        for idx, (value, key) in enumerate(VARIANTS):
            var = self.variant_vars[value] = tk.BooleanVar(value=False)
            group = tk.Frame(self.variants_frame, bg=WHITE)
            self.variants_frame.grid_columnconfigure(idx % 2, weight=1, uniform="trim")
            group.grid(row=idx // 2, column=idx % 2, sticky="w", pady=px(4))
            check = self._check(group, var)
            check.pack(side="left")
            label = self._label(group, key, 13, cursor="hand2")
            label.pack(side="left", padx=px(6))
            label.bind("<Button-1>", lambda e, c=check: c.invoke())
            self.variant_checks.append(check)

    def _fit_file(self, width):
        name = self.bundle_path.name if self.bundle_path else self.t("choose_bundle_title")
        font = self.theme.font(14, True)
        if width > 1 and font.measure(name) > width:
            end = name[-8:] if self.bundle_path else ""
            prefix = name[:-8] if end else name
            while prefix and font.measure(prefix + "…" + end) > width:
                prefix = prefix[:-1]
            name = prefix + "…" + end
        self.file_title.configure(text=name)

    def _draw_dropzone(self):
        path = self.bundle_path
        self.file_icon.configure(image=self.theme.icon("file" if path else "upload", 26))
        self._fit_file(self.file_title.winfo_width())
        detail = self.t("formats")
        if path:
            try:
                detail = _file_size(path.stat().st_size)
            except OSError:
                detail = path.suffix.upper()
            if self.inspected and self.inspected.app and self.inspected.app.get("version"):
                detail += "   ·   Tesla " + self.inspected.app["version"]
        self.file_sub.configure(text=detail)
        self.file_btn.set(self.t("change_bundle" if path else "browse_files"),
                          style="outline" if path else "primary", enabled=not self.busy)
        for widget in self.file_targets:
            widget.configure(cursor="arrow" if self.busy else "hand2")

    def _build_right(self, card):
        ui, px = self.theme, self.theme.px
        head = tk.Frame(card, bg=WHITE)
        head.pack(fill="x", padx=px(14), pady=(px(8), px(14)))
        self.models_title = self._heading(head, "export_files", "car")
        self.count_label = self._text(head, size=13, color=BLUE, bold=True, latin=True)
        self.count_label.pack(side="left", padx=px(9))
        self.all_var = tk.BooleanVar(value=False)
        self.select = tk.Frame(head, bg=WHITE)
        self.all_check = self._check(self.select, self.all_var, self._toggle_all)
        self.all_check.pack(side="right")
        label = self._label(self.select, "select_all", 13, cursor="hand2")
        label.pack(side="right", padx=px(8))
        label.bind("<Button-1>", lambda e: self.all_check.invoke())
        self.back = Action(head, ui, self._toggle_results, icon="back", style="link", height=28, size=13)
        tk.Frame(card, bg=LINE, height=1).pack(fill="x", padx=px(14))

        foot = tk.Frame(card, bg=WHITE)
        foot.pack(side="bottom", fill="x", padx=px(14), pady=(px(16), px(12)))
        self.save_btn = Action(foot, ui, self._primary_action, icon="download", style="primary",
                               width=190, height=44, size=15, bold=True, radius=10)
        self.save_btn.pack(side="right")
        self.summary = self._text(foot, color=MUTED, size=14)
        self.summary.pack(side="left")
        self.results_link = Action(foot, ui, self._toggle_results, style="link", size=13, height=30)
        line = tk.Frame(card, bg=LINE, height=px(2))
        line.pack(side="bottom", fill="x", padx=px(14))
        self.progress = tk.Frame(line, bg=BLUE)
        self.models_panel = ScrollPanel(card, ui)
        self.empty = tk.Frame(card, bg=WHITE)
        group = tk.Frame(self.empty, bg=WHITE)
        group.place(relx=.5, rely=.47, anchor="center", relwidth=.93)
        self.empty_image = self._text(group, image=self.empty_art)
        self.empty_image.pack()
        self.state_label = self._text(group, size=17, color=INK, bold=True)
        self.state_label.pack(pady=(px(9), px(6)))
        self.status_label = self._text(group, size=13, color=MUTED, wraplength=px(385))
        self.status_label.pack()

    def _toggle_variants(self):
        self.show_variants = not self.show_variants
        self.variants_toggle.set(icon="up" if self.show_variants else "down")
        if self.show_variants:
            self.variants_frame.pack(fill="x", pady=(self.theme.px(8), 0))
            self.root.update_idletasks()
            self.settings_panel.canvas.yview_moveto(1)
        else:
            self.variants_frame.pack_forget()
            self.settings_panel.canvas.yview_moveto(0)

    def _switch_language(self, code: str) -> None:
        if code == self.language:
            return
        self.language = code
        self._save_language()
        self._apply_language()

    def _apply_language(self):
        for label, key in self._labels:
            label.configure(text=self.t(key))
        for code, button in self.lang_buttons.items():
            button.set(style="active" if code == self.language else "plain")
        self.variants_toggle.set(icon="up" if self.show_variants else "down")
        self._render_right()

    def _populate_combos(self) -> None:
        paints = self.inspected.paints if self.inspected else []
        self._paint_map = {self.t("factory_default"): ""}
        for name in paints:
            self._paint_map[name] = name
        self.paint_combo.configure(values=list(self._paint_map.keys()))
        selected_label = next(
            (label for label, value in self._paint_map.items() if value == self._paint_value),
            self.t("factory_default"),
        )
        self.paint_combo.set(selected_label)

        wheels = self.inspected.wheels if self.inspected else []
        self._wheel_map = {
            self.t("default_wheels"): "default",
            self.t("no_wheels"): "none",
        }
        for wheel in wheels:
            label = f"{wheel.name} · {wheel.family}"
            if label in self._wheel_map:
                label = f"{label} · {wheel.id}"
            self._wheel_map[label] = wheel.id
        self.wheels_combo.configure(values=list(self._wheel_map.keys()))
        selected_wheel_label = next(
            (label for label, value in self._wheel_map.items() if value == self._wheels_value),
            self.t("default_wheels"),
        )
        self.wheels_combo.set(selected_wheel_label)

    def _on_paint_selected(self, _event: Any = None) -> None:
        self._paint_value = self._paint_map.get(self.paint_combo.get(), "")

    def _on_wheel_selected(self, _event: Any = None) -> None:
        self._wheels_value = self._wheel_map.get(self.wheels_combo.get(), "default")

    def _selected_paint(self) -> str:
        return self._paint_map.get(self.paint_combo.get(), "")

    def _selected_wheel(self) -> str:
        return self._wheel_map.get(self.wheels_combo.get(), "default")

    def _choose_output_dir(self) -> None:
        if self.busy:
            return
        current = Path(self.outdir_var.get().strip() or str(default_output_dir())).expanduser()
        initial = str(current if current.exists() else Path.home())
        chosen = filedialog.askdirectory(title=self.t("output_dialog_title"), initialdir=initial)
        if chosen:
            self.outdir_var.set(chosen)

    def _render_right(self):
        self._show_vehicle()
        self._populate_combos()
        self._draw_dropzone()
        if not self.inspected or not (self.export_result or self.warnings):
            self._show_results = False
        self.select.pack_forget()
        self.back.pack_forget()
        self.models_title.configure(text=self.t("results" if self._show_results else "export_files"))
        self.count_label.configure(text="")
        self._row_checks.clear()
        self._row_vars.clear()
        for child in self.models_panel.body.winfo_children():
            child.destroy()
        if self.inspected is None:
            self.models_panel.pack_forget()
            self.empty.pack(fill="both", expand=True)
            error = isinstance(self.status_detail, dict)
            self.state_label.configure(text=self.t(self.status_title), fg=RED if error else INK)
            detail = self.error_text(self.status_detail["error"]) if error else self.t(self.status_detail)
            self.status_label.configure(text=detail)
            self.empty_image.configure(image=self.theme.icon("error", 52, RED) if error else self.empty_art)
        else:
            self.empty.pack_forget()
            self.models_panel.pack(fill="both", expand=True)
            if self._show_results:
                self.back.set(self.t("back"))
                self.back.pack(side="right")
                self._render_result()
            else:
                self.count_label.configure(text=str(len(self.inspected.vehicles)))
                self.select.pack(side="right")
                self._render_rows()
            self.models_panel.canvas.yview_moveto(0)
        self._update_all_state()
        self._update_actions()

    def _render_rows(self):
        px = self.theme.px
        body = self.models_panel.body
        for v in self.inspected.vehicles:
            row = tk.Frame(body, bg=WHITE, height=px(65), cursor="arrow" if self.busy else "hand2")
            row.pack(fill="x", padx=px(5))
            row.pack_propagate(False)
            var = self._row_vars[v.id] = tk.BooleanVar(value=v.id in self.selected)
            check = self._check(row, var, lambda vid=v.id: self._on_row_toggle(vid))
            check.pack(side="right", padx=px(9))
            self._row_checks.append(check)
            thumb = self.thumbnails.get(v.id, self.theme.icon("car", 32, MUTED))
            image = self._text(row, image=thumb, width=px(108))
            image.pack(side="left", padx=(px(2), px(9)))
            info = tk.Frame(row, bg=WHITE)
            info.pack(side="left", fill="x", expand=True)
            title = self._text(info, v.display_name, 15, INK, True, latin=True, anchor="w")
            title.pack(fill="x")
            key = "vehicle_info_one" if self.language == "en" and len(v.paints) == 1 else "vehicle_info"
            detail = self.fmt(key, codename=v.codename, wheel=v.default_wheel, paints=len(v.paints))
            subtitle = self._text(info, detail, 12, MUTED, anchor="w")
            subtitle.pack(fill="x", pady=(px(3), 0))
            if not self.busy:
                for target in (row, image, info, title, subtitle):
                    target.bind("<Button-1>", lambda e, vid=v.id: self._toggle_vehicle(vid))
                row.bind("<Enter>", lambda e, r=row, vid=v.id: self._hover_row(r, "#f4f8ff", vid))
                row.bind("<Leave>", lambda e, r=row: self._hover_row(r, WHITE))
            tk.Frame(body, bg=LINE, height=1).pack(fill="x", padx=px(14))

    def _hover_row(self, row, color, vehicle_id=None):
        self._show_vehicle(vehicle_id)
        row.configure(bg=color)
        for widget in row.winfo_children():
            widget.configure(bg=color)
            if isinstance(widget, tk.Checkbutton):
                widget.configure(activebackground=color, selectcolor=color, highlightbackground=color)
            for child in widget.winfo_children():
                child.configure(bg=color)

    def _toggle_results(self):
        self._show_results = not self._show_results
        self._render_right()

    def _render_result(self):
        body, px = self.models_panel.body, self.theme.px
        for name, error in self.warnings:
            text = (name + "  ·  " if name else "") + self.error_text(error)
            self._text(body, text, 14, RED, wraplength=px(391), justify="left").pack(
                anchor="w", padx=px(14), pady=px(12))
        for item in (self.export_result or {}).get("results", []):
            block = tk.Frame(body, bg=WHITE)
            block.pack(fill="x", padx=px(14), pady=px(13))
            self._text(block, item["display_name"], 15, INK, True, latin=True,
                       image=self.theme.icon("success", 17, GREEN), compound="left", padx=px(6)).pack(anchor="w")
            path = self._text(block, item["glb_path"], 13, BODY, justify="left", wraplength=px(385))
            path.pack(anchor="w", pady=px(4))
            block.bind("<Configure>", lambda e, p=path: p.configure(wraplength=max(1, e.width-2)))
            details = self.fmt("result_info", tris=f"{item['total_triangles']:,}",
                               m=item["materials"], tx=item["textures"])
            self._text(block, details + "  ·  " + _file_size(item["glb_bytes"]), 12, MUTED).pack(anchor="w")
            tk.Frame(body, bg=LINE, height=1).pack(fill="x", padx=px(14))

    def _primary_action(self):
        if self._show_results:
            if self.export_result and self.export_result.get("results"):
                self._open_output_folder()
            else:
                self._toggle_results()
        else:
            self.start_export()

    def _update_all_state(self):
        total = len(self.inspected.vehicles) if self.inspected else 0
        n = len(self.selected)
        self.all_var.set(total > 0 and n == total)
        for vid, var in self._row_vars.items():
            var.set(vid in self.selected)
        self.all_check.configure(image=self.theme.icon("partial", 19) if 0 < n < total else
                                 self.theme.icon("unchecked", 19, "#adb9cb"))

    def _update_actions(self):
        state = "disabled" if self.busy else "normal"
        for widget in (self.outdir_entry, self.rig_check, self.all_check, *self._row_checks, *self.variant_checks):
            widget.configure(state=state)
        for combo in (self.paint_combo, self.wheels_combo):
            combo.configure(state="disabled" if self.busy else "readonly")
        self.browse_out_btn.set(enabled=not self.busy)
        self.variants_toggle.set(enabled=not self.busy)
        if self.bundle_path:
            self.clear_btn.set(self.t("clear"), enabled=not self.busy)
            self.clear_btn.pack(side="right")
        else:
            self.clear_btn.pack_forget()
        if self.inspected:
            data = self.inspected
            stats = self.fmt("inventory", v=len(data.vehicles), w=len(data.wheels), p=len(data.paints))
            self.start_btn.pack_forget()
            self.inventory.pack(fill="x")
            self.stats.configure(text="  " + stats)
            self.retry_btn.set(self.t("reparse"), enabled=not self.busy)
        else:
            self.inventory.pack_forget()
            self.start_btn.pack(fill="x")
            self.start_btn.set(self.t("parsing" if self.busy else "start_parsing"), "scan",
                               style="primary", enabled=bool(self.bundle_path) and not self.busy)

        n = len(self.selected)
        total = len(self.inspected.vehicles) if self.inspected else 0
        self.summary.configure(text=self.fmt("selected", n=n, total=total), fg=MUTED)
        self.progress.place_forget()
        self.results_link.pack_forget()
        if self._show_results:
            count = len((self.export_result or {}).get("results", []))
            if count:
                key = "export_one" if self.language == "en" and count == 1 else "export_summary"
                self.summary.configure(text=self.fmt(key, n=count), fg=GREEN)
                self.save_btn.set(self.t("open_output_folder"), "folder", enabled=True)
            else:
                self.summary.configure(text=self.t("export_failed"), fg=RED)
                self.save_btn.set(self.t("back"), "back", enabled=True)
        elif self.busy and self.phase == "exporting":
            done, count = self.export_progress or (0, n)
            self.progress.place(x=0, y=0, relheight=1, relwidth=done / max(count, 1))
            self.save_btn.set(f"{self.t('exporting')}  {done} / {count}", icon="", enabled=False)
        else:
            if self.export_result or self.warnings:
                self.results_link.set(self.t("view_results"))
                self.results_link.pack(side="left", padx=self.theme.px(9))
            action = self.fmt("export_action_multi", n=n) if n > 1 else self.t("export_glb")
            self.save_btn.set(action, "download", enabled=bool(n and self.inspected and not self.busy))

    def _toggle_vehicle(self, vid: str) -> None:
        if self.busy:
            return
        if vid in self.selected:
            self.selected.discard(vid)
        else:
            self.selected.add(vid)
        self._update_all_state()
        self._update_actions()

    def _on_row_toggle(self, vid: str) -> None:
        var = self._row_vars.get(vid)
        if self.busy or var is None:
            return
        if var.get():
            self.selected.add(vid)
        else:
            self.selected.discard(vid)
        self._update_all_state()
        self._update_actions()

    def _toggle_all(self) -> None:
        if self.busy or self.inspected is None:
            return
        if self.all_var.get():
            self.selected = {v.id for v in self.inspected.vehicles}
        else:
            self.selected.clear()
        self._update_all_state()
        self._update_actions()

    # ------------------------------------------------------------------ actions
    def _set_bundle(self, path: Path, auto_parse: bool = False) -> None:
        try:
            target = validate_bundle_path(path)
        except UserError as exc:
            self.reset()
            self.status_title = "unsupported_title"
            self.status_detail = {"error": str(exc)}
            self._render_right()
            return
        self.bundle_path = target
        self.inspected = None
        self.selected.clear()
        self.export_result = None
        self.warnings = []
        self._paint_value = ""
        self._wheels_value = "default"
        self.status_title = "ready_to_parse_title"
        self.status_detail = "ready_to_parse_detail"
        self._render_right()
        if auto_parse:
            self.start_parse()

    def _choose_bundle(self) -> None:
        if self.busy:
            return
        path = filedialog.askopenfilename(
            title=self.t("choose_dialog_title"),
            filetypes=[
                (self.t("bundle_filter"), "*.xapk *.apkm *.apks *.apk"),
                (self.t("all_files"), "*.*"),
            ],
        )
        if path:
            self._set_bundle(Path(path))

    def reset(self) -> None:
        if self.busy:
            return
        self.bundle_path = None
        self.inspected = None
        self.selected.clear()
        self.export_result = None
        self.warnings = []
        self._paint_value = ""
        self._wheels_value = "default"
        self.status_title = "waiting_title"
        self.status_detail = "waiting_detail"
        self._render_right()

    def start_parse(self) -> None:
        if self.busy or self.bundle_path is None:
            return
        path = self.bundle_path
        self.inspected = None
        self.selected.clear()
        self.export_result = None
        self.warnings = []
        self.busy = True
        self.phase = "parsing"
        self.status_title = "extracting_title"
        self.status_detail = "extracting_detail"
        self._render_right()

        def work() -> None:
            try:
                inspected = inspect_bundle(path, self.cache_dir)
            except Exception as exc:
                self._queue.put(("parse_error", str(exc)))
            else:
                self._queue.put(("parsed", inspected))

        threading.Thread(target=work, daemon=True).start()

    def _on_parsed(self, inspected: InspectedBundle) -> None:
        self.busy = False
        self.phase = "parsed"
        self.inspected = inspected
        self.selected = {v.id for v in inspected.vehicles}
        self._paint_value = ""
        self._wheels_value = "default"
        self._render_right()

    def _on_parse_error(self, message: str) -> None:
        self.busy = False
        self.phase = "idle"
        self.inspected = None
        self.selected.clear()
        self.status_title = "parsing_failed"
        self.status_detail = {"error": message}
        self._render_right()

    def start_export(self) -> None:
        if self.busy or self.inspected is None or not self.selected:
            return
        inspected = self.inspected
        vehicle_ids = [v.id for v in inspected.vehicles if v.id in self.selected]
        output_dir_value = self.outdir_var.get().strip()
        paint = self._selected_paint()
        wheels = self._selected_wheel()
        include_rig = bool(self.rig_var.get())
        variants = [value for value, var in self.variant_vars.items() if var.get()]

        self.busy = True
        self.phase = "exporting"
        self.export_result = None
        self.export_progress = None
        self.warnings = []
        self._render_right()

        def work() -> None:
            def on_progress(done: int, total: int, vehicle: VehicleEntry) -> None:
                self._queue.put(("export_progress", (done, total, vehicle.display_name)))
            try:
                result = export_models(
                    inspected, vehicle_ids, output_dir_value, paint, wheels,
                    include_rig, variants, progress=on_progress,
                )
            except Exception as exc:
                self._queue.put(("export_error", str(exc)))
            else:
                self._queue.put(("exported", result))

        threading.Thread(target=work, daemon=True).start()

    def _on_export_progress(self, payload: Tuple[int, int, str]) -> None:
        done, total, _name = payload
        self.export_progress = (done, total)
        self._update_actions()

    def _on_exported(self, result: Dict[str, Any]) -> None:
        self.busy = False
        self.phase = "parsed"
        self.export_progress = None
        self.export_result = result
        self.outdir_var.set(result["output_dir"])
        self.warnings = [(item["vehicle_id"], item["error"]) for item in result.get("errors", [])]
        self._show_results = True
        self._render_right()

    def _on_export_error(self, message: str) -> None:
        self.busy = False
        self.phase = "parsed"
        self.export_progress = None
        self.warnings = [("", message)]
        self._show_results = True
        self._render_right()

    def _open_output_folder(self) -> None:
        if not self.export_result:
            return
        path = Path(self.export_result["output_dir"])
        if not path.is_dir():
            self.warnings = [("", "Invalid output folder.")]
            self._render_right()
            return
        try:
            if sys.platform == "win32":
                os.startfile(str(path))  # type: ignore[attr-defined]
            elif sys.platform == "darwin":
                subprocess.Popen(["open", str(path)])
            else:
                subprocess.Popen(["xdg-open", str(path)])
        except Exception:
            self.warnings = [("", "Failed to open output folder.")]
            self._render_right()

    # ------------------------------------------------------------------ queue polling
    def _poll_queue(self) -> None:
        try:
            while True:
                kind, payload = self._queue.get_nowait()
                if kind == "parsed":
                    self._on_parsed(payload)
                elif kind == "parse_error":
                    self._on_parse_error(payload)
                elif kind == "export_progress":
                    self._on_export_progress(payload)
                elif kind == "exported":
                    self._on_exported(payload)
                elif kind == "export_error":
                    self._on_export_error(payload)
        except queue.Empty:
            pass
        try:
            self.root.after(50, self._poll_queue)
        except tk.TclError:
            pass


def _enable_scaling():
    if sys.platform == "win32":
        import ctypes
        ctypes.windll.user32.SetProcessDPIAware()


def main(argv: Optional[List[str]] = None) -> int:
    args = list(sys.argv[1:] if argv is None else argv)
    if args and args[0] in ("-h", "--help"):
        print("Usage: tesla-unreal-export gui [bundle]")
        return 0
    bundle = Path(args[0]) if args else None
    _enable_scaling()
    try:
        root = tk.Tk()
    except tk.TclError as exc:
        message = f"Could not start the graphical interface: {exc}"
        if sys.platform == "win32" and getattr(sys, "frozen", False):
            try:
                import ctypes

                ctypes.windll.user32.MessageBoxW(None, message, APP_NAME, 0x10)
                return 1
            except Exception:
                pass
        print(message, file=sys.stderr)
        return 1
    try:
        ExporterApp(root, initial_bundle=bundle)
    except Exception as exc:
        try:
            root.destroy()
        except tk.TclError:
            pass
        messagebox.showerror(APP_NAME, f"Could not initialize the application: {exc}")
        return 1
    root.mainloop()
    return 0
