"""Unreal Engine 5 Pak v11/v12 reader with AES-256-ECB decryption and Oodle decompression."""

from __future__ import annotations

import hashlib
import struct
from dataclasses import dataclass
from pathlib import Path
from typing import Dict, List, Tuple

import ooz
from cryptography.hazmat.primitives.ciphers import Cipher, algorithms, modes

PAK_MAGIC = b"\xe1\x12\x6f\x5a"


@dataclass(frozen=True)
class PakFileEntry:
    pak_path: Path
    virtual_path: str  # Normalized e.g. "UnrealApViz/Content/Ego/Bayberry/SK_Bayberry.uasset"
    offset: int


def _read_fstring(buf: bytes, pos: int) -> Tuple[str, int]:
    (length,) = struct.unpack_from("<i", buf, pos)
    pos += 4
    if length == 0:
        return "", pos
    if length > 0:
        s = buf[pos : pos + length].decode("utf-8", errors="replace").rstrip("\x00")
        return s, pos + length
    n = -length
    s = buf[pos : pos + n * 2].decode("utf-16le", errors="replace").rstrip("\x00")
    return s, pos + n * 2


class PakArchive:
    """Single Unreal Engine .pak archive reader (v11/v12, AES + Oodle)."""

    def __init__(self, path: Path, aes_key: bytes | None = None) -> None:
        self.path = Path(path)
        self.aes_key = aes_key
        self.version: int = 0
        self.encrypted_index: bool = False
        self.mount_point: str = ""
        self.compression_methods: List[str] = []
        self.entries: Dict[str, PakFileEntry] = {}
        self._load_index()

    def _decrypt(self, data: bytes) -> bytes:
        if not self.aes_key:
            raise ValueError(f"{self.path.name} is encrypted but no AES key was provided")
        dec = Cipher(algorithms.AES(self.aes_key), modes.ECB()).decryptor()
        return dec.update(data) + dec.finalize()

    def _load_index(self) -> None:
        with open(self.path, "rb") as f:
            f.seek(0, 2)
            file_size = f.tell()
            f.seek(max(0, file_size - 256))
            tail = f.read()
            idx = tail.rfind(PAK_MAGIC)
            if idx == -1:
                raise ValueError(f"Not a valid UE pak file: {self.path}")

            self.encrypted_index = bool(tail[idx - 1])
            self.version, idx_off, idx_sz = struct.unpack_from("<IQQ", tail, idx + 4)
            expected_sha1 = tail[idx + 24 : idx + 44]
            comp_raw = tail[idx + 44 :]
            self.compression_methods = [
                comp_raw[i : i + 32].split(b"\x00", 1)[0].decode("ascii", errors="ignore")
                for i in range(0, min(len(comp_raw), 160), 32)
            ]

            f.seek(idx_off)
            raw_idx = f.read(idx_sz)
            if self.encrypted_index:
                raw_idx = self._decrypt(raw_idx)
                if hashlib.sha1(raw_idx).digest() != expected_sha1:
                    raise ValueError(f"AES key failed SHA-1 verification for {self.path.name}")

            pos = 0
            self.mount_point, pos = _read_fstring(raw_idx, pos)
            _entry_count, _path_hash_seed = struct.unpack_from("<IQ", raw_idx, pos)
            pos += 12

            (has_path_hash,) = struct.unpack_from("<I", raw_idx, pos)
            pos += 4
            if has_path_hash:
                pos += 36  # offset(8) + size(8) + sha1(20)

            (has_full_dir,) = struct.unpack_from("<I", raw_idx, pos)
            pos += 4
            if not has_full_dir:
                raise ValueError(f"Pak {self.path.name} does not contain a FullDirectoryIndex")
            fd_off, fd_sz = struct.unpack_from("<QQ", raw_idx, pos)
            pos += 36

            (enc_entries_sz,) = struct.unpack_from("<I", raw_idx, pos)
            pos += 4
            enc_entries = raw_idx[pos : pos + enc_entries_sz]

            f.seek(fd_off)
            raw_fd = f.read(fd_sz)
            if self.encrypted_index:
                raw_fd = self._decrypt(raw_fd)

            mount_norm = self.mount_point.replace("\\", "/")
            while mount_norm.startswith("../"):
                mount_norm = mount_norm[3:]
            mount_norm = mount_norm.strip("/")

            p2 = 0
            (dir_cnt,) = struct.unpack_from("<I", raw_fd, p2)
            p2 += 4
            for _ in range(dir_cnt):
                dname, p2 = _read_fstring(raw_fd, p2)
                (fcnt,) = struct.unpack_from("<I", raw_fd, p2)
                p2 += 4
                for _ in range(fcnt):
                    fname, p2 = _read_fstring(raw_fd, p2)
                    (entry_off,) = struct.unpack_from("<i", raw_fd, p2)
                    p2 += 4
                    if entry_off < 0:
                        continue
                    (flags,) = struct.unpack_from("<I", enc_entries, entry_off)
                    cbs = flags & 0x3F
                    off32 = (flags >> 31) & 1
                    p3 = entry_off + 4 + (4 if cbs == 0x3F else 0)
                    (offset,) = struct.unpack_from("<I" if off32 else "<Q", enc_entries, p3)

                    rel = (dname + fname).replace("\\", "/").lstrip("/")
                    vpath = f"{mount_norm}/{rel}" if mount_norm and not rel.startswith(mount_norm + "/") else rel
                    self.entries[vpath] = PakFileEntry(self.path, vpath, offset)

    def read_entry(self, entry: PakFileEntry) -> bytes:
        with open(self.path, "rb") as f:
            f.seek(entry.offset)
            hdr = f.read(48)
            _off, _sz, usz, cm = struct.unpack_from("<QQQI", hdr, 0)
            blocks: List[Tuple[int, int]] = []
            if cm != 0:
                (bc,) = struct.unpack("<I", f.read(4))
                blk_raw = f.read(bc * 16)
                for bi in range(bc):
                    blocks.append(struct.unpack_from("<QQ", blk_raw, bi * 16))
            eflags, cbsz = struct.unpack("<BI", f.read(5))
            encrypted = (eflags & 1) != 0

            if cm == 0:
                read_sz = (usz + 15) & ~15 if encrypted else usz
                raw = f.read(read_sz)
                return self._decrypt(raw)[:usz] if encrypted else raw

            method = self.compression_methods[cm - 1] if 0 < cm <= len(self.compression_methods) else "Oodle"
            chunks: List[bytes] = []
            rem = usz
            for bstart, bend in blocks:
                bsz = bend - bstart
                read_sz = (bsz + 15) & ~15 if encrypted else bsz
                f.seek(entry.offset + bstart)
                blk = f.read(read_sz)
                if encrypted:
                    blk = self._decrypt(blk)[:bsz]
                want = min(cbsz, rem) if cbsz > 0 else rem
                if method.lower() == "oodle":
                    decomp = ooz.decompress(blk, want)
                elif method.lower() == "zlib":
                    import zlib
                    decomp = zlib.decompress(blk)
                else:
                    raise NotImplementedError(f"Unsupported pak compression method: {method}")
                chunks.append(decomp)
                rem -= len(decomp)
            return b"".join(chunks)


class PakVFS:
    """Mounted virtual filesystem spanning all Tesla .pak archives (on-demand reading)."""

    def __init__(self, pak_paths: List[Path], aes_key: bytes | None = None) -> None:
        self.index: Dict[str, Tuple[PakArchive, PakFileEntry]] = {}
        self._lower_index: Dict[str, str] = {}
        for p in sorted(pak_paths):
            arc = PakArchive(p, aes_key=aes_key)
            for vpath, entry in arc.entries.items():
                self.index[vpath] = (arc, entry)
                self._lower_index[vpath.lower()] = vpath

    def list_files(self, suffix: str = "") -> List[str]:
        if not suffix:
            return sorted(self.index.keys())
        suf = suffix.lower()
        return sorted(k for k in self.index if k.lower().endswith(suf))

    def resolve_game_path(self, object_ref: str, ext: str = ".uasset") -> str | None:
        """Convert ``/Game/Ego/Bayberry/SK_Bayberry.SK_Bayberry`` to VFS path."""
        if not object_ref:
            return None
        pkg_part = object_ref.split(".", 1)[0]
        if pkg_part.startswith("/Game/"):
            rel = "UnrealApViz/Content/" + pkg_part[len("/Game/") :] + ext
        elif pkg_part.startswith("/Engine/"):
            rel = "Engine/Content/" + pkg_part[len("/Engine/") :] + ext
        else:
            return None
        return self._lower_index.get(rel.lower())

    def exists(self, vpath: str) -> bool:
        return vpath.lower() in self._lower_index

    def read(self, vpath: str) -> bytes:
        real = self._lower_index.get(vpath.lower())
        if real is None:
            raise FileNotFoundError(vpath)
        arc, entry = self.index[real]
        return arc.read_entry(entry)

    def read_asset_files(self, uasset_vpath: str) -> Tuple[bytes, bytes, bytes | None]:
        """Read ``(.uasset, .uexp, .ubulk | None)`` for an asset VFS path."""
        stem = uasset_vpath[:-7] if uasset_vpath.lower().endswith(".uasset") else uasset_vpath
        uasset = self.read(stem + ".uasset")
        uexp = self.read(stem + ".uexp")
        ubulk = self.read(stem + ".ubulk") if self.exists(stem + ".ubulk") else None
        return uasset, uexp, ubulk

    def unpack_all(self, out_dir: Path) -> int:
        out_dir = Path(out_dir)
        count = 0
        for vpath, (arc, entry) in self.index.items():
            dst = out_dir / vpath
            dst.parent.mkdir(parents=True, exist_ok=True)
            dst.write_bytes(arc.read_entry(entry))
            count += 1
        return count
