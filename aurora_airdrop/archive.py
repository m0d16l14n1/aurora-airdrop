# SPDX-License-Identifier: GPL-2.0-only
"""POSIX odc (070707) CPIO + gzip archive builder/extractor and UTI mapping.

Implements AirDrop's upload wire format (gzip-compressed POSIX portable ASCII
CPIO archive) with strict path-traversal and symlink-escape protection.

Received uploads are also accepted as "application/x-dvzip", the form an
iPhone sends when the receiver advertises flag 0x02 (decode_upload_body):
the CPIO stream cut into frames, each a 4-byte big-endian word and that many
bytes. With bit 31 set the frame is stored as is (64 KiB of a JPEG, which
does not compress); otherwise it is one zlib stream (128 KiB of CPIO). SVR4
"newc" CPIO (070701/070702) is read too.
"""

from __future__ import annotations

import gzip
import io
import re
import zlib
from pathlib import Path, PurePosixPath
import stat
from typing import Optional, Sequence

CPIO_ODC_MAGIC = b"070707"
CPIO_ODC_HEADER_LEN = 76
CPIO_NEWC_MAGICS = (b"070701", b"070702")
CPIO_NEWC_HEADER_LEN = 110
CPIO_TRAILER_NAME = "TRAILER!!!"
# Top-level folder an iPhone wraps some shared files in (seen in the Ask's FileBomPath:
# "./NSIRD_AirDrop_<6 chars>/<file>"). The files are kept, the folder is not.
SENDER_WRAPPER_DIR = re.compile(r"NSIRD_[A-Za-z0-9_]+")

# Common file extensions -> Uniform Type Identifiers (UTI) used in /Ask metadata.
EXTENSION_TO_UTI: dict[str, str] = {
    ".jpg": "public.jpeg",
    ".jpeg": "public.jpeg",
    ".png": "public.png",
    ".gif": "com.compuserve.gif",
    ".webp": "org.webmproject.webp",
    ".heic": "public.heic",
    ".svg": "public.svg-image",
    ".pdf": "com.adobe.pdf",
    ".txt": "public.plain-text",
    ".md": "net.daringfireball.markdown",
    ".json": "public.json",
    ".xml": "public.xml",
    ".html": "public.html",
    ".htm": "public.html",
    ".csv": "public.comma-separated-values-text",
    ".mp3": "public.mp3",
    ".wav": "com.microsoft.waveform-audio",
    ".m4a": "public.mpeg-4-audio",
    ".flac": "org.xiph.flac",
    ".mp4": "public.mpeg-4",
    ".mov": "com.apple.quicktime-movie",
    ".mkv": "org.matroska.mkv",
    ".zip": "public.zip-archive",
    ".tar": "public.tar-archive",
    ".gz": "org.gnu.gnu-zip-archive",
    ".py": "public.python-script",
    ".c": "public.c-source",
    ".h": "public.c-header",
    ".sh": "public.shell-script",
}


def uti_for_path(path: Path) -> str:
    """Map a local file or directory path to a Uniform Type Identifier."""
    if path.is_dir():
        return "public.folder"
    return EXTENSION_TO_UTI.get(path.suffix.lower(), "public.data")


def _encode_odc_header(
    ino: int,
    mode: int,
    uid: int,
    gid: int,
    nlink: int,
    mtime: int,
    filesize: int,
    namesize: int,
) -> bytes:
    header = (
        f"070707"
        f"{0:06o}"
        f"{ino & 0o777777:06o}"
        f"{mode & 0o777777:06o}"
        f"{uid & 0o777777:06o}"
        f"{gid & 0o777777:06o}"
        f"{nlink & 0o777777:06o}"
        f"{0:06o}"
        f"{mtime & 0o77777777777:011o}"
        f"{namesize & 0o777777:06o}"
        f"{filesize & 0o77777777777:011o}"
    ).encode("ascii")
    assert len(header) == CPIO_ODC_HEADER_LEN
    return header


def _write_odc_entry(
    stream: io.BufferedIOBase,
    arcname: str,
    ino: int,
    mode: int,
    mtime: int,
    data: bytes,
) -> None:
    name_bytes = arcname.encode("utf-8") + b"\x00"
    hdr = _encode_odc_header(
        ino=ino,
        mode=mode,
        uid=0,
        gid=0,
        nlink=2 if stat.S_ISDIR(mode) else 1,
        mtime=mtime,
        filesize=len(data),
        namesize=len(name_bytes),
    )
    stream.write(hdr)
    stream.write(name_bytes)
    if data:
        stream.write(data)


def pack_airdrop_archive(paths: Sequence[Path]) -> bytes:
    """Pack one or more files/directories into a gzipped POSIX odc CPIO archive."""
    buf = io.BytesIO()
    ino = 1
    with gzip.GzipFile(fileobj=buf, mode="wb", mtime=0) as gz:
        for raw_path in paths:
            path = Path(raw_path)
            if not path.exists():
                raise FileNotFoundError(str(path))
            st = path.stat()
            if path.is_dir():
                root_name = path.name
                _write_odc_entry(
                    gz,
                    f"./{root_name}",
                    ino,
                    stat.S_IFDIR | 0o755,
                    int(st.st_mtime),
                    b"",
                )
                ino += 1
                for sub in sorted(path.rglob("*")):
                    if sub.is_symlink():
                        continue
                    rel = sub.relative_to(path.parent).as_posix()
                    sub_st = sub.stat()
                    if sub.is_dir():
                        _write_odc_entry(
                            gz,
                            f"./{rel}",
                            ino,
                            stat.S_IFDIR | 0o755,
                            int(sub_st.st_mtime),
                            b"",
                        )
                    elif sub.is_file():
                        _write_odc_entry(
                            gz,
                            f"./{rel}",
                            ino,
                            stat.S_IFREG | (sub_st.st_mode & 0o777 or 0o644),
                            int(sub_st.st_mtime),
                            sub.read_bytes(),
                        )
                    ino += 1
            elif path.is_file():
                _write_odc_entry(
                    gz,
                    f"./{path.name}",
                    ino,
                    stat.S_IFREG | (st.st_mode & 0o777 or 0o644),
                    int(st.st_mtime),
                    path.read_bytes(),
                )
                ino += 1
        _write_odc_entry(gz, CPIO_TRAILER_NAME, 0, 0, 0, b"")
    return buf.getvalue()


def frame_zlib(data: bytes, chunk: int = 0x20000) -> bytes:
    """DVZip as an iPhone sends it: per 128 KiB chunk a 4-byte big-endian length and its zlib
    stream, or, when that would not be smaller, the chunk stored with bit 31 set in the length."""
    out = []
    for off in range(0, len(data), chunk):
        part = data[off:off + chunk]
        z = zlib.compress(part)
        if len(z) < len(part):
            out.append(len(z).to_bytes(4, "big") + z)
        else:
            out.append((len(part) | DVZIP_STORED).to_bytes(4, "big") + part)
    return b"".join(out)


def _sanitize_archive_path(raw_name: str) -> Optional[PurePosixPath]:
    """Validate and normalize an archive member path, rejecting escapes."""
    cleaned = raw_name.strip("\x00")
    if not cleaned or cleaned in (".", "./"):
        return None
    while cleaned.startswith("./"):
        cleaned = cleaned[2:]
    if not cleaned or cleaned.startswith("/") or "\\" in cleaned:
        raise ValueError(f"unsafe archive path: {raw_name!r}")
    parts = [p for p in PurePosixPath(cleaned).parts if p not in ("", ".")]
    if not parts or any(p == ".." for p in parts):
        raise ValueError(f"path traversal rejected: {raw_name!r}")
    return PurePosixPath(*parts)


def _unique_target(base_dir: Path, rel: PurePosixPath) -> Path:
    """Resolve destination path inside base_dir without overwriting existing files."""
    target = (base_dir / Path(*rel.parts)).resolve()
    base_resolved = base_dir.resolve()
    if target != base_resolved and base_resolved not in target.parents:
        raise ValueError(f"target escapes destination directory: {rel}")
    if not target.exists():
        return target
    stem = target.stem
    suffix = target.suffix
    parent = target.parent
    for idx in range(1, 10000):
        cand = parent / f"{stem}-{idx}{suffix}"
        if not cand.exists():
            return cand
    raise RuntimeError(f"too many conflicting filenames for {target.name}")


def _read_exact(stream: io.BufferedIOBase, n: int) -> bytes:
    buf = stream.read(n)
    if len(buf) != n:
        raise ValueError(f"unexpected EOF in CPIO archive (wanted {n}, got {len(buf)})")
    return buf


def _is_zlib_header(b: bytes) -> bool:
    """RFC 1950 header: deflate, window <= 32 KiB, check bits valid, no dictionary."""
    return (len(b) >= 2 and (b[0] & 0x0F) == 8 and (b[0] >> 4) <= 7
            and not (b[1] & 0x20) and ((b[0] << 8) | b[1]) % 31 == 0)


DVZIP_STORED = 0x80000000  # frame word bit 31: the frame is not compressed


def _looks_framed_zlib(body: bytes) -> bool:
    if len(body) < 6:
        return False
    word = int.from_bytes(body[:4], "big")
    n = word & ~DVZIP_STORED
    if not 0 < n <= len(body) - 4:
        return False
    return bool(word & DVZIP_STORED) or _is_zlib_header(body[4:6])


def _inflate_streams(chunks: Sequence[bytes]) -> bytes:
    """Inflate the concatenation of chunks as one or more back-to-back zlib streams.

    A stream may end inside a chunk (the rest starts the next stream) or run
    across chunks, so independently compressed frames and one stream split into
    frames both decode.
    """
    out: list[bytes] = []
    d = None  # the zlib stream being inflated
    for chunk in chunks:
        data = chunk
        while data:
            if d is None or d.eof:
                if not _is_zlib_header(data):
                    raise ValueError(f"no zlib header where a stream starts: {data[:4].hex()}")
                d = zlib.decompressobj()
            out.append(d.decompress(data))
            data = d.unused_data if d.eof else b""
    if d is not None and not d.eof:
        out.append(d.flush())
    return b"".join(out)


def _unframe(body: bytes) -> list[tuple[bool, bytes]]:
    """Split DVZip frames into (stored, bytes); a zero length ends the sequence."""
    frames: list[tuple[bool, bytes]] = []
    off = 0
    while off < len(body):
        if off + 4 > len(body):
            raise ValueError(f"truncated frame length at {off}")
        word = int.from_bytes(body[off:off + 4], "big")
        stored, n = bool(word & DVZIP_STORED), word & ~DVZIP_STORED
        off += 4
        if n == 0:
            break
        if off + n > len(body):
            raise ValueError(f"frame at {off - 4} wants {n} bytes, {len(body) - off} left")
        frames.append((stored, body[off:off + n]))
        off += n
    return frames


def _inflate_frames(frames: Sequence[tuple[bool, bytes]]) -> bytes:
    """Stored frames as they are; runs of compressed frames through _inflate_streams."""
    out: list[bytes] = []
    run: list[bytes] = []
    for stored, data in frames:
        if stored:
            if run:
                out.append(_inflate_streams(run))
                run = []
            out.append(data)
        else:
            run.append(data)
    if run:
        out.append(_inflate_streams(run))
    return b"".join(out)


def decode_upload_body(body: bytes, content_encoding: str = "") -> bytes:
    """Undo an upload's compression and return the archive bytes (CPIO)."""
    enc = content_encoding.strip().lower()
    if enc in ("gzip", "x-gzip"):
        body = gzip.decompress(body)
    elif enc == "deflate":
        body = (_inflate_streams([body]) if _is_zlib_header(body)
                else zlib.decompress(body, -zlib.MAX_WBITS))
    if body[:2] == b"\x1f\x8b":
        return gzip.decompress(body)
    if _looks_framed_zlib(body):
        return _inflate_frames(_unframe(body))
    if _is_zlib_header(body) and body[:6] not in (CPIO_ODC_MAGIC,) + CPIO_NEWC_MAGICS:
        return _inflate_streams([body])
    return body


def _cpio_entries(stream: io.BytesIO):
    """Yield (mode, name, size, data padding) per odc or newc member; the caller reads the data."""
    while True:
        magic = _read_exact(stream, 6)
        if magic == CPIO_ODC_MAGIC:
            hdr = magic + _read_exact(stream, CPIO_ODC_HEADER_LEN - 6)
            mode = int(hdr[18:24].decode("ascii"), 8)
            namesize = int(hdr[59:65].decode("ascii"), 8)
            filesize = int(hdr[65:76].decode("ascii"), 8)
            pad_name = pad_data = 0
        elif magic in CPIO_NEWC_MAGICS:
            hdr = magic + _read_exact(stream, CPIO_NEWC_HEADER_LEN - 6)
            mode = int(hdr[14:22].decode("ascii"), 16)
            filesize = int(hdr[54:62].decode("ascii"), 16)
            namesize = int(hdr[94:102].decode("ascii"), 16)
            pad_name = (4 - (CPIO_NEWC_HEADER_LEN + namesize) % 4) % 4
            pad_data = (4 - filesize % 4) % 4
        else:
            raise ValueError(f"unsupported CPIO magic: {magic!r}")
        if namesize == 0 or namesize > 4096:
            raise ValueError(f"invalid CPIO filename length: {namesize}")
        name = _read_exact(stream, namesize).rstrip(b"\x00").decode("utf-8", errors="strict")
        _read_exact(stream, pad_name)
        yield mode, name, filesize, pad_data


def upload_archive_complete(body: bytes, content_encoding: str = "") -> bool:
    """Whether the upload body so far already holds the whole archive, up to its CPIO trailer.

    A sender can stop after its last data and hold back the end of the chunked body (J815
    run 20261128-143609: an iPhone and the M4, every byte ACKed, no end chunk for 23-75 s, the
    sender then gave up), so the receiver checks this when the body stops arriving.
    """
    if not body:
        return False
    try:
        stream = io.BytesIO(decode_upload_body(body, content_encoding))
        for _mode, name, filesize, pad_data in _cpio_entries(stream):
            if name == CPIO_TRAILER_NAME:
                return True
            _read_exact(stream, filesize + pad_data)
    except (ValueError, EOFError, OSError, zlib.error, UnicodeDecodeError):
        return False
    return False


def extract_airdrop_archive(
    archive_bytes: bytes,
    dest_dir: Path,
    max_total_bytes: int = 2 * 1024 * 1024 * 1024,
) -> list[Path]:
    """Extract a gzipped (or plain) POSIX odc CPIO archive safely into dest_dir."""
    dest_dir.mkdir(parents=True, exist_ok=True)
    raw = decode_upload_body(archive_bytes)
    stream = io.BytesIO(raw)
    extracted: list[Path] = []
    total_written = 0
    top_dir_remap: dict[str, Path] = {}

    for mode, name_raw, filesize, pad_data in _cpio_entries(stream):
        if total_written + filesize > max_total_bytes:
            raise ValueError("archive exceeds maximum allowed extraction size")
        data = _read_exact(stream, filesize) if filesize else b""
        _read_exact(stream, pad_data)
        if name_raw == CPIO_TRAILER_NAME:
            break

        rel = _sanitize_archive_path(name_raw)
        if rel is None:
            continue
        if rel.name.startswith("._"):
            # AppleDouble companion (resource fork, extended attributes) of the file before it
            continue
        if SENDER_WRAPPER_DIR.fullmatch(rel.parts[0]):
            if len(rel.parts) == 1:
                continue
            rel = PurePosixPath(*rel.parts[1:])

        if stat.S_ISLNK(mode) or stat.S_ISFIFO(mode) or stat.S_ISCHR(mode) or stat.S_ISBLK(mode):
            raise ValueError(f"special file type rejected: {name_raw!r}")

        top = rel.parts[0]
        if stat.S_ISDIR(mode):
            if len(rel.parts) == 1:
                dir_path = _unique_target(dest_dir, rel)
                dir_path.mkdir(parents=True, exist_ok=True)
                top_dir_remap[top] = dir_path
            else:
                root = top_dir_remap.get(top, dest_dir / top)
                sub_path = (root / Path(*rel.parts[1:])).resolve()
                if dest_dir.resolve() not in sub_path.parents:
                    raise ValueError(f"directory escapes destination: {rel}")
                sub_path.mkdir(parents=True, exist_ok=True)
        elif stat.S_ISREG(mode) or mode == 0:
            if len(rel.parts) > 1 and top in top_dir_remap:
                target = (top_dir_remap[top] / Path(*rel.parts[1:])).resolve()
                if dest_dir.resolve() not in target.parents:
                    raise ValueError(f"file escapes destination: {rel}")
            elif len(rel.parts) == 1:
                target = _unique_target(dest_dir, rel)
            else:
                target = (dest_dir / Path(*rel.parts)).resolve()
                if dest_dir.resolve() not in target.parents:
                    raise ValueError(f"file escapes destination: {rel}")
            target.parent.mkdir(parents=True, exist_ok=True)
            target.write_bytes(data)
            total_written += len(data)
            extracted.append(target)

    return extracted
