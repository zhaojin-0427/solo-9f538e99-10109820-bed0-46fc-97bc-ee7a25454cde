"""分区右移迁移演练 —— 核心引擎（仅依赖 Python 标准库）。

样盘为 64 MiB raw 镜像，带**主/备两份 GPT**（保护性 MBR + 主 GPT 头/表项 +
备份表项/备份头），分区工具（partx/blkid 等）可直接识别::

    LBA 0                保护性 MBR（0xEE，0x55AA）
    LBA 1                主 GPT 头；LBA 2..33      主表项（128 项 × 128 B）
    LBA 34..16383        分区 #1 front-expand（前部待扩容，≈8 MiB）
    LBA 16384..81919     分区 #2 payload32（待迁分区，8 MiB..40 MiB，32 MiB）
    LBA 81920..122879    空闲（右移 1..8 MiB 的目标空间）
    LBA 122880..126975   分区 #3 tail-anchor（60..62 MiB，检验“其他表项保留原值”）
    LBA 126976..131038   空闲
    LBA 131039..131070   备份表项；LBA 131071      备份 GPT 头

待迁分区逻辑块号 b ∈ [0, 8192)，每块 4 KiB；右移 S MiB（1..8）后：

    新起址 = 8 MiB + S MiB（LBA 16384 + 2048·S）
    腾出范围 = [8 MiB, 8 MiB + S MiB)，即新分区正前方的 S MiB

迁移分四个阶段（WAL 逐帧落盘，可断点续搬）：

    1. copy    正文按块号**降序**拷贝（新址与旧址重叠，偏移恰为 256·S 个块，
               降序保证每个源块在被新址写入覆盖前已读取）；每块
               BLOCK_BEGIN → pwrite+fsync → BLOCK_COMMIT；
    2. verify  新址 32 MiB 与搬迁前副本逐字节比对（SHA-256），通过才记 VERIFY 帧；
               **该校验通过之前，主/备两份 GPT 始终保持原起址**；
    3. tables  依次更新主 GPT、备份 GPT：目标分区沿用原编号（表项槽位）、
               原唯一 GUID 与原长度，仅改写起/止 LBA；其余表项逐字节保留。
               每张表“先写表项 fsync、再写头部 fsync”，落盘后记 GPT 帧——
               任一时刻崩溃，盘上至少还有一张完整可识别的表；
    4. validate 像分区工具一样**独立**严格解析两份表：均可识别、交叉引用一致、
               且分区 #2 都指向新址，表项保持性校验通过，才记 COMPLETE 帧，
               页面方报完成。

演练可设置在“只有主表已更新”时自动暂停；此时强停并用原卷重启，WAL 回放会
跳过全部已提交正文块（**分区正文新增写入量为零**），仅补齐另一张表后完成。

持久化文件（都在镜像之外的 DATA_DIR）：
    sample-disk.img          64 MiB 样盘（含 GPT，不计入“镜像之外占用”）
    original-partition.bin   32 MiB 原分区逐字节副本（试读/完成校验基准）
    wal.log                  写前日志（INIT/BLOCK_BEGIN/BLOCK_COMMIT/VERIFY/GPT/COMPLETE）
    footprint.json           跨重启保留的外部占用峰值
"""

from __future__ import annotations

import hashlib
import json
import os
import struct
import threading
import time
import uuid
import zlib
from collections import deque
from dataclasses import dataclass, field
from datetime import datetime
from pathlib import Path
from typing import Any, Callable

# ---------------------------------------------------------------- constants
KiB = 1024
MiB = 1024 * KiB

BLOCK_SIZE = 4 * KiB
DISK_SIZE = 64 * MiB
PART_START = 8 * MiB
PART_LEN = 32 * MiB
PART_END = PART_START + PART_LEN  # 40 MiB
PART_BLOCKS = PART_LEN // BLOCK_SIZE  # 8192
FRONT_BLOCKS = PART_START // BLOCK_SIZE  # 2048
TAIL_LEN = DISK_SIZE - PART_END  # 24 MiB
TAIL_BLOCKS = TAIL_LEN // BLOCK_SIZE  # 6144

MIN_SHIFT_MIB = 1
MAX_SHIFT_MIB = 8
EXTERNAL_LIMIT_BYTES = 36 * MiB  # 镜像之外持久盘占用峰值上限

DISK_NAME = "sample-disk.img"
SNAPSHOT_NAME = "original-partition.bin"
WAL_NAME = "wal.log"
FOOTPRINT_NAME = "footprint.json"

WAL_MAGIC = b"GSBWAL1"
WAL_VERSION = 1

T_INIT = 1
T_BLOCK_BEGIN = 2
T_BLOCK_COMMIT = 3
T_COMPLETE = 4
T_VERIFY = 5
T_GPT = 6
WAL_TYPE_NAMES = {
    T_INIT: "INIT",
    T_BLOCK_BEGIN: "BLOCK_BEGIN",
    T_BLOCK_COMMIT: "BLOCK_COMMIT",
    T_COMPLETE: "COMPLETE",
    T_VERIFY: "VERIFY",
    T_GPT: "GPT",
}

MASK64 = (1 << 64) - 1

# ---------------------------------------------------------------- GPT layout
SECTOR_SIZE = 512
DISK_SECTORS = DISK_SIZE // SECTOR_SIZE  # 131072
GPT_ENTRY_COUNT = 128
GPT_ENTRY_SIZE = 128
GPT_ENTRIES_BYTES = GPT_ENTRY_COUNT * GPT_ENTRY_SIZE  # 16384
GPT_ENTRIES_SECTORS = GPT_ENTRIES_BYTES // SECTOR_SIZE  # 32
GPT_HEADER_LBA = 1
GPT_ENTRIES_LBA = 2
GPT_BACKUP_HEADER_LBA = DISK_SECTORS - 1  # 131071
GPT_BACKUP_ENTRIES_LBA = GPT_BACKUP_HEADER_LBA - GPT_ENTRIES_SECTORS  # 131039
FIRST_USABLE_LBA = GPT_ENTRIES_LBA + GPT_ENTRIES_SECTORS  # 34
LAST_USABLE_LBA = GPT_BACKUP_ENTRIES_LBA - 1  # 131038

GPT_SIGNATURE = b"EFI PART"
GPT_REVISION = 0x00010000
GPT_HEADER_SIZE = 92
GPT_TYPE_LINUX_FS = "0fc63daf-8483-4772-8e79-3d69d8477de4"  # Linux filesystem data
GPT_FORMAT_TAG = "gpt-v1"
GPT_LABELS = {"primary": "主 GPT", "backup": "备份 GPT"}

PART_START_LBA = PART_START // SECTOR_SIZE  # 16384
PART_SECTORS = PART_LEN // SECTOR_SIZE  # 65536
PART_END_LBA = PART_START_LBA + PART_SECTORS - 1  # 81919
TARGET_INDEX = 1  # 待迁分区在表项数组中的槽位（分区编号 = 槽位 + 1 = 2）

FRONT_FIRST_LBA = FIRST_USABLE_LBA  # 34
FRONT_LAST_LBA = PART_START_LBA - 1  # 16383
TAIL_FIRST_LBA = 60 * MiB // SECTOR_SIZE  # 122880（60 MiB）
TAIL_LAST_LBA = 62 * MiB // SECTOR_SIZE - 1  # 126975（62 MiB 前一扇区）

FRONT_PART_NAME = "front-expand"
TARGET_PART_NAME = "payload32"
TAIL_PART_NAME = "tail-anchor"


class MigrationError(RuntimeError):
    """迁移过程中的可预期错误（校验失败等）。"""


class Cancelled(Exception):
    """重置请求取消了迁移工作线程。"""


class GptError(RuntimeError):
    """GPT 解析/校验失败（分区工具视角的“不可识别”）。"""


def now_iso() -> str:
    return datetime.now().astimezone().isoformat(timespec="seconds")


def fmt_bytes(n: int) -> str:
    """人类可读字节数。"""
    if n is None:
        return "-"
    if n >= MiB:
        return f"{n / MiB:.3f} MiB ({n:,} B)"
    if n >= KiB:
        return f"{n / KiB:.1f} KiB ({n:,} B)"
    return f"{n} B"


# ---------------------------------------------------------------- GPT helpers
def _deterministic_guid(label: str) -> str:
    """由标签确定性地生成 GUID（UUIDv5 风格位），整套样盘可逐字节复现。"""
    h = bytearray(hashlib.sha256(f"GSB-GPT-v1:{label}".encode("ascii")).digest()[:16])
    h[6] = (h[6] & 0x0F) | 0x50  # version 5
    h[8] = (h[8] & 0x3F) | 0x80  # RFC 4122 variant
    return str(uuid.UUID(bytes=bytes(h)))


DISK_GUID = _deterministic_guid("disk")
FRONT_PART_GUID = _deterministic_guid(f"part:{FRONT_PART_NAME}")
TARGET_PART_GUID = _deterministic_guid(f"part:{TARGET_PART_NAME}")
TAIL_PART_GUID = _deterministic_guid(f"part:{TAIL_PART_NAME}")


def base_partitions() -> list[dict[str, Any]]:
    """样盘初始 GPT 表项（确定性；目标分区 #2 位于原起址 8 MiB）。"""
    return [
        {
            "index": 0,
            "name": FRONT_PART_NAME,
            "type_guid": GPT_TYPE_LINUX_FS,
            "unique_guid": FRONT_PART_GUID,
            "first_lba": FRONT_FIRST_LBA,
            "last_lba": FRONT_LAST_LBA,
            "attrs": 0,
        },
        {
            "index": TARGET_INDEX,
            "name": TARGET_PART_NAME,
            "type_guid": GPT_TYPE_LINUX_FS,
            "unique_guid": TARGET_PART_GUID,
            "first_lba": PART_START_LBA,
            "last_lba": PART_END_LBA,
            "attrs": 0,
        },
        {
            "index": 2,
            "name": TAIL_PART_NAME,
            "type_guid": GPT_TYPE_LINUX_FS,
            "unique_guid": TAIL_PART_GUID,
            "first_lba": TAIL_FIRST_LBA,
            "last_lba": TAIL_LAST_LBA,
            "attrs": 0,
        },
    ]


def moved_partitions(new_first_lba: int) -> list[dict[str, Any]]:
    """右移后的表项：目标分区沿用原槽位/名称/类型/唯一 GUID/属性与长度，仅平移 LBA。"""
    parts = base_partitions()
    target = parts[TARGET_INDEX]
    length = target["last_lba"] - target["first_lba"]
    target["first_lba"] = new_first_lba
    target["last_lba"] = new_first_lba + length
    return parts


def _guid_bytes(guid: str) -> bytes:
    """GPT 磁盘格式：GUID 前三个字段小端（mixed-endian）。"""
    return uuid.UUID(guid).bytes_le


def build_entries_bytes(parts: list[dict[str, Any]]) -> bytes:
    """生成 128×128 B 表项数组（未用项全零）。"""
    buf = bytearray(GPT_ENTRIES_BYTES)
    for p in parts:
        off = int(p["index"]) * GPT_ENTRY_SIZE
        struct.pack_into("<16s", buf, off, _guid_bytes(p["type_guid"]))
        struct.pack_into("<16s", buf, off + 16, _guid_bytes(p["unique_guid"]))
        struct.pack_into("<QQQ", buf, off + 32, int(p["first_lba"]), int(p["last_lba"]), int(p["attrs"]))
        name = str(p["name"]).encode("utf-16-le")[:72]
        buf[off + 56 : off + 56 + len(name)] = name
    return bytes(buf)


def build_gpt_header(*, my_lba: int, alternate_lba: int, entries_lba: int, entries_crc: int) -> bytes:
    """生成一个 GPT 头（占满一扇区，有效载荷 92 B）。"""
    h = bytearray(SECTOR_SIZE)
    h[0:8] = GPT_SIGNATURE
    struct.pack_into("<I", h, 8, GPT_REVISION)
    struct.pack_into("<I", h, 12, GPT_HEADER_SIZE)
    # offset 16: CRC32，先置 0 再回填
    struct.pack_into("<I", h, 20, 0)  # reserved
    struct.pack_into("<Q", h, 24, my_lba)
    struct.pack_into("<Q", h, 32, alternate_lba)
    struct.pack_into("<Q", h, 40, FIRST_USABLE_LBA)
    struct.pack_into("<Q", h, 48, LAST_USABLE_LBA)
    h[56:72] = _guid_bytes(DISK_GUID)
    struct.pack_into("<Q", h, 72, entries_lba)
    struct.pack_into("<I", h, 80, GPT_ENTRY_COUNT)
    struct.pack_into("<I", h, 84, GPT_ENTRY_SIZE)
    struct.pack_into("<I", h, 88, entries_crc)
    crc = zlib.crc32(bytes(h[:GPT_HEADER_SIZE])) & 0xFFFFFFFF
    struct.pack_into("<I", h, 16, crc)
    return bytes(h)


def build_protective_mbr() -> bytes:
    m = bytearray(SECTOR_SIZE)
    m[446 + 4] = 0xEE  # GPT protective partition type
    struct.pack_into("<I", m, 446 + 8, 1)  # start LBA
    struct.pack_into("<I", m, 446 + 12, min(DISK_SECTORS - 1, 0xFFFFFFFF))
    m[510] = 0x55
    m[511] = 0xAA
    return bytes(m)


def gpt_structures(parts: list[dict[str, Any]]) -> dict[str, Any]:
    """由表项列表生成整盘 GPT 结构（MBR/主头/备头/表项字节/CRC）。"""
    entries = build_entries_bytes(parts)
    ecrc = zlib.crc32(entries) & 0xFFFFFFFF
    return {
        "entries_bytes": entries,
        "entries_crc32": ecrc,
        "mbr": build_protective_mbr(),
        "primary_header": build_gpt_header(
            my_lba=GPT_HEADER_LBA,
            alternate_lba=GPT_BACKUP_HEADER_LBA,
            entries_lba=GPT_ENTRIES_LBA,
            entries_crc=ecrc,
        ),
        "backup_header": build_gpt_header(
            my_lba=GPT_BACKUP_HEADER_LBA,
            alternate_lba=GPT_HEADER_LBA,
            entries_lba=GPT_BACKUP_ENTRIES_LBA,
            entries_crc=ecrc,
        ),
    }


def write_gpt_to_image(fd: int, parts: list[dict[str, Any]]) -> None:
    """把完整 GPT（MBR + 主表 + 备表）写入镜像 fd（用于建盘）。"""
    s = gpt_structures(parts)
    os.pwrite(fd, s["mbr"], 0)
    os.pwrite(fd, s["primary_header"], GPT_HEADER_LBA * SECTOR_SIZE)
    os.pwrite(fd, s["entries_bytes"], GPT_ENTRIES_LBA * SECTOR_SIZE)
    os.pwrite(fd, s["entries_bytes"], GPT_BACKUP_ENTRIES_LBA * SECTOR_SIZE)
    os.pwrite(fd, s["backup_header"], GPT_BACKUP_HEADER_LBA * SECTOR_SIZE)


# ---------------------------------------------------------------- GPT parsing（分区工具视角）
def _parse_header_bytes(raw: bytes, expect_lba: int) -> dict[str, Any]:
    if raw[:8] != GPT_SIGNATURE:
        raise GptError("签名缺失（不是 'EFI PART'）")
    revision, hsize, hcrc, _reserved = struct.unpack_from("<IIII", raw, 8)
    if revision >> 16 != 1:
        raise GptError(f"GPT 修订号异常：0x{revision:08x}")
    if not (GPT_HEADER_SIZE <= hsize <= SECTOR_SIZE):
        raise GptError(f"头部长度字段异常：{hsize}")
    body = bytearray(raw[:hsize])
    struct.pack_into("<I", body, 16, 0)
    if (zlib.crc32(bytes(body)) & 0xFFFFFFFF) != hcrc:
        raise GptError("GPT 头 CRC32 校验失败")
    my_lba, alternate_lba, first_usable, last_usable = struct.unpack_from("<QQQQ", raw, 24)
    if my_lba != expect_lba:
        raise GptError(f"my_lba={my_lba} 与所在 LBA {expect_lba} 不符")
    disk_guid = str(uuid.UUID(bytes_le=bytes(raw[56:72])))
    entries_lba, count, esize, ecrc = struct.unpack_from("<QIII", raw, 72)
    if count != GPT_ENTRY_COUNT or esize != GPT_ENTRY_SIZE:
        raise GptError(f"表项规格异常：{count} 项 × {esize} B")
    return {
        "my_lba": my_lba,
        "alternate_lba": alternate_lba,
        "first_usable_lba": first_usable,
        "last_usable_lba": last_usable,
        "disk_guid": disk_guid,
        "entries_lba": entries_lba,
        "entry_count": count,
        "entry_size": esize,
        "entries_crc32": ecrc,
        "header_crc32": hcrc,
    }


def _parse_entries_bytes(raw: bytes, expect_crc: int) -> list[dict[str, Any]]:
    if (zlib.crc32(raw) & 0xFFFFFFFF) != expect_crc:
        raise GptError("表项数组 CRC32 校验失败")
    entries: list[dict[str, Any]] = []
    for i in range(GPT_ENTRY_COUNT):
        e = raw[i * GPT_ENTRY_SIZE : (i + 1) * GPT_ENTRY_SIZE]
        if e[:16] == b"\x00" * 16:
            continue
        first, last, attrs = struct.unpack_from("<QQQ", e, 32)
        name = e[56:].decode("utf-16-le", errors="replace").rstrip("\x00")
        entries.append(
            {
                "index": i,
                "number": i + 1,
                "type_guid": str(uuid.UUID(bytes_le=e[0:16])),
                "unique_guid": str(uuid.UUID(bytes_le=e[16:32])),
                "first_lba": first,
                "last_lba": last,
                "sectors": last - first + 1,
                "attrs": attrs,
                "name": name,
                "first_bytes": first * SECTOR_SIZE,
                "first_mib": round(first * SECTOR_SIZE / MiB, 4),
            }
        )
    return entries


def _parse_one_table(f, which: str) -> dict[str, Any]:
    """严格解析一份 GPT（头 + 表项），任何一项不符即视为“分区工具不可识别”。"""
    if which == "primary":
        h_lba, e_lba, alt = GPT_HEADER_LBA, GPT_ENTRIES_LBA, GPT_BACKUP_HEADER_LBA
    else:
        h_lba, e_lba, alt = GPT_BACKUP_HEADER_LBA, GPT_BACKUP_ENTRIES_LBA, GPT_HEADER_LBA
    try:
        f.seek(h_lba * SECTOR_SIZE)
        raw_h = f.read(SECTOR_SIZE)
        if len(raw_h) != SECTOR_SIZE:
            raise GptError(f"LBA {h_lba} 读取不足一扇区")
        h = _parse_header_bytes(raw_h, h_lba)
        if h["alternate_lba"] != alt:
            raise GptError(f"alternate_lba={h['alternate_lba']} 应指向 LBA {alt}")
        if h["entries_lba"] != e_lba:
            raise GptError(f"表项 LBA={h['entries_lba']} 应为 {e_lba}")
        f.seek(e_lba * SECTOR_SIZE)
        raw_e = f.read(GPT_ENTRIES_BYTES)
        if len(raw_e) != GPT_ENTRIES_BYTES:
            raise GptError("表项数组读取短少")
        entries = _parse_entries_bytes(raw_e, h["entries_crc32"])
        for e in entries:
            if e["first_lba"] < h["first_usable_lba"] or e["last_lba"] > h["last_usable_lba"]:
                raise GptError(f"分区 #{e['number']} 起止 LBA 越出可用范围")
            if e["first_lba"] > e["last_lba"]:
                raise GptError(f"分区 #{e['number']} 起止 LBA 倒置")
        return {
            "which": which,
            "valid": True,
            "error": None,
            "my_lba": h["my_lba"],
            "alternate_lba": h["alternate_lba"],
            "entries_lba": h["entries_lba"],
            "disk_guid": h["disk_guid"],
            "header_crc32": f"{h['header_crc32']:08x}",
            "entries_crc32": f"{h['entries_crc32']:08x}",
            "entries": entries,
        }
    except (GptError, OSError, struct.error, ValueError) as exc:
        return {"which": which, "valid": False, "error": str(exc), "entries": []}


def parse_gpt(path: Path) -> dict[str, Any]:
    """独立解析主/备两份 GPT（各自单独校验，互不依赖）。"""
    with open(path, "rb") as f:
        f.seek(0)
        mbr = f.read(SECTOR_SIZE)
        protective = (
            len(mbr) == SECTOR_SIZE
            and mbr[510:512] == b"\x55\xaa"
            and mbr[446 + 4] == 0xEE
        )
        primary = _parse_one_table(f, "primary")
        backup = _parse_one_table(f, "backup")
    both = primary["valid"] and backup["valid"]
    consistent = bool(
        both
        and primary["alternate_lba"] == backup["my_lba"]
        and backup["alternate_lba"] == primary["my_lba"]
        and primary["disk_guid"] == backup["disk_guid"]
    )
    return {
        "protective_mbr": protective,
        "primary": primary,
        "backup": backup,
        "both_valid": both,
        "consistent": consistent,
    }


def preservation_report(entries_bytes_now: bytes, new_first_lba: int) -> dict[str, Any]:
    """对照初始表项，核验“目标分区沿用原编号/标识/长度，其他表项保留原值”。"""
    orig = build_entries_bytes(base_partitions())
    sz = GPT_ENTRY_SIZE
    i = TARGET_INDEX
    now_t = entries_bytes_now[i * sz : (i + 1) * sz]
    orig_t = orig[i * sz : (i + 1) * sz]
    guid_ok = now_t[0:32] == orig_t[0:32]  # 类型 GUID + 唯一 GUID 原样
    attrs_name_ok = now_t[48:128] == orig_t[48:128]  # 属性与名称原样
    first_now, last_now = struct.unpack_from("<QQ", now_t, 32)
    first_orig, last_orig = struct.unpack_from("<QQ", orig_t, 32)
    length_ok = (last_now - first_now) == (last_orig - first_orig) == (PART_SECTORS - 1)
    lba_ok = first_now == new_first_lba and last_now == new_first_lba + PART_SECTORS - 1
    others_ok = all(
        entries_bytes_now[j * sz : (j + 1) * sz] == orig[j * sz : (j + 1) * sz]
        for j in range(GPT_ENTRY_COUNT)
        if j != i
    )
    return {
        "number": guid_ok,  # 仍在原槽位（编号 2）且标识未变
        "guid": guid_ok,
        "length": length_ok and lba_ok,
        "attrs_name": attrs_name_ok,
        "others": others_ok,
        "ok": guid_ok and attrs_name_ok and length_ok and lba_ok and others_ok,
    }


# ---------------------------------------------------------------- sample data
def gen_block(seed: int, tag: str, index: int) -> bytes:
    """生成一个 4 KiB 确定性样块：头部带身份信息，其余为 splitmix64 伪随机流。

    同样的 (seed, tag, index) 永远得到同样的字节，便于逐块核对与覆盖识别。
    """
    buf = bytearray(BLOCK_SIZE)
    x = seed & MASK64
    for off in range(64, BLOCK_SIZE, 8):
        x = (x + 0x9E3779B97F4A7C15) & MASK64
        z = x
        z = ((z ^ (z >> 30)) * 0xBF58476D1CE4E5B9) & MASK64
        z = ((z ^ (z >> 27)) * 0x94D049BB133111EB) & MASK64
        z ^= z >> 31
        struct.pack_into("<Q", buf, off, z)
    tag_b = tag.encode("ascii")[:8].ljust(8, b"\x00")
    buf[0:32] = struct.pack("<8s8sQQ", b"GSBDISK1", tag_b, seed & MASK64, index & MASK64)
    ident = f"GSB-MOVE|{tag}|{index:06d}|4K".encode("ascii")
    buf[32 : 32 + len(ident)] = ident
    return bytes(buf)


def build_sample(data_dir: Path, emit: Callable[[str, str], None] | None = None) -> dict[str, Any]:
    """重建 64 MiB 样盘（含主/备 GPT）与 32 MiB 原分区副本。返回文件信息。"""
    data_dir.mkdir(parents=True, exist_ok=True)
    disk_path = data_dir / DISK_NAME
    snap_path = data_dir / SNAPSHOT_NAME

    def log(level: str, msg: str) -> None:
        if emit:
            emit(level, msg)

    log("info", f"生成样盘 {DISK_NAME}（{DISK_SIZE // MiB} MiB，含主/备 GPT）…")
    # 先写临时文件再原子替换，避免中途被杀留下半截样盘
    tmp_disk = data_dir / (DISK_NAME + ".tmp")
    with open(tmp_disk, "wb") as f:
        for a in range(FRONT_BLOCKS):
            f.write(gen_block(0x100000000 + a, "FRONT", a))
        for b in range(PART_BLOCKS):
            f.write(gen_block(0x200000000 + b, "PART", b))
        for t in range(TAIL_BLOCKS):
            f.write(gen_block(0x300000000 + t, "TAIL", t))
        f.flush()
        # 写入保护性 MBR + 主/备 GPT（目标分区 #2 指向原起址 8 MiB）
        write_gpt_to_image(f.fileno(), base_partitions())
        f.flush()
        os.fsync(f.fileno())
    os.replace(tmp_disk, disk_path)
    log(
        "info",
        f"GPT 已写入：3 个分区表项（#1 {FRONT_PART_NAME} LBA {FRONT_FIRST_LBA}..{FRONT_LAST_LBA}、"
        f"#2 {TARGET_PART_NAME} LBA {PART_START_LBA}..{PART_END_LBA}、#3 {TAIL_PART_NAME} "
        f"LBA {TAIL_FIRST_LBA}..{TAIL_LAST_LBA}），盘 GUID {DISK_GUID}",
    )

    log("info", f"提取原分区副本 {SNAPSHOT_NAME}（{PART_LEN // MiB} MiB，偏移 {PART_START // MiB} MiB）…")
    tmp_snap = data_dir / (SNAPSHOT_NAME + ".tmp")
    h = hashlib.sha256()
    with open(disk_path, "rb") as src, open(tmp_snap, "wb") as dst:
        src.seek(PART_START)
        remaining = PART_LEN
        while remaining > 0:
            chunk = src.read(min(1 << 20, remaining))
            if not chunk:
                raise MigrationError("样盘分区读取短少")
            h.update(chunk)
            dst.write(chunk)
            remaining -= len(chunk)
        dst.flush()
        os.fsync(dst.fileno())
    os.replace(tmp_snap, snap_path)
    return {
        "disk_bytes": disk_path.stat().st_size,
        "snapshot_bytes": snap_path.stat().st_size,
        "part_sha256": h.hexdigest(),
    }


def sha256_file(path: Path, chunk: int = 1 << 20) -> str:
    h = hashlib.sha256()
    with open(path, "rb") as f:
        while True:
            b = f.read(chunk)
            if not b:
                break
            h.update(b)
    return h.hexdigest()


# ---------------------------------------------------------------- WAL
class WalLog:
    """追加式写前日志，帧格式：u32 frame_len | u32 type | u32 payload_len | payload | u32 crc32。

    frame_len 覆盖 type+payload_len+payload+crc（即前缀之后的全部字节）。
    每个帧 append 后 flush + fsync；回放遇到残缺/CRC 错误的尾帧即停止。
    """

    def __init__(self, path: Path):
        self.path = Path(path)

    def create(self, init: dict[str, Any]) -> None:
        with open(self.path, "wb") as f:
            f.write(WAL_MAGIC + struct.pack("<H", WAL_VERSION))
            self._write_frame(f, T_INIT, json.dumps(init, separators=(",", ":"), sort_keys=True).encode())
            f.flush()
            os.fsync(f.fileno())

    def append(self, ftype: int, payload: dict[str, Any]) -> None:
        data = json.dumps(payload, separators=(",", ":"), sort_keys=True).encode("utf-8")
        with open(self.path, "ab") as f:
            self._write_frame(f, ftype, data)
            f.flush()
            os.fsync(f.fileno())

    @staticmethod
    def _write_frame(f, ftype: int, payload: bytes) -> None:
        body = struct.pack("<II", ftype, len(payload)) + payload
        crc = zlib.crc32(body) & 0xFFFFFFFF
        f.write(struct.pack("<I", len(body) + 4) + body + struct.pack("<I", crc))


@dataclass
class WalReplay:
    exists: bool = False
    init: dict[str, Any] | None = None
    begins: dict[int, int] = field(default_factory=dict)  # block -> crc32
    commits: list[dict[str, Any]] = field(default_factory=list)  # [{b, bytes}]
    verify: dict[str, Any] | None = None
    gpt_done: set[str] = field(default_factory=set)  # {"primary","backup"} 子集
    complete: dict[str, Any] | None = None
    frame_counts: dict[str, int] = field(default_factory=dict)  # 按类型名统计
    valid_bytes: int = 0
    torn_tail: bool = False
    corrupt: bool = False

    @property
    def committed_blocks(self) -> set[int]:
        return {int(c["b"]) for c in self.commits}

    @property
    def write_bytes_total(self) -> int:
        return sum(int(c.get("bytes", BLOCK_SIZE)) for c in self.commits)


def replay_wal(path: Path) -> WalReplay:
    p = Path(path)
    r = WalReplay(exists=p.exists())
    if not p.exists():
        return r
    raw = p.read_bytes()
    if len(raw) < len(WAL_MAGIC) + 2 or raw[: len(WAL_MAGIC)] != WAL_MAGIC:
        r.corrupt = True
        return r
    pos = len(WAL_MAGIC) + 2  # magic + version u16
    while pos < len(raw):
        if pos + 4 > len(raw):
            r.torn_tail = True
            break
        (frame_len,) = struct.unpack_from("<I", raw, pos)
        if frame_len < 12 or pos + 4 + frame_len > len(raw):
            r.torn_tail = True
            break
        frame = raw[pos + 4 : pos + 4 + frame_len]
        body, crc_bytes = frame[:-4], frame[-4:]
        (crc_stored,) = struct.unpack("<I", crc_bytes)
        if (zlib.crc32(body) & 0xFFFFFFFF) != crc_stored:
            r.corrupt = True
            break
        ftype, plen = struct.unpack_from("<II", body, 0)
        payload = body[8 : 8 + plen]
        try:
            obj = json.loads(payload.decode("utf-8"))
        except (UnicodeDecodeError, json.JSONDecodeError):
            r.corrupt = True
            break
        r.frame_counts[WAL_TYPE_NAMES.get(ftype, f"TYPE{ftype}")] = (
            r.frame_counts.get(WAL_TYPE_NAMES.get(ftype, f"TYPE{ftype}"), 0) + 1
        )
        if ftype == T_INIT:
            r.init = obj
        elif ftype == T_BLOCK_BEGIN:
            r.begins[int(obj["b"])] = int(obj.get("crc", 0))
        elif ftype == T_BLOCK_COMMIT:
            r.commits.append({"b": int(obj["b"]), "bytes": int(obj.get("bytes", BLOCK_SIZE))})
        elif ftype == T_VERIFY:
            r.verify = obj
        elif ftype == T_GPT:
            which = str(obj.get("which", ""))
            if which in ("primary", "backup"):
                r.gpt_done.add(which)
        elif ftype == T_COMPLETE:
            r.complete = obj
        pos += 4 + frame_len
        r.valid_bytes = pos
    return r


def truncate_wal_tail(path: Path, valid_bytes: int) -> None:
    with open(path, "r+b") as f:
        f.truncate(valid_bytes)
        f.flush()
        os.fsync(f.fileno())


def count_wal_frames(path: Path) -> int:
    """只沿帧长度字段行走，统计完整帧数量（不解析 JSON/CRC，供页面高频轮询）。"""
    p = Path(path)
    if not p.exists():
        return 0
    raw = p.read_bytes()
    if len(raw) < len(WAL_MAGIC) + 2 or raw[: len(WAL_MAGIC)] != WAL_MAGIC:
        return 0
    pos = len(WAL_MAGIC) + 2
    count = 0
    while pos + 4 <= len(raw):
        (frame_len,) = struct.unpack_from("<I", raw, pos)
        if frame_len < 12 or pos + 4 + frame_len > len(raw):
            break
        count += 1
        pos += 4 + frame_len
    return count


# ---------------------------------------------------------------- footprint
class FootprintSampler(threading.Thread):
    """每 0.25 s 统计 DATA_DIR 内除样盘镜像外的持久文件占用，并记录峰值。"""

    def __init__(self, data_dir: Path, exclude: set[str] | None = None):
        super().__init__(name="footprint-sampler", daemon=True)
        self.dir = Path(data_dir)
        # 样盘镜像本体及其原子替换临时文件（sample-disk.img.tmp）都属于“镜像”，
        # 不计入“镜像之外的持久盘占用”。
        self.exclude_names = exclude or {DISK_NAME}
        self._exclude_prefixes = (DISK_NAME + ".",)
        self._stop = threading.Event()
        self._lock = threading.Lock()
        self.current = {"apparent": 0, "allocated": 0, "files": []}
        self.peak_apparent = 0
        self.peak_allocated = 0
        self._stats_path = self.dir / FOOTPRINT_NAME
        self._load_peak()

    def _load_peak(self) -> None:
        try:
            obj = json.loads(self._stats_path.read_text())
            self.peak_apparent = int(obj.get("peak_apparent", 0))
            self.peak_allocated = int(obj.get("peak_allocated", 0))
        except (FileNotFoundError, json.JSONDecodeError, OSError):
            pass

    def reset_peak(self) -> None:
        with self._lock:
            self.peak_apparent = 0
            self.peak_allocated = 0
            self.current = {"apparent": 0, "allocated": 0, "files": []}
        try:
            self._stats_path.unlink()
        except FileNotFoundError:
            pass

    def measure(self) -> dict[str, Any]:
        files: list[dict[str, Any]] = []
        apparent = allocated = 0
        for p in sorted(self.dir.rglob("*")):
            try:
                if not p.is_file():
                    continue
                if p.name in self.exclude_names or any(
                    p.name.startswith(pref) for pref in self._exclude_prefixes
                ):
                    continue
                st = p.stat()
            except (FileNotFoundError, OSError):
                continue
            size = st.st_size
            blocks = st.st_blocks * 512
            apparent += size
            allocated += blocks
            files.append({"name": p.relative_to(self.dir).as_posix(), "size": size, "allocated": blocks})
        return {"apparent": apparent, "allocated": allocated, "files": files}

    def run(self) -> None:
        while not self._stop.wait(0.25):
            m = self.measure()
            persist = False
            with self._lock:
                self.current = m
                if m["apparent"] > self.peak_apparent:
                    self.peak_apparent = m["apparent"]
                    persist = True
                if m["allocated"] > self.peak_allocated:
                    self.peak_allocated = m["allocated"]
                    persist = True
                peak_a, peak_al = self.peak_apparent, self.peak_allocated
            if persist:
                self._persist_peak(peak_a, peak_al)

    def _persist_peak(self, apparent: int, allocated: int) -> None:
        tmp = self._stats_path.with_suffix(".json.tmp")
        try:
            tmp.write_text(
                json.dumps(
                    {"peak_apparent": apparent, "peak_allocated": allocated, "updated_at": now_iso()},
                    ensure_ascii=False,
                )
            )
            os.replace(tmp, self._stats_path)
        except OSError:
            pass

    def stop(self) -> None:
        self._stop.set()

    def snapshot(self) -> dict[str, Any]:
        with self._lock:
            return {
                "current_apparent": self.current["apparent"],
                "current_allocated": self.current["allocated"],
                "peak_apparent": self.peak_apparent,
                "peak_allocated": self.peak_allocated,
                "limit_bytes": EXTERNAL_LIMIT_BYTES,
                "within_limit": self.peak_allocated <= EXTERNAL_LIMIT_BYTES
                and self.peak_apparent <= EXTERNAL_LIMIT_BYTES,
                "files": list(self.current["files"]),
            }


# ---------------------------------------------------------------- engine
class Engine:
    """迁移状态机 + 后台工作线程。Flask 多线程下所有状态访问都经锁保护。"""

    def __init__(self, data_dir: str | Path, auto_resume: bool = True, resume_interval_ms: int = 0):
        self.dir = Path(data_dir)
        self.dir.mkdir(parents=True, exist_ok=True)
        self.disk_path = self.dir / DISK_NAME
        self.snapshot_path = self.dir / SNAPSHOT_NAME
        self.wal_path = self.dir / WAL_NAME
        self.auto_resume = auto_resume
        self.resume_interval_ms = max(0, int(resume_interval_ms))

        self.lock = threading.RLock()
        self.state = "booting"  # booting|ready|running|paused|recovering|done|error
        self.error: str | None = None
        self.bootstrapping = True
        self.part_sha256: str | None = None

        self.run: dict[str, Any] | None = None
        self.result: dict[str, Any] | None = None
        self.recovery_info: dict[str, Any] | None = None

        self.events: deque[dict[str, str]] = deque(maxlen=200)
        self._seq = 0

        self.cancel_event = threading.Event()
        self.gate = threading.Event()
        self.gate.set()  # set = 允许搬运；clear = 暂停在块/阶段边界

        self.worker: threading.Thread | None = None
        self.sampler = FootprintSampler(self.dir)
        self.sampler.start()

        self._snap_fd: int | None = None
        self._ro_disk_fd: int | None = None

        threading.Thread(target=self._bootstrap, name="bootstrap", daemon=True).start()

    # ------------------------------------------------------------ events
    def emit(self, level: str, msg: str) -> None:
        with self.lock:
            self._seq += 1
            self.events.append(
                {"seq": self._seq, "time": time.strftime("%H:%M:%S"), "level": level, "msg": msg}
            )

    def recent_events(self, limit: int = 80) -> list[dict[str, str]]:
        with self.lock:
            return list(self.events)[-limit:][::-1]

    # ------------------------------------------------------------ bootstrap / recovery
    def _unlink_wal(self) -> None:
        try:
            self.wal_path.unlink()
        except FileNotFoundError:
            pass

    def _bootstrap(self) -> None:
        try:
            self.emit("info", f"服务启动，数据目录 {self.dir}；检查样盘 GPT 并回放写前日志…")
            replay = replay_wal(self.wal_path)
            if replay.corrupt:
                raise MigrationError("wal.log 校验失败（损坏），请重置演练环境")
            if replay.torn_tail and replay.valid_bytes > 0:
                truncate_wal_tail(self.wal_path, replay.valid_bytes)
                self.emit("warn", f"WAL 末尾存在残缺帧，已截断到 {replay.valid_bytes} 字节")

            if replay.init is not None and replay.init.get("disk_format") != GPT_FORMAT_TAG:
                self.emit("warn", "检测到旧格式（无 GPT）的 WAL，已丢弃；将重建带主/备 GPT 的样盘")
                self._unlink_wal()
                replay = WalReplay()

            need_sample = not self.disk_path.exists() or not self.snapshot_path.exists()
            if not need_sample:
                gpt_now = parse_gpt(self.disk_path)
                if not (gpt_now["primary"]["valid"] or gpt_now["backup"]["valid"]):
                    self.emit("warn", "样盘主/备 GPT 均不可识别（旧格式或已损坏），重建带 GPT 的样盘")
                    need_sample = True
                    if replay.init is not None:
                        self.emit("warn", "放弃旧布局迁移的 WAL，重新开始")
                        self._unlink_wal()
                        replay = WalReplay()
            if need_sample:
                info = build_sample(self.dir, self.emit)
                self.part_sha256 = info["part_sha256"]
            else:
                self.part_sha256 = sha256_file(self.snapshot_path)
            self._snap_fd = os.open(self.snapshot_path, os.O_RDONLY)
            self._ro_disk_fd = os.open(self.disk_path, os.O_RDONLY)

            if replay.init is not None and replay.complete is None:
                committed = replay.committed_blocks
                in_flight = sorted(set(replay.begins) - committed)
                init = replay.init
                self.recovery_info = {
                    "run_id": init.get("run_id"),
                    "shift_mib": init.get("shift_mib"),
                    "replayed_committed_blocks": len(committed),
                    "in_flight_blocks": in_flight[:16],
                    "in_flight_count": len(in_flight),
                    "wal_write_bytes": replay.write_bytes_total,
                    "verify_done": replay.verify is not None,
                    "gpt_tables_updated": sorted(replay.gpt_done),
                    "frame_counts": dict(replay.frame_counts),
                    "torn_tail": replay.torn_tail,
                    "wal_bytes": self.wal_path.stat().st_size if self.wal_path.exists() else 0,
                }
                self._adopt_run(init, replay, recovered=True)
                self.state = "recovering"
                self.emit(
                    "warn",
                    f"发现未完成迁移（右移 {init.get('shift_mib')} MiB）：WAL 已提交 "
                    f"{len(committed)}/{PART_BLOCKS} 块，在飞 {len(in_flight)} 块，"
                    f"字节校验{'已' if replay.verify else '未'}完成，"
                    f"GPT 已更新 {len(replay.gpt_done)}/2 份",
                )
                if self.auto_resume:
                    self.emit(
                        "info",
                        "AUTO_RESUME=true：按 WAL 续搬——跳过已提交正文块（新增正文写入为 0 的部分），"
                        "补齐未完成的校验/GPT 表更新",
                    )
                    self._spawn_worker()
                else:
                    self.state = "paused"
                    self.emit("info", "已按 WAL 恢复进度，点击“继续”开始续搬")
            elif replay.complete is not None:
                self.result = dict(replay.complete)
                S = int(replay.complete["shift_mib"])
                self.run = {
                    "run_id": replay.complete.get("run_id"),
                    "shift_mib": S,
                    "shift_blocks": S * 256,
                    "new_start": PART_START + S * MiB,
                    "interval_ms": 0,
                    "auto_pause_after": None,
                    "pause_after_first_table": False,
                    "total_blocks": PART_BLOCKS,
                    "committed_set": set(range(PART_BLOCKS)),
                    "write_bytes": PART_LEN,
                    "current_block": None,
                    "newly_copied": 0,
                    "recovered": True,
                    "phase": "done",
                    "verify_done": True,
                    "verify_sha256": replay.complete.get("new_sha256"),
                    "gpt_done": {"primary", "backup"},
                    "started_at": replay.complete.get("finished_at"),
                    "paused_at": None,
                    "finished_at": replay.complete.get("finished_at"),
                }
                self.state = "done"
                self.emit("success", "WAL 记录迁移已完成：新址字节一致，主/备 GPT 均指向新址")
            else:
                self.state = "ready"
                self.emit(
                    "success",
                    f"样盘就绪：主/备 GPT 已生成（盘 GUID {DISK_GUID[:13]}…）；"
                    f"待迁分区 #2 位于 8 MiB..40 MiB（8192 个 4 KiB 块）",
                )
        except Exception as exc:  # noqa: BLE001 - 启动失败要在页面可见
            with self.lock:
                self.state = "error"
                self.error = f"{type(exc).__name__}: {exc}"
            self.emit("error", f"启动/恢复失败：{self.error}")
        finally:
            self.bootstrapping = False

    def _adopt_run(self, init: dict[str, Any], replay: WalReplay, recovered: bool) -> None:
        S = int(init["shift_mib"])
        self.run = {
            "run_id": init.get("run_id"),
            "shift_mib": S,
            "shift_blocks": S * 256,
            "new_start": PART_START + S * MiB,
            "interval_ms": int(init.get("interval_ms", 0)),
            "auto_pause_after": None,  # 续搬不再自动暂停
            "pause_after_first_table": False,  # 恢复后一次性补齐两份 GPT
            "total_blocks": PART_BLOCKS,
            "committed_set": set(replay.committed_blocks),
            "write_bytes": replay.write_bytes_total,
            "current_block": None,
            "newly_copied": 0,
            "recovered": recovered,
            "phase": "copy",
            "verify_done": replay.verify is not None,
            "verify_sha256": (replay.verify or {}).get("new_sha256"),
            "gpt_done": set(replay.gpt_done),
            "started_at": init.get("created_at"),
            "paused_at": None,
            "finished_at": None,
        }

    # ------------------------------------------------------------ control
    def _require_booted(self) -> None:
        if self.bootstrapping:
            raise MigrationError("环境正在初始化，请稍候再试")

    def _spawn_worker(self) -> None:
        """启动迁移工作线程（全新开始或 WAL 恢复续搬共用）。"""
        self.cancel_event.clear()
        self.gate.set()
        self.worker = threading.Thread(target=self._worker, name="migration-worker", daemon=True)
        self.worker.start()

    def start(
        self,
        shift_mib: int,
        interval_ms: int = 0,
        auto_pause_after: int | None = None,
        pause_after_first_table: bool = False,
    ) -> dict[str, Any]:
        self._require_booted()
        if isinstance(shift_mib, bool) or not isinstance(shift_mib, int):
            raise MigrationError("右移量必须是整数 MiB")
        if not (MIN_SHIFT_MIB <= shift_mib <= MAX_SHIFT_MIB):
            raise MigrationError(f"右移量须在 {MIN_SHIFT_MIB}~{MAX_SHIFT_MIB} MiB 之间（整 MiB）")
        interval_ms = max(0, min(10_000, int(interval_ms)))
        if auto_pause_after is not None:
            if isinstance(auto_pause_after, bool) or not isinstance(auto_pause_after, int):
                raise MigrationError("自动暂停块数必须是整数")
            if not (1 <= auto_pause_after <= PART_BLOCKS):
                raise MigrationError(f"自动暂停块数须在 1~{PART_BLOCKS} 之间")
        pause_after_first_table = bool(pause_after_first_table)

        with self.lock:
            if self.state in ("running", "paused", "recovering"):
                raise MigrationError("已有迁移正在进行或暂停，请先继续完成或重置环境")
            if self.state == "done" and self.run is not None:
                raise MigrationError("上一次迁移已完成；开始新演练请先“重置环境”")
            if self.state == "error":
                raise MigrationError(f"引擎处于错误状态：{self.error}；请重置环境")

            # 全新演练：清掉旧 WAL（reset 已删，这里再保证一次）
            self._unlink_wal()

            S = shift_mib
            run = {
                "run_id": f"run-{int(time.time())}-{os.getpid()}",
                "shift_mib": S,
                "shift_blocks": S * 256,  # 1 MiB = 256 个 4 KiB 块
                "new_start": PART_START + S * MiB,
                "interval_ms": interval_ms,
                "auto_pause_after": auto_pause_after,
                "pause_after_first_table": pause_after_first_table,
                "total_blocks": PART_BLOCKS,
                "committed_set": set(),
                "write_bytes": 0,
                "current_block": None,
                "newly_copied": 0,
                "recovered": False,
                "phase": "copy",
                "verify_done": False,
                "verify_sha256": None,
                "gpt_done": set(),
                "started_at": now_iso(),
                "paused_at": None,
                "finished_at": None,
            }
            self.run = run
            self.result = None
            self.recovery_info = None
            self.error = None
            self.cancel_event.clear()
            self.gate.set()

            WalLog(self.wal_path).create(
                {
                    "run_id": run["run_id"],
                    "created_at": run["started_at"],
                    "disk_format": GPT_FORMAT_TAG,
                    "shift_mib": S,
                    "block_size": BLOCK_SIZE,
                    "sector_size": SECTOR_SIZE,
                    "disk_size": DISK_SIZE,
                    "disk_sectors": DISK_SECTORS,
                    "disk_guid": DISK_GUID,
                    "part_start": PART_START,
                    "part_start_lba": PART_START_LBA,
                    "part_len": PART_LEN,
                    "part_sectors": PART_SECTORS,
                    "target_index": TARGET_INDEX,
                    "target_unique_guid": TARGET_PART_GUID,
                    "total_blocks": PART_BLOCKS,
                    "order": "desc",
                    "interval_ms": interval_ms,
                    "auto_pause_after": auto_pause_after,
                    "pause_after_first_table": pause_after_first_table,
                    "source": f"{DISK_NAME}@old-partition-offset(descending)",
                    "snapshot": SNAPSHOT_NAME,
                    "part_sha256": self.part_sha256,
                }
            )
            self.state = "running"
            self._spawn_worker()

        self.emit(
            "info",
            f"开始迁移：右移 {S} MiB，新起址 {(PART_START + S * MiB) // MiB} MiB"
            f"（LBA {PART_START_LBA + S * MiB // SECTOR_SIZE}）；"
            f"① 降序拷贝 {PART_BLOCKS} 块（节奏 {interval_ms} ms/块"
            + (f"；新搬 {auto_pause_after} 块后自动暂停" if auto_pause_after else "")
            + "）→ ② 新址字节校验（期间两份 GPT 保持原起址）→ ③ 依次更新主/备 GPT"
            + ("（主表更新后自动暂停）" if pause_after_first_table else "")
            + " → ④ 双表独立识别核验后才报完成",
        )
        return self.status()

    def pause(self) -> dict[str, Any]:
        with self.lock:
            if self.state not in ("running", "recovering"):
                raise MigrationError(f"当前状态 {self.state} 不可暂停")
            self.gate.clear()
            self.state = "paused"
            if self.run is not None:
                self.run["paused_at"] = now_iso()
        self.emit("warn", "已请求暂停：当前块/当前 GPT 表写完后停在边界；试读仍由搬迁前副本提供")
        return self.status()

    def resume(self) -> dict[str, Any]:
        with self.lock:
            if self.state != "paused":
                raise MigrationError(f"当前状态 {self.state}，无需继续")
            self.gate.set()
            self.state = "running"
            need_spawn = self.worker is None or not self.worker.is_alive()
            if need_spawn and self.run is not None:
                # 重启后 AUTO_RESUME=false、或恢复线程尚未拉起的情形
                self._spawn_worker()
        self.emit("info", "继续迁移：按 WAL 已提交进度跳过完成块/已完成阶段，续搬剩余部分")
        return self.status()

    def reset(self) -> dict[str, Any]:
        self._require_booted()
        with self.lock:
            self.cancel_event.set()
            self.gate.set()  # 唤醒可能停在暂停/节拍等待中的线程
            worker = self.worker
        if worker is not None and worker.is_alive() and worker is not threading.current_thread():
            worker.join(timeout=15)
        with self.lock:
            self.cancel_event.clear()
            self.gate.set()
            for name in (DISK_NAME, SNAPSHOT_NAME, WAL_NAME, FOOTPRINT_NAME):
                try:
                    (self.dir / name).unlink()
                except FileNotFoundError:
                    pass
            for tmp in self.dir.glob("*.tmp"):
                try:
                    tmp.unlink()
                except OSError:
                    pass
            self.run = None
            self.result = None
            self.recovery_info = None
            self.error = None
            self.state = "booting"
            self.bootstrapping = True
            self.sampler.reset_peak()
            if self._snap_fd is not None:
                os.close(self._snap_fd)
                self._snap_fd = None
            if self._ro_disk_fd is not None:
                os.close(self._ro_disk_fd)
                self._ro_disk_fd = None
        self.emit("info", "重置：停止工作线程并删除样盘/副本/WAL/峰值记录")
        info = build_sample(self.dir, self.emit)
        with self.lock:
            self.part_sha256 = info["part_sha256"]
            self._snap_fd = os.open(self.snapshot_path, os.O_RDONLY)
            self._ro_disk_fd = os.open(self.disk_path, os.O_RDONLY)
            self.bootstrapping = False
            self.state = "ready"
        self.emit("success", "重置完成：带主/备 GPT 的样盘与原分区副本已重建，可以开始新演练")
        return self.status()

    # ------------------------------------------------------------ worker
    def _gate_wait(self) -> None:
        while not self.gate.is_set():
            if self.cancel_event.is_set():
                raise Cancelled()
            time.sleep(0.05)

    def _interruptible_sleep(self, seconds: float) -> None:
        if seconds <= 0:
            return
        deadline = time.monotonic() + seconds
        while True:
            if self.cancel_event.is_set():
                raise Cancelled()
            if not self.gate.is_set():
                self._gate_wait()
                return
            rem = deadline - time.monotonic()
            if rem <= 0:
                return
            time.sleep(min(0.02, rem))

    def _snapshot_block(self, b: int) -> bytes:
        assert self._snap_fd is not None
        data = os.pread(self._snap_fd, BLOCK_SIZE, b * BLOCK_SIZE)
        if len(data) != BLOCK_SIZE:
            raise MigrationError(f"副本块 {b} 读取短少")
        return data

    def _set_phase(self, run: dict[str, Any], phase: str) -> None:
        with self.lock:
            run["phase"] = phase

    def _worker(self) -> None:
        run = self.run
        assert run is not None
        with self.lock:
            if self.state in ("recovering", "booting"):
                self.state = "running"
        disk_fd: int | None = None
        try:
            S = int(run["shift_mib"])
            new_start = int(run["new_start"])
            new_first_lba = new_start // SECTOR_SIZE
            # 续搬时用环境给定的恢复节拍（默认 0，尽快完成）；手动新开用请求节拍
            interval_ms = int(run["interval_ms"]) if not run.get("recovered") else self.resume_interval_ms
            auto_pause = None if run.get("recovered") else run.get("auto_pause_after")

            disk_fd = os.open(self.disk_path, os.O_RDWR)
            wal = WalLog(self.wal_path)
            newly = 0
            last_report = 0

            # ---------------- 阶段 1：正文降序拷贝 ----------------
            self._set_phase(run, "copy")
            for b in range(PART_BLOCKS - 1, -1, -1):  # 降序：右移重叠安全
                if self.cancel_event.is_set():
                    raise Cancelled()
                self._gate_wait()
                if self.cancel_event.is_set():
                    raise Cancelled()
                if b in run["committed_set"]:
                    continue

                old_off = PART_START + b * BLOCK_SIZE
                new_off = new_start + b * BLOCK_SIZE

                os.lseek(disk_fd, old_off, os.SEEK_SET)
                src = os.read(disk_fd, BLOCK_SIZE)
                if len(src) != BLOCK_SIZE:
                    raise MigrationError(f"原卷块 {b} 读取短少")

                # 与迁移前副本逐块核对：降序拷贝下原槽此刻必未被破坏
                expected = self._snapshot_block(b)
                if src != expected:
                    raise MigrationError(
                        f"块 {b} 原槽内容与搬迁前副本不一致，为避免破坏数据已中止；"
                        "请用 WAL 恢复或重置"
                    )
                crc = zlib.crc32(src) & 0xFFFFFFFF
                wal.append(T_BLOCK_BEGIN, {"b": b, "crc": crc, "old_off": old_off, "new_off": new_off})

                written = os.pwrite(disk_fd, src, new_off)
                if written != BLOCK_SIZE:
                    raise MigrationError(f"块 {b} 新址写入长度异常：{written}")
                os.fsync(disk_fd)  # 数据落盘后再记 COMMIT

                wal.append(T_BLOCK_COMMIT, {"b": b, "bytes": BLOCK_SIZE})

                with self.lock:
                    run["committed_set"].add(b)
                    run["write_bytes"] += BLOCK_SIZE
                    run["current_block"] = b
                    run["committed_blocks"] = len(run["committed_set"])
                    newly += 1
                    run["newly_copied"] = newly
                    done = len(run["committed_set"])
                if done - last_report >= 256 or done == PART_BLOCKS:
                    last_report = done
                    self.emit("info", f"进度 {done}/{PART_BLOCKS} 块（当前块号 {b}，降序）")

                if auto_pause is not None and newly >= int(auto_pause):
                    self.gate.clear()
                    with self.lock:
                        self.state = "paused"
                        run["paused_at"] = now_iso()
                    overwritten = self._overwritten_range(run)
                    self.emit(
                        "warn",
                        f"到达自动暂停点：本次新搬 {newly} 块，累计提交 {done}；"
                        f"原址块区间 {overwritten} 已被新址内容覆盖，迁移未完成，仍可试读",
                    )
                    # 一次性暂停点：用户点击“继续”后不再因同一阈值重复暂停
                    auto_pause = None

                self._interruptible_sleep(interval_ms / 1000.0)

            # ---------------- 阶段 2：新址字节校验（两份 GPT 仍保持原起址） ----------------
            self._gate_wait()
            if self.cancel_event.is_set():
                raise Cancelled()
            if not (run["verify_done"] and len(run["committed_set"]) == PART_BLOCKS):
                self._set_phase(run, "verify")
                new_sha = self._verify_new_bytes(new_start)
                old_sha = self.part_sha256 or sha256_file(self.snapshot_path)
                if new_sha != old_sha:
                    diff = self._first_diff_block(new_start)
                    raise MigrationError(f"完成校验失败：新址与原分区非逐字节相同，首个差异块 {diff}")
                wal.append(
                    T_VERIFY,
                    {
                        "new_sha256": new_sha,
                        "old_sha256": old_sha,
                        "blocks": PART_BLOCKS,
                        "new_start_bytes": new_start,
                        "new_first_lba": new_first_lba,
                    },
                )
                with self.lock:
                    run["verify_done"] = True
                    run["verify_sha256"] = new_sha
                self.emit(
                    "success",
                    f"新址 32 MiB 字节校验通过（SHA-256 {new_sha[:16]}…）；"
                    "校验前两份 GPT 均保持原起址，现在开始依次更新主/备 GPT",
                )
            else:
                self.emit("info", "WAL 已记录新址字节校验通过（VERIFY 帧），跳过重复校验")

            # ---------------- 阶段 3：逐张更新 GPT（主 → 备） ----------------
            self._set_phase(run, "tables")
            for which in ("primary", "backup"):
                if which in run["gpt_done"]:
                    continue
                self._gate_wait()
                if self.cancel_event.is_set():
                    raise Cancelled()
                info = self._update_gpt_table(disk_fd, which, new_first_lba)
                wal.append(T_GPT, info)
                with self.lock:
                    run["gpt_done"].add(which)
                self.emit(
                    "info",
                    f"{GPT_LABELS[which]}已更新：分区 #2 起址 LBA {new_first_lba}"
                    f"（{new_start // MiB} MiB），编号/唯一 GUID/长度与其余表项保持原值"
                    f"（表项 CRC {info['entries_crc32']:08x}）",
                )
                if which == "primary" and run.get("pause_after_first_table") and not run.get("recovered"):
                    with self.lock:
                        run["pause_after_first_table"] = False  # 一次性暂停点
                        self.gate.clear()
                        self.state = "paused"
                        run["paused_at"] = now_iso()
                    self.emit(
                        "warn",
                        "演练暂停点：仅主 GPT 指向新址，备份 GPT 仍指向原起址；"
                        "可点“继续”完成，或强停后重启观察 WAL 自动补齐两份表",
                    )
                    self._gate_wait()
                    if self.cancel_event.is_set():
                        raise Cancelled()

            # ---------------- 阶段 4：双表独立识别 + 指向新址，才报完成 ----------------
            self._set_phase(run, "validate")
            self._finalize(run, wal, new_first_lba)
        except Cancelled:
            self.emit("info", "工作线程收到取消信号，退出（WAL 保留，可重启续搬）")
        except Exception as exc:  # noqa: BLE001
            with self.lock:
                self.state = "error"
                self.error = f"{type(exc).__name__}: {exc}"
            self.emit("error", f"迁移中止：{self.error}")
        finally:
            if disk_fd is not None:
                try:
                    os.close(disk_fd)
                except OSError:
                    pass

    def _overwritten_range(self, run: dict[str, Any]) -> str:
        """根据已提交块集合推算原址中已被新址写入覆盖的逻辑块区间（仅用于提示）。"""
        S = int(run["shift_mib"])
        d = S * 256  # 新址块 i 物理落在旧分区逻辑块 i+d 的槽位
        committed = run["committed_set"]
        covered = [j for j in range(PART_BLOCKS) if (j - d) in committed and j >= d]
        if not covered:
            return "无"
        return f"[{min(covered)}..{max(covered)}]（块号，含）"

    def _verify_new_bytes(self, new_start: int) -> str:
        """顺序读满新址 32 MiB 计算 SHA-256（只读，不写）。"""
        h = hashlib.sha256()
        with open(self.disk_path, "rb") as f:
            f.seek(new_start)
            remaining = PART_LEN
            while remaining > 0:
                chunk = f.read(min(1 << 20, remaining))
                if not chunk:
                    raise MigrationError("新址校验读取短少")
                h.update(chunk)
                remaining -= len(chunk)
        return h.hexdigest()

    def _update_gpt_table(self, disk_fd: int, which: str, new_first_lba: int) -> dict[str, Any]:
        """重写一份 GPT（表项数组 + 头部）。目标分区仅平移 LBA，其余表项逐字节保留。

        写序：表项 → fsync → 头部 → fsync。崩溃时该表 CRC 不符会被分区工具忽略，
        而另一张表始终保持完整可识别；恢复时按 WAL 重写本表（内容确定，幂等）。
        """
        parts = moved_partitions(new_first_lba)
        s = gpt_structures(parts)
        if which == "primary":
            entries_off = GPT_ENTRIES_LBA * SECTOR_SIZE
            header_off = GPT_HEADER_LBA * SECTOR_SIZE
            header = s["primary_header"]
        else:
            entries_off = GPT_BACKUP_ENTRIES_LBA * SECTOR_SIZE
            header_off = GPT_BACKUP_HEADER_LBA * SECTOR_SIZE
            header = s["backup_header"]
        if os.pwrite(disk_fd, s["entries_bytes"], entries_off) != GPT_ENTRIES_BYTES:
            raise MigrationError(f"{GPT_LABELS[which]}表项写入短少")
        os.fsync(disk_fd)
        if os.pwrite(disk_fd, header, header_off) != SECTOR_SIZE:
            raise MigrationError(f"{GPT_LABELS[which]}头部写入短少")
        os.fsync(disk_fd)
        (hcrc,) = struct.unpack_from("<I", header, 16)
        return {
            "which": which,
            "target_first_lba": new_first_lba,
            "target_last_lba": new_first_lba + PART_SECTORS - 1,
            "entries_crc32": s["entries_crc32"],
            "header_crc32": hcrc,
        }

    def _read_entries_bytes(self, which: str) -> bytes:
        lba = GPT_ENTRIES_LBA if which == "primary" else GPT_BACKUP_ENTRIES_LBA
        with open(self.disk_path, "rb") as f:
            f.seek(lba * SECTOR_SIZE)
            data = f.read(GPT_ENTRIES_BYTES)
        if len(data) != GPT_ENTRIES_BYTES:
            raise MigrationError(f"{GPT_LABELS[which]}表项读取短少")
        return data

    def _finalize(self, run: dict[str, Any], wal: WalLog, new_first_lba: int) -> None:
        """完成判据：主/备 GPT 均可被独立识别、交叉一致、且分区 #2 都指向新址。"""
        S = int(run["shift_mib"])
        new_start = int(run["new_start"])
        parsed = parse_gpt(self.disk_path)
        problems: list[str] = []
        for which in ("primary", "backup"):
            t = parsed[which]
            if not t["valid"]:
                problems.append(f"{GPT_LABELS[which]}不可被分区工具识别：{t['error']}")
                continue
            tgt = next((e for e in t["entries"] if e["index"] == TARGET_INDEX), None)
            if tgt is None:
                problems.append(f"{GPT_LABELS[which]}缺少分区 #2 表项")
            elif tgt["first_lba"] != new_first_lba:
                problems.append(
                    f"{GPT_LABELS[which]}中分区 #2 起址 LBA {tgt['first_lba']} ≠ 新址 {new_first_lba}"
                )
        if not parsed["consistent"]:
            problems.append("主/备 GPT 交叉引用或盘 GUID 不一致")
        if problems:
            raise MigrationError("GPT 完成校验失败：" + "；".join(problems))

        pres: dict[str, dict[str, Any]] = {}
        for which in ("primary", "backup"):
            pres[which] = preservation_report(self._read_entries_bytes(which), new_first_lba)
            if not pres[which]["ok"]:
                bad = [k for k, v in pres[which].items() if k != "ok" and not v]
                raise MigrationError(f"{GPT_LABELS[which]}表项保持性校验失败：{', '.join(bad)}")

        old_sha = self.part_sha256 or sha256_file(self.snapshot_path)
        new_sha = run.get("verify_sha256") or old_sha
        gpt_info = {
            "both_recognized": True,
            "both_point_to_new": True,
            "consistent": True,
            "target_index": TARGET_INDEX,
            "target_number": TARGET_INDEX + 1,
            "target_name": TARGET_PART_NAME,
            "target_unique_guid": TARGET_PART_GUID,
            "target_sectors": PART_SECTORS,
            "target_first_lba": new_first_lba,
            "target_last_lba": new_first_lba + PART_SECTORS - 1,
            "preserved": {k: bool(pres["primary"][k]) for k in ("number", "guid", "length", "others")},
            "primary_header_crc32": parsed["primary"]["header_crc32"],
            "backup_header_crc32": parsed["backup"]["header_crc32"],
            "entries_crc32": parsed["primary"]["entries_crc32"],
        }
        complete = {
            "run_id": run.get("run_id"),
            "shift_mib": S,
            "block_size": BLOCK_SIZE,
            "old_start_mib": PART_START // MiB,
            "new_start_mib": (PART_START + S * MiB) // MiB,
            "old_start_bytes": PART_START,
            "new_start_bytes": new_start,
            "old_range": [PART_START, PART_START + PART_LEN],
            "new_range": [new_start, new_start + PART_LEN],
            "freed_start_bytes": PART_START,
            "freed_end_bytes": new_start,
            "freed_bytes": S * MiB,
            "freed_mib": S,
            "total_blocks": PART_BLOCKS,
            "write_bytes": PART_LEN,
            "old_sha256": old_sha,
            "new_sha256": new_sha,
            "match": True,
            "gpt": gpt_info,
            "finished_at": now_iso(),
        }
        wal.append(T_COMPLETE, complete)
        with self.lock:
            run["finished_at"] = complete["finished_at"]
            self.result = complete
            self.state = "done"
            self.error = None
        self._set_phase(run, "done")
        self.emit(
            "success",
            f"完成：新址 [{complete['new_start_mib']} MiB, {(new_start + PART_LEN) // MiB} MiB) "
            f"与原分区 SHA-256 一致；主/备 GPT 均可独立识别且分区 #2 均指向新址 "
            f"LBA {new_first_lba}；前面腾出 [{PART_START // MiB} MiB, {complete['new_start_mib']} MiB) "
            f"共 {S} MiB",
        )

    def _first_diff_block(self, new_start: int) -> int:
        assert self._snap_fd is not None
        with open(self.disk_path, "rb") as f:
            for b in range(PART_BLOCKS):
                f.seek(new_start + b * BLOCK_SIZE)
                new_blk = f.read(BLOCK_SIZE)
                old_blk = os.pread(self._snap_fd, BLOCK_SIZE, b * BLOCK_SIZE)
                if new_blk != old_blk:
                    return b
        return -1

    # ------------------------------------------------------------ reads
    def read_block(self, b: int, shift_hint: int | None = None) -> dict[str, Any]:
        if isinstance(b, bool) or not isinstance(b, int):
            raise MigrationError("块号必须是整数")
        if not (0 <= b < PART_BLOCKS):
            raise MigrationError(f"分区内块号范围为 0..{PART_BLOCKS - 1}（4 KiB/块）")
        if self._snap_fd is None:
            raise MigrationError("样盘副本尚未就绪")

        content = os.pread(self._snap_fd, BLOCK_SIZE, b * BLOCK_SIZE)
        if len(content) != BLOCK_SIZE:
            raise MigrationError("试读块长度异常")
        sha = hashlib.sha256(content).hexdigest()
        crc = zlib.crc32(content) & 0xFFFFFFFF

        old_off = PART_START + b * BLOCK_SIZE
        old_live = os.pread(self._ro_disk_fd, BLOCK_SIZE, old_off) if self._ro_disk_fd is not None else b""
        old_match = old_live == content

        shift = shift_hint
        if shift is None and self.run is not None:
            shift = int(self.run["shift_mib"])
        new_info: dict[str, Any] | None = None
        if shift is not None and 1 <= shift <= MAX_SHIFT_MIB and self._ro_disk_fd is not None:
            new_off = PART_START + shift * MiB + b * BLOCK_SIZE
            new_live = os.pread(self._ro_disk_fd, BLOCK_SIZE, new_off)
            new_match = new_live == content
            committed = bool(self.run and b in self.run["committed_set"])
            new_info = {
                "shift_mib": shift,
                "new_offset": new_off,
                "new_offset_mib": round(new_off / MiB, 3),
                "new_slot_matches_original": new_match,
                "block_committed_in_wal": committed,
            }

        rows = []
        for row in range(0, BLOCK_SIZE, 16):
            chunk = content[row : row + 16]
            hexs = " ".join(f"{x:02x}" for x in chunk)
            ascii_text = "".join(chr(x) if 32 <= x < 127 else "." for x in chunk)
            rows.append({"offset": row, "hex": hexs, "ascii": ascii_text})

        return {
            "block": b,
            "block_size": BLOCK_SIZE,
            "partition_relative_offset": b * BLOCK_SIZE,
            "old_offset": old_off,
            "old_offset_mib": round(old_off / MiB, 3),
            "source": SNAPSHOT_NAME,
            "sha256": sha,
            "crc32": f"{crc:08x}",
            "old_slot_matches_original": old_match,
            "new_slot": new_info,
            "hex_rows": rows,
            "hex_dump": "\n".join(
                f"{r['offset']:08x}  {r['hex']:<47}  |{r['ascii']}|" for r in rows
            ),
            "content_b64": None,  # 原始字节走 /api/read/raw
        }

    def read_block_bytes(self, b: int) -> bytes:
        if not (0 <= b < PART_BLOCKS):
            raise MigrationError(f"块号范围 0..{PART_BLOCKS - 1}")
        if self._snap_fd is None:
            raise MigrationError("样盘副本尚未就绪")
        return os.pread(self._snap_fd, BLOCK_SIZE, b * BLOCK_SIZE)

    # ------------------------------------------------------------ GPT live status
    def _gpt_status(self) -> dict[str, Any]:
        """每次状态轮询都重新从盘上解析主/备 GPT（分区工具视角的实时识别结果）。"""
        base: dict[str, Any] = {
            "format": GPT_FORMAT_TAG,
            "sector_size": SECTOR_SIZE,
            "disk_sectors": DISK_SECTORS,
            "first_usable_lba": FIRST_USABLE_LBA,
            "last_usable_lba": LAST_USABLE_LBA,
            "header_lba_primary": GPT_HEADER_LBA,
            "entries_lba_primary": GPT_ENTRIES_LBA,
            "header_lba_backup": GPT_BACKUP_HEADER_LBA,
            "entries_lba_backup": GPT_BACKUP_ENTRIES_LBA,
            "target_index": TARGET_INDEX,
            "target_number": TARGET_INDEX + 1,
            "target_name": TARGET_PART_NAME,
            "target_unique_guid": TARGET_PART_GUID,
            "target_sectors": PART_SECTORS,
            "target_old_first_lba": PART_START_LBA,
            "disk_guid": DISK_GUID,
        }
        if not self.disk_path.exists():
            return {**base, "available": False, "error": "样盘尚未生成"}
        with self.lock:
            shift = int(self.run["shift_mib"]) if self.run is not None else None
        new_first_lba = (PART_START + shift * MiB) // SECTOR_SIZE if shift else None
        try:
            parsed = parse_gpt(self.disk_path)
        except Exception as exc:  # noqa: BLE001
            return {**base, "available": False, "error": f"{type(exc).__name__}: {exc}"}
        tables = {w: self._table_view(parsed[w], new_first_lba) for w in ("primary", "backup")}
        both_rec = bool(parsed["both_valid"])
        both_new = bool(
            both_rec
            and new_first_lba is not None
            and all(tables[w]["target_points_to"] == "new" for w in ("primary", "backup"))
        )
        return {
            **base,
            "available": True,
            "protective_mbr": parsed["protective_mbr"],
            "consistent": parsed["consistent"],
            "both_recognized": both_rec,
            "target_new_first_lba": new_first_lba,
            "both_point_to_new": both_new,
            "primary": tables["primary"],
            "backup": tables["backup"],
        }

    @staticmethod
    def _table_view(t: dict[str, Any], new_first_lba: int | None) -> dict[str, Any]:
        v: dict[str, Any] = {
            "valid": t["valid"],
            "error": t["error"],
            "my_lba": t.get("my_lba"),
            "alternate_lba": t.get("alternate_lba"),
            "entries_lba": t.get("entries_lba"),
            "header_crc32": t.get("header_crc32"),
            "entries_crc32": t.get("entries_crc32"),
            "disk_guid": t.get("disk_guid"),
            "entries": t.get("entries", []),
            "target_first_lba": None,
            "target_first_mib": None,
            "target_points_to": None,
        }
        if t["valid"]:
            tgt = next((e for e in t["entries"] if e["index"] == TARGET_INDEX), None)
            if tgt is not None:
                v["target_first_lba"] = tgt["first_lba"]
                v["target_first_mib"] = round(tgt["first_lba"] * SECTOR_SIZE / MiB, 4)
                if tgt["first_lba"] == PART_START_LBA:
                    v["target_points_to"] = "old"
                elif new_first_lba is not None and tgt["first_lba"] == new_first_lba:
                    v["target_points_to"] = "new"
                else:
                    v["target_points_to"] = "other"
        return v

    # ------------------------------------------------------------ status
    def status(self) -> dict[str, Any]:
        fp = self.sampler.snapshot()
        wal_bytes = self.wal_path.stat().st_size if self.wal_path.exists() else 0
        wal_frames = count_wal_frames(self.wal_path) if self.wal_path.exists() else 0
        gpt = self._gpt_status()
        with self.lock:
            run = self.run
            state = self.state
            error = self.error
            result = dict(self.result) if self.result else None
            recovery = dict(self.recovery_info) if self.recovery_info else None
            bootstrapping = self.bootstrapping
            events = list(self.events)[-40:]
            run_view = None
            if run is not None:
                committed = len(run["committed_set"])
                run_view = {
                    "run_id": run.get("run_id"),
                    "shift_mib": run["shift_mib"],
                    "shift_blocks": run["shift_blocks"],
                    "new_start_bytes": run["new_start"],
                    "new_start_mib": run["new_start"] // MiB,
                    "new_start_lba": run["new_start"] // SECTOR_SIZE,
                    "new_end_bytes": run["new_start"] + PART_LEN,
                    "new_end_mib": (run["new_start"] + PART_LEN) // MiB,
                    "total_blocks": run["total_blocks"],
                    "committed_blocks": committed,
                    "progress": round(committed / PART_BLOCKS, 4),
                    "write_bytes_total": run["write_bytes"],
                    "body_write_bytes_this_run": int(run.get("newly_copied", 0)) * BLOCK_SIZE,
                    "current_block": run.get("current_block"),
                    "newly_copied": run.get("newly_copied", 0),
                    "interval_ms": run.get("interval_ms", 0),
                    "auto_pause_after": run.get("auto_pause_after"),
                    "pause_after_first_table": bool(run.get("pause_after_first_table")),
                    "recovered": bool(run.get("recovered")),
                    "phase": run.get("phase", "copy"),
                    "verify_done": bool(run.get("verify_done")),
                    "tables_updated": sorted(run.get("gpt_done") or []),
                    "started_at": run.get("started_at"),
                    "paused_at": run.get("paused_at"),
                    "finished_at": run.get("finished_at"),
                    "order": "desc",
                }
        return {
            "server_time": now_iso(),
            "pid": os.getpid(),
            "bootstrapping": bootstrapping,
            "state": state,
            "error": error,
            "constants": {
                "disk_size_bytes": DISK_SIZE,
                "disk_size_mib": DISK_SIZE // MiB,
                "part_start_bytes": PART_START,
                "part_start_mib": PART_START // MiB,
                "part_len_bytes": PART_LEN,
                "part_len_mib": PART_LEN // MiB,
                "part_end_mib": PART_END // MiB,
                "block_size": BLOCK_SIZE,
                "part_blocks": PART_BLOCKS,
                "min_shift_mib": MIN_SHIFT_MIB,
                "max_shift_mib": MAX_SHIFT_MIB,
                "external_limit_bytes": EXTERNAL_LIMIT_BYTES,
                "external_limit_mib": EXTERNAL_LIMIT_BYTES // MiB,
                "sector_size": SECTOR_SIZE,
                "disk_sectors": DISK_SECTORS,
                "part_start_lba": PART_START_LBA,
                "part_sectors": PART_SECTORS,
                "gpt_format": GPT_FORMAT_TAG,
            },
            "sample": {
                "disk_exists": self.disk_path.exists(),
                "disk_bytes": self.disk_path.stat().st_size if self.disk_path.exists() else 0,
                "snapshot_exists": self.snapshot_path.exists(),
                "snapshot_bytes": self.snapshot_path.stat().st_size if self.snapshot_path.exists() else 0,
                "part_sha256": self.part_sha256,
            },
            "gpt": gpt,
            "run": run_view,
            "result": result,
            "recovery": recovery,
            "wal": {"exists": self.wal_path.exists(), "bytes": wal_bytes, "frames": wal_frames},
            "footprint": fp,
            "events": [dict(e) for e in reversed(events)],
        }

    def shutdown(self) -> None:
        self.cancel_event.set()
        self.gate.set()
        self.sampler.stop()
