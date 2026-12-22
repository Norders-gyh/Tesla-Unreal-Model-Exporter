"""UE 5.6 Texture2D parser and mobile/desktop GPU pixel format decoder (ASTC/ETC2/BC/RGBA -> PNG)."""

from __future__ import annotations

import re
from dataclasses import dataclass
from typing import Tuple

import numpy as np
import texture2ddecoder
from PIL import Image

from .binary import BinaryReader
from .package import UAssetPackage


@dataclass
class DecodedTexture:
    name: str
    width: int
    height: int
    pixel_format: str
    srgb: bool
    image: Image.Image


_ASTC_RE = re.compile(r"PF_ASTC_(\d+)x(\d+)")


def _expected_mip_bytes(width: int, height: int, fmt: str) -> int | None:
    """Compute exact compressed/uncompressed byte size for a single 2D mip level."""
    m = _ASTC_RE.match(fmt)
    if m:
        bw, bh = int(m.group(1)), int(m.group(2))
        return ((width + bw - 1) // bw) * ((height + bh - 1) // bh) * 16
    if fmt in ("PF_ETC2_RGB", "PF_ETC2_R11_EAC", "PF_DXT1", "PF_BC4"):
        return ((width + 3) // 4) * ((height + 3) // 4) * 8
    if fmt in ("PF_ETC2_RGBA", "PF_ETC2_RG11_EAC", "PF_DXT5", "PF_BC5", "PF_BC7"):
        return ((width + 3) // 4) * ((height + 3) // 4) * 16
    if fmt in ("PF_B8G8R8A8", "PF_R8G8B8A8"):
        return width * height * 4
    if fmt == "PF_G8":
        return width * height
    if fmt == "PF_FloatRGBA":
        return width * height * 8
    return None


def _fit_mip_dimensions(width: int, height: int, fmt: str, raw_len: int) -> Tuple[int, int]:
    """Match actual cooked mip0 dimensions when Android LODBias stripped higher mips."""
    if width <= 0 or height <= 0:
        raise ValueError(f"Invalid texture dimensions {width}x{height}")
    w, h = width, height
    for _ in range(12):
        need = _expected_mip_bytes(w, h, fmt)
        if need is None:
            return w, h
        if need == raw_len:
            return w, h
        if need < raw_len:
            # Some platforms pad mip pitch slightly; only accept if we didn't shrink past exact match
            return w, h
        if w == 1 and h == 1:
            break
        w = max(1, w >> 1)
        h = max(1, h >> 1)
    raise ValueError(f"Buffer size {raw_len} too small for {width}x{height} {fmt}")


def _decode_pixels(raw: bytes, width: int, height: int, fmt: str) -> Image.Image:
    width, height = _fit_mip_dimensions(width, height, fmt, len(raw))
    need = _expected_mip_bytes(width, height, fmt)
    if need is not None and len(raw) < need:
        raise ValueError(f"Truncated texture buffer ({len(raw)} < {need}) for {width}x{height} {fmt}")
    m = _ASTC_RE.match(fmt)
    if m:
        bw, bh = int(m.group(1)), int(m.group(2))
        bgra = texture2ddecoder.decode_astc(raw, width, height, bw, bh)
        return Image.frombytes("RGBA", (width, height), bgra, "raw", "BGRA")
    if fmt == "PF_ETC2_RGBA":
        bgra = texture2ddecoder.decode_etc2a8(raw, width, height)
        return Image.frombytes("RGBA", (width, height), bgra, "raw", "BGRA")
    if fmt == "PF_ETC2_R11_EAC":
        bgra = texture2ddecoder.decode_eacr(raw, width, height)
        # Single-channel R11 -> replicate R into RGB grayscale so AO/roughness maps look right
        img = Image.frombytes("RGBA", (width, height), bgra, "raw", "BGRA")
        r_ch = img.split()[0]
        return Image.merge("RGBA", (r_ch, r_ch, r_ch, Image.new("L", (width, height), 255)))
    if fmt == "PF_ETC2_RG11_EAC":
        bgra = texture2ddecoder.decode_eacrg(raw, width, height)
        return Image.frombytes("RGBA", (width, height), bgra, "raw", "BGRA")
    if fmt == "PF_ETC2_RGB":
        bgra = texture2ddecoder.decode_etc2(raw, width, height)
        return Image.frombytes("RGBA", (width, height), bgra, "raw", "BGRA")
    if fmt == "PF_DXT1":
        bgra = texture2ddecoder.decode_bc1(raw, width, height)
        return Image.frombytes("RGBA", (width, height), bgra, "raw", "BGRA")
    if fmt == "PF_DXT5":
        bgra = texture2ddecoder.decode_bc3(raw, width, height)
        return Image.frombytes("RGBA", (width, height), bgra, "raw", "BGRA")
    if fmt == "PF_BC4":
        bgra = texture2ddecoder.decode_bc4(raw, width, height)
        return Image.frombytes("RGBA", (width, height), bgra, "raw", "BGRA")
    if fmt == "PF_BC5":
        bgra = texture2ddecoder.decode_bc5(raw, width, height)
        return Image.frombytes("RGBA", (width, height), bgra, "raw", "BGRA")
    if fmt == "PF_BC7":
        bgra = texture2ddecoder.decode_bc7(raw, width, height)
        return Image.frombytes("RGBA", (width, height), bgra, "raw", "BGRA")
    if fmt == "PF_B8G8R8A8":
        return Image.frombytes("RGBA", (width, height), raw[: width * height * 4], "raw", "BGRA")
    if fmt == "PF_R8G8B8A8":
        return Image.frombytes("RGBA", (width, height), raw[: width * height * 4], "raw", "RGBA")
    if fmt == "PF_G8":
        return Image.frombytes("L", (width, height), raw[: width * height]).convert("RGBA")
    if fmt == "PF_FloatRGBA":
        arr = np.frombuffer(raw[: width * height * 8], dtype="<f2").reshape(height, width, 4)
        rgb8 = np.clip(np.power(np.clip(arr, 0.0, 1.0), 1.0 / 2.2) * 255.0, 0, 255).astype(np.uint8)
        return Image.fromarray(rgb8, mode="RGBA")
    raise NotImplementedError(f"Unsupported UE texture pixel format: {fmt}")


def _extract_mip0_info(pkg: UAssetPackage, r: BinaryReader) -> Tuple[int, int, str, bytes]:
    """Parse FTexturePlatformData from UE 5.6 Texture2D .uexp + DataResources."""
    if r.u32():  # bHasGuid
        r.skip(16)
    _strip1 = r.u16()
    _strip2 = r.u16()
    b_cooked = r.u32()
    if not b_cooked:
        raise ValueError(f"Texture {pkg.pkg_name} is not cooked")

    # UE 5.6: SerializeCookedPlatformData begins with bSerializeMipData (int32), then PixelFormat FName
    _b_has_fmt = r.u32()
    fmt_name = pkg.read_fname(r)
    _skip_offset = r.i64()
    # 16-byte placeholder/VT header, then SizeX(4), SizeY(4), PackedData(4)
    r.skip(16)
    size_x = r.i32()
    size_y = r.i32()
    _packed = r.u32()
    fmt = fmt_name

    # Pick highest-resolution mip from DataResources (largest serial_size!)
    if pkg.data_resources:
        best = max(pkg.data_resources, key=lambda d: d.serial_size)
        if best.is_in_ubulk:
            if pkg.ubulk is None:
                raise FileNotFoundError(f"Missing .ubulk for texture {pkg.pkg_name}")
            raw = pkg.ubulk[best.serial_offset : best.serial_offset + best.serial_size]
        else:
            raw = pkg.uexp[best.serial_offset : best.serial_offset + best.serial_size]
        return size_x, size_y, fmt, raw

    # Fallback: read first mip directly if no DataResources
    _first_mip = r.i32()
    num_mips = r.i32()
    if num_mips <= 0:
        raise ValueError(f"Texture {pkg.pkg_name} has no mips")
    _mip_cooked = r.u32()
    _bulk_flags = r.u32()
    elem_cnt = r.i64()
    _size_on_disk = r.i64()
    _offset_in_file = r.i64()
    raw = r.read(int(elem_cnt))
    return size_x, size_y, fmt, raw


def parse_texture2d(pkg: UAssetPackage) -> DecodedTexture:
    """Decode the main UTexture2D export from a parsed UE 5.6 package."""
    exp = next((e for e in pkg.exports if e.class_name.endswith("Texture2D")), None)
    if exp is None:
        raise ValueError(f"No Texture2D export in {pkg.pkg_name}")
    props, r = pkg.read_export_properties(exp)
    srgb = props.get("SRGB", True)
    if srgb is None:
        srgb = True
    w, h, fmt, raw = _extract_mip0_info(pkg, r)
    img = _decode_pixels(raw, w, h, fmt)
    return DecodedTexture(
        name=exp.name,
        width=w,
        height=h,
        pixel_format=fmt,
        srgb=bool(srgb),
        image=img,
    )
