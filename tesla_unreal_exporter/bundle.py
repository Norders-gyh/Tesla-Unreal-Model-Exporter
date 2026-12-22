"""Android bundle (.xapk / .apkm / .apks / .apk) unpacker and workspace cache."""

from __future__ import annotations

import hashlib
import shutil
import zipfile
from dataclasses import dataclass
from pathlib import Path
from typing import List, Optional

from .unreal.aes import extract_aes_key_from_libunreal, verify_key_against_pak
from .unreal.binary import Arm64Elf
from .unreal.pak import PakVFS
from .unreal.reflection import ReflectionSchema


@dataclass
class ExtractedBundle:
    cache_dir: Path
    lib_unreal: Path
    pak_paths: List[Path]
    aes_key: bytes
    schema: ReflectionSchema
    vfs: PakVFS


def _bundle_fingerprint(path: Path) -> str:
    st = path.stat()
    h = hashlib.sha256()
    h.update(f"{path.name}:{st.st_size}:{int(st.st_mtime)}".encode("utf-8"))
    return h.hexdigest()[:16]


def _extract_bundle(bundle_path: Path, cache_dir: Path) -> tuple[Path, List[Path]]:
    """Copy ``libUnreal.so`` and every ``.pak`` payload out of an Android bundle."""
    lib_out = cache_dir / "libUnreal.so"
    paks_dir = cache_dir / "paks"
    paks_dir.mkdir(parents=True, exist_ok=True)

    def copy_pak(zf: zipfile.ZipFile, name: str) -> None:
        dst = paks_dir / Path(name).name
        if not dst.exists():
            with zf.open(name) as src, open(dst, "wb") as out:
                shutil.copyfileobj(src, out)

    def scan_apk(zf: zipfile.ZipFile) -> None:
        for name in zf.namelist():
            low = name.lower()
            if low.endswith("lib/arm64-v8a/libunreal.so") and not lib_out.exists():
                with zf.open(name) as src, open(lib_out, "wb") as out:
                    shutil.copyfileobj(src, out)
            elif low.endswith("main.obb.png") or low.endswith(".obb"):
                obb_tmp = cache_dir / "main.obb.tmp"
                with zf.open(name) as src, open(obb_tmp, "wb") as out:
                    shutil.copyfileobj(src, out)
                try:
                    with zipfile.ZipFile(obb_tmp, "r") as obb:
                        for oname in obb.namelist():
                            if oname.lower().endswith(".pak"):
                                copy_pak(obb, oname)
                finally:
                    obb_tmp.unlink(missing_ok=True)
            elif low.endswith(".pak"):
                copy_pak(zf, name)

    with zipfile.ZipFile(bundle_path, "r") as outer:
        inner_apks = [name for name in outer.namelist() if name.lower().endswith(".apk")]
        if not inner_apks:
            scan_apk(outer)
        else:
            for apk_name in inner_apks:
                low = apk_name.lower()
                if not any(key in low for key in ("obb", "arm64", "base", "tesla", "asset")):
                    continue
                try:
                    with outer.open(apk_name) as apk_file:
                        with zipfile.ZipFile(apk_file) as apk_zip:
                            scan_apk(apk_zip)
                except zipfile.BadZipFile:
                    continue

    pak_paths = sorted(paks_dir.glob("*.pak"))
    if not pak_paths:
        raise FileNotFoundError(
            f"No Unreal Engine .pak files found inside {bundle_path}. "
            "Are you sure this is an Unreal-based Tesla app (4.63.5+)?"
        )
    if not lib_out.exists():
        raise FileNotFoundError(
            f"Could not find lib/arm64-v8a/libUnreal.so inside {bundle_path}."
        )
    return lib_out, pak_paths


def open_bundle(
    source: Path,
    cache_root: Optional[Path] = None,
    aes_key_hex: Optional[str] = None,
) -> ExtractedBundle:
    """Open a Tesla Android bundle or an already-extracted directory.

    Caches ``libUnreal.so``, ``.pak`` files, the recovered AES key, and the
    UE 5.6 reflection schema under ``cache_root`` so repeat runs are fast.
    """
    source = Path(source).resolve()
    if not source.exists():
        raise FileNotFoundError(f"Source path not found: {source}")

    if source.is_dir():
        cache_dir = source
        lib_candidates = list(source.rglob("libUnreal.so"))
        pak_paths = sorted(source.rglob("*.pak"))
        if not pak_paths:
            raise FileNotFoundError(f"No .pak files found in directory {source}")
        if not lib_candidates:
            raise FileNotFoundError(f"No libUnreal.so found in directory {source}")
        lib_unreal = lib_candidates[0]
    else:
        if cache_root is None:
            cache_root = Path.home() / ".cache" / "tesla-unreal-model-exporter"
        cache_dir = Path(cache_root) / _bundle_fingerprint(source)
        cache_dir.mkdir(parents=True, exist_ok=True)
        paks_dir = cache_dir / "paks"
        lib_unreal = cache_dir / "libUnreal.so"
        if not lib_unreal.exists() or not list(paks_dir.glob("*.pak")):
            lib_unreal, pak_paths = _extract_bundle(source, cache_dir)
        else:
            pak_paths = sorted(paks_dir.glob("*.pak"))

    # Pick a small pak for fast SHA-1 verification
    verify_pak = min(pak_paths, key=lambda p: p.stat().st_size)

    key_cache = cache_dir / "aes_key.txt"
    schema_cache = cache_dir / "reflection_schema.json"

    aes_key: Optional[bytes] = None
    if aes_key_hex:
        cleaned = aes_key_hex.strip().removeprefix("0x").removeprefix("0X")
        aes_key = bytes.fromhex(cleaned)
    elif key_cache.exists():
        cached_key = bytes.fromhex(key_cache.read_text(encoding="utf-8").strip())
        if verify_key_against_pak(cached_key, verify_pak):
            aes_key = cached_key

    schema: Optional[ReflectionSchema] = None
    if schema_cache.exists():
        try:
            schema = ReflectionSchema.load_cache(schema_cache)
        except Exception:
            schema = None

    if aes_key is None or schema is None:
        elf = Arm64Elf(lib_unreal.read_bytes())
        if aes_key is None:
            aes_key = extract_aes_key_from_libunreal(elf, verify_pak=verify_pak)
            key_cache.write_text(aes_key.hex(), encoding="utf-8")
        if schema is None:
            schema = ReflectionSchema.from_libunreal(elf)
            schema.save_cache(schema_cache)

    vfs = PakVFS(pak_paths, aes_key=aes_key)
    return ExtractedBundle(
        cache_dir=cache_dir,
        lib_unreal=lib_unreal,
        pak_paths=pak_paths,
        aes_key=aes_key,
        schema=schema,
        vfs=vfs,
    )
