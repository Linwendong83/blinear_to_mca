#!/usr/bin/env python3
from __future__ import annotations

import argparse
import io
import math
import struct
import sys
from pathlib import Path
from typing import Dict, Iterable, Tuple

import lz4.block
import xxhash
import zstandard as zstd

MASTER_FILE_SUPER_BLOCK = -0x200812250269
MASTER_FILE_VERSION = 0x02
SWAP_FILE_HASH_SEED = 0x0721
CHUNK_COUNT = 1024
SECTOR_BYTES = 4096
HEADER_BYTES = SECTOR_BYTES * 2


class BLinearFormatError(Exception):
    pass


def _read_exact(stream: io.BufferedIOBase, size: int) -> bytes:
    data = stream.read(size)
    if data is None or len(data) != size:
        raise BLinearFormatError(f"Unexpected EOF: need {size} bytes, got {0 if data is None else len(data)}")
    return data


def _int32_be(data: bytes) -> int:
    return struct.unpack(">i", data)[0]


def _uint32(value: int) -> int:
    return value & 0xFFFFFFFF


def _decode_section_data(section: bytes) -> Tuple[bytes, int]:
    if len(section) < 16:
        raise BLinearFormatError("Section too short (missing chunk header)")

    raw_len = _int32_be(section[:4])
    timestamp_ms = struct.unpack(">q", section[4:12])[0]
    expected_xxhash = _int32_be(section[12:16])
    payload = section[16:]

    if raw_len != len(payload):
        raise BLinearFormatError(f"Chunk payload length mismatch: header={raw_len}, actual={len(payload)}")

    actual_xxhash = xxhash.xxh32(payload, seed=SWAP_FILE_HASH_SEED).intdigest()
    if _uint32(expected_xxhash) != _uint32(actual_xxhash):
        raise BLinearFormatError(
            f"XXHash32 mismatch: expected={_uint32(expected_xxhash)}, actual={_uint32(actual_xxhash)}"
        )

    ts_sec = max(0, min(0xFFFFFFFF, timestamp_ms // 1000))
    return payload, ts_sec


def _decode_chunk_blob(chunk_blob: bytes) -> Tuple[bytes, int]:
    # B_LINEAR 主文件中保存的是“未 LZ4 压缩的 section 数据”：
    # int rawLen + long timestampMs + int xxhash32 + payload
    try:
        return _decode_section_data(chunk_blob)
    except Exception:
        pass

    # 兼容回退：某些变体可能保存的是 committed sector（前 4 字节为 LZ4 解压长度）
    if len(chunk_blob) < 4:
        raise BLinearFormatError("Chunk blob too short")

    original_len = _int32_be(chunk_blob[:4])
    compressed = chunk_blob[4:]

    try:
        section = lz4.block.decompress(compressed, uncompressed_size=original_len)
    except Exception as ex:
        raise BLinearFormatError(f"Invalid chunk blob: not plain section and LZ4 fallback failed: {ex}") from ex

    return _decode_section_data(section)


def parse_blinear(path: Path) -> Dict[int, Tuple[bytes, int]]:
    chunks: Dict[int, Tuple[bytes, int]] = {}

    with path.open("rb") as fp:
        super_block = struct.unpack(">q", _read_exact(fp, 8))[0]
        if super_block != MASTER_FILE_SUPER_BLOCK:
            raise BLinearFormatError(
                f"Unsupported super block: {super_block}. This script only handles B_LINEAR master files."
            )

        version = struct.unpack(">b", _read_exact(fp, 1))[0]
        if version != MASTER_FILE_VERSION:
            raise BLinearFormatError(f"Unsupported B_LINEAR version: {version}")

        _read_exact(fp, 9)

        dctx = zstd.ZstdDecompressor()
        with dctx.stream_reader(fp) as zr:
            for chunk_index in range(CHUNK_COUNT):
                size = _int32_be(_read_exact(zr, 4))
                if size < 0:
                    raise BLinearFormatError(f"Negative chunk size at index {chunk_index}: {size}")
                if size == 0:
                    continue

                chunk_blob = _read_exact(zr, size)
                payload, timestamp_sec = _decode_chunk_blob(chunk_blob)
                chunks[chunk_index] = (payload, timestamp_sec)

    return chunks


def write_mca(output_path: Path, chunks: Dict[int, Tuple[bytes, int]], zlib_level: int = 6) -> None:
    locations = [0] * CHUNK_COUNT
    timestamps = [0] * CHUNK_COUNT
    chunk_blocks = bytearray()

    next_sector = 2

    for index in range(CHUNK_COUNT):
        entry = chunks.get(index)
        if entry is None:
            continue

        payload, timestamp_sec = entry

        compressed = zstd_compatible_zlib_compress(payload, zlib_level)
        body = b"\x02" + compressed
        record = struct.pack(">I", len(body)) + body

        sector_count = math.ceil(len(record) / SECTOR_BYTES)
        if sector_count <= 0:
            raise BLinearFormatError(f"Invalid sector count at chunk {index}: {sector_count}")
        if sector_count > 255:
            raise BLinearFormatError(
                f"Chunk {index} too large for classic MCA sector table ({sector_count} sectors > 255)"
            )

        locations[index] = (next_sector << 8) | sector_count
        timestamps[index] = int(timestamp_sec)

        padded = record + (b"\x00" * (sector_count * SECTOR_BYTES - len(record)))
        chunk_blocks.extend(padded)
        next_sector += sector_count

    output_path.parent.mkdir(parents=True, exist_ok=True)
    with output_path.open("wb") as out:
        for loc in locations:
            out.write(struct.pack(">I", loc))
        for ts in timestamps:
            out.write(struct.pack(">I", ts))
        out.write(chunk_blocks)


def zstd_compatible_zlib_compress(data: bytes, level: int) -> bytes:
    import zlib

    return zlib.compress(data, level)


def suggest_output_path(input_path: Path, out_dir: Path | None) -> Path:
    target_dir = out_dir if out_dir is not None else input_path.parent
    stem = input_path.stem

    if input_path.suffix.lower() == ".mca":
        name = f"{stem}.converted.mca"
    else:
        name = f"{stem}.mca"

    return target_dir / name


def iter_input_files(input_path: Path, recursive: bool) -> Iterable[Path]:
    if input_path.is_file():
        yield input_path
        return

    pattern = "**/*" if recursive else "*"
    for p in input_path.glob(pattern):
        if p.is_file() and p.suffix.lower() in {".linear", ".b_linear"}:
            yield p


def convert_one(src: Path, dst: Path, zlib_level: int, strict: bool) -> bool:
    try:
        chunks = parse_blinear(src)
        write_mca(dst, chunks, zlib_level=zlib_level)
        print(f"[OK] {src} -> {dst} ({len(chunks)} chunks)")
        return True
    except Exception as ex:
        print(f"[FAIL] {src}: {ex}", file=sys.stderr)
        if strict:
            raise
        return False


def main() -> int:
    parser = argparse.ArgumentParser(description="Convert Luminol B_LINEAR region file(s) to MCA")
    parser.add_argument("input", type=Path, help="Input B_LINEAR file or directory")
    parser.add_argument("output", type=Path, nargs="?", default=None, help="Output .mca file or output directory")
    parser.add_argument("--recursive", action="store_true", help="Recursively scan input directory")
    parser.add_argument("--strict", action="store_true", help="Stop on first conversion error")
    parser.add_argument("--zlib-level", type=int, default=6, help="MCA zlib compression level (0-9)")

    args = parser.parse_args()

    if args.zlib_level < 0 or args.zlib_level > 9:
        print("--zlib-level must be between 0 and 9", file=sys.stderr)
        return 2

    input_path = args.input
    output_path = args.output

    if not input_path.exists():
        print(f"Input does not exist: {input_path}", file=sys.stderr)
        return 2

    if input_path.is_file():
        if output_path is not None and output_path.suffix.lower() == ".mca":
            dst = output_path
        elif output_path is not None and (not output_path.exists() or output_path.is_dir()):
            dst = suggest_output_path(input_path, output_path)
        else:
            dst = suggest_output_path(input_path, None)

        ok = convert_one(input_path, dst, args.zlib_level, args.strict)
        return 0 if ok else 1

    out_dir = output_path if output_path is not None else input_path
    if out_dir.exists() and not out_dir.is_dir():
        print(f"Output must be a directory when input is a directory: {out_dir}", file=sys.stderr)
        return 2

    total = 0
    success = 0

    for src in iter_input_files(input_path, args.recursive):
        dst = suggest_output_path(src, out_dir)
        total += 1
        if convert_one(src, dst, args.zlib_level, args.strict):
            success += 1

    print(f"Finished: {success}/{total} converted")
    return 0 if success == total else 1


if __name__ == "__main__":
    raise SystemExit(main())
