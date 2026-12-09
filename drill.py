"""分区右移迁移演练 —— 核心引擎（仅依赖 Python 标准库）。

布局（样盘为 64 MiB raw）::

    0                8 MiB            40 MiB           64 MiB
    |-- 前部待扩容 --|-- 待迁分区 P ---|------ 尾部 ------|
                     ^ PART_START      ^ PART_END

待迁分区逻辑块号 b ∈ [0, 8192)，每块 4 KiB；右移 S MiB（1..8）后：

    新起址 = 8 MiB + S MiB
    腾出范围 = [8 MiB, 8 MiB + S MiB)，即新分区正前方的 S MiB

迁移在同一个 raw 镜像内进行，新址与旧址重叠（S 是 4 KiB 的整数倍，
重叠偏移恰为 256*S 个块）。引擎按**块号降序**拷贝，保证每个源块在被
新址写入覆盖之前已被读取；试读则一律返回迁移前 32 MiB 副本
``original-partition.bin`` 中对应块的字节，因此迁移/恢复期间读到的
永远是搬迁前内容。

持久化文件（都在镜像之外的 DATA_DIR）：
    sample-disk.img          64 MiB 样盘（不计入“镜像之外占用”）
    original-partition.bin   32 MiB 原分区逐字节副本（试读/完成校验基准）
    wal.log                  写前日志（INIT / BLOCK_BEGIN / BLOCK_COMMIT / COMPLETE）
    footprint.json           跨重启保留的外部占用峰值
"""

from __future__ import annotations

import hashlib
import json
import os
import struct
import threading
import time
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

MASK64 = (1 << 64) - 1


class MigrationError(RuntimeError):
    """迁移过程中的可预期错误（校验失败等）。"""


class Cancelled(Exception):
    """重置请求取消了迁移工作线程。"""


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
    """重建 64 MiB 样盘与 32 MiB 原分区副本。返回文件信息。"""
    data_dir.mkdir(parents=True, exist_ok=True)
    disk_path = data_dir / DISK_NAME
    snap_path = data_dir / SNAPSHOT_NAME

    def log(level: str, msg: str) -> None:
        if emit:
            emit(level, msg)

    log("info", f"生成样盘 {DISK_NAME}（{DISK_SIZE // MiB} MiB）…")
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
        os.fsync(f.fileno())
    os.replace(tmp_disk, disk_path)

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
    complete: dict[str, Any] | None = None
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
        if ftype == T_INIT:
            r.init = obj
        elif ftype == T_BLOCK_BEGIN:
            r.begins[int(obj["b"])] = int(obj.get("crc", 0))
        elif ftype == T_BLOCK_COMMIT:
            r.commits.append({"b": int(obj["b"]), "bytes": int(obj.get("bytes", BLOCK_SIZE))})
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
        self.gate.set()  # set = 允许搬运；clear = 暂停在块边界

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
    def _bootstrap(self) -> None:
        try:
            self.emit("info", f"服务启动，数据目录 {self.dir}；回放写前日志…")
            if not self.disk_path.exists() or not self.snapshot_path.exists():
                info = build_sample(self.dir, self.emit)
                self.part_sha256 = info["part_sha256"]
            else:
                self.part_sha256 = sha256_file(self.snapshot_path)
            self._snap_fd = os.open(self.snapshot_path, os.O_RDONLY)
            self._ro_disk_fd = os.open(self.disk_path, os.O_RDONLY)

            replay = replay_wal(self.wal_path)
            if replay.corrupt:
                raise MigrationError("wal.log 校验失败（损坏），请重置演练环境")
            if replay.torn_tail and replay.valid_bytes > 0:
                truncate_wal_tail(self.wal_path, replay.valid_bytes)
                self.emit("warn", f"WAL 末尾存在残缺帧，已截断到 {replay.valid_bytes} 字节")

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
                    "torn_tail": replay.torn_tail,
                    "wal_bytes": self.wal_path.stat().st_size if self.wal_path.exists() else 0,
                }
                self._adopt_run(init, committed, replay.write_bytes_total, recovered=True)
                self.state = "recovering"
                self.emit(
                    "warn",
                    f"发现未完成迁移（右移 {init.get('shift_mib')} MiB）：WAL 已提交 "
                    f"{len(committed)}/{PART_BLOCKS} 块，在飞 {len(in_flight)} 块",
                )
                if self.auto_resume:
                    self.emit("info", "AUTO_RESUME=true：使用写前日志从原卷继续搬迁（跳过已提交块，重放在飞块）")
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
                    "total_blocks": PART_BLOCKS,
                    "committed_set": set(range(PART_BLOCKS)),
                    "write_bytes": PART_LEN,
                    "current_block": None,
                    "newly_copied": 0,
                    "recovered": True,
                    "started_at": replay.complete.get("finished_at"),
                    "paused_at": None,
                    "finished_at": replay.complete.get("finished_at"),
                }
                self.state = "done"
                self.emit("success", "WAL 记录迁移已完成，新址与原分区 SHA-256 一致")
            else:
                self.state = "ready"
                self.emit("success", "样盘就绪：待迁分区位于 8 MiB..40 MiB（8192 个 4 KiB 块）")
        except Exception as exc:  # noqa: BLE001 - 启动失败要在页面可见
            with self.lock:
                self.state = "error"
                self.error = f"{type(exc).__name__}: {exc}"
            self.emit("error", f"启动/恢复失败：{self.error}")
        finally:
            self.bootstrapping = False

    def _adopt_run(
        self, init: dict[str, Any], committed: set[int], write_bytes: int, recovered: bool
    ) -> None:
        S = int(init["shift_mib"])
        self.run = {
            "run_id": init.get("run_id"),
            "shift_mib": S,
            "shift_blocks": S * 256,
            "new_start": PART_START + S * MiB,
            "interval_ms": int(init.get("interval_ms", 0)),
            "auto_pause_after": None,  # 续搬不再自动暂停
            "total_blocks": PART_BLOCKS,
            "committed_set": set(committed),
            "write_bytes": write_bytes,
            "current_block": None,
            "newly_copied": 0,
            "recovered": recovered,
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

    def start(self, shift_mib: int, interval_ms: int = 0, auto_pause_after: int | None = None) -> dict[str, Any]:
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

        with self.lock:
            if self.state in ("running", "paused", "recovering"):
                raise MigrationError("已有迁移正在进行或暂停，请先继续完成或重置环境")
            if self.state == "done" and self.run is not None:
                raise MigrationError("上一次迁移已完成；开始新演练请先“重置环境”")
            if self.state == "error":
                raise MigrationError(f"引擎处于错误状态：{self.error}；请重置环境")

            # 全新演练：清掉旧 WAL（reset 已删，这里再保证一次）
            try:
                self.wal_path.unlink()
            except FileNotFoundError:
                pass

            S = shift_mib
            run = {
                "run_id": f"run-{int(time.time())}-{os.getpid()}",
                "shift_mib": S,
                "shift_blocks": S * 256,  # 1 MiB = 256 个 4 KiB 块
                "new_start": PART_START + S * MiB,
                "interval_ms": interval_ms,
                "auto_pause_after": auto_pause_after,
                "total_blocks": PART_BLOCKS,
                "committed_set": set(),
                "write_bytes": 0,
                "current_block": None,
                "newly_copied": 0,
                "recovered": False,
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
                    "shift_mib": S,
                    "block_size": BLOCK_SIZE,
                    "disk_size": DISK_SIZE,
                    "part_start": PART_START,
                    "part_len": PART_LEN,
                    "total_blocks": PART_BLOCKS,
                    "order": "desc",
                    "interval_ms": interval_ms,
                    "auto_pause_after": auto_pause_after,
                    "source": f"{DISK_NAME}@old-partition-offset(descending)",
                    "snapshot": SNAPSHOT_NAME,
                    "part_sha256": self.part_sha256,
                }
            )
            self.state = "running"
            self._spawn_worker()

        self.emit(
            "info",
            f"开始迁移：右移 {S} MiB，新起址 { (PART_START + S * MiB) // MiB } MiB；"
            f"按块号降序拷贝 {PART_BLOCKS} 块；节奏 {interval_ms} ms/块"
            + (f"；新搬 {auto_pause_after} 块后自动暂停" if auto_pause_after else ""),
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
        self.emit("warn", "已请求暂停：当前块写完后停在块边界；试读仍由搬迁前副本提供")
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
        self.emit("info", "继续迁移：按 WAL 已提交进度跳过完成块，续搬剩余块")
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
        self.emit("success", "重置完成，样盘与原分区副本已重建，可以开始新演练")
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
            # 续搬时用环境给定的恢复节拍（默认 0，尽快完成）；手动新开用请求节拍
            interval_ms = int(run["interval_ms"]) if not run.get("recovered") else self.resume_interval_ms
            auto_pause = None if run.get("recovered") else run.get("auto_pause_after")

            disk_fd = os.open(self.disk_path, os.O_RDWR)
            wal = WalLog(self.wal_path)
            newly = 0
            last_report = 0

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

            self._verify_and_finish(run, wal)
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

    def _verify_and_finish(self, run: dict[str, Any], wal: WalLog) -> None:
        S = int(run["shift_mib"])
        new_start = int(run["new_start"])
        h_new = hashlib.sha256()
        with open(self.disk_path, "rb") as f:
            f.seek(new_start)
            remaining = PART_LEN
            while remaining > 0:
                chunk = f.read(min(1 << 20, remaining))
                if not chunk:
                    raise MigrationError("新址校验读取短少")
                h_new.update(chunk)
                remaining -= len(chunk)
        new_sha = h_new.hexdigest()
        old_sha = self.part_sha256 or sha256_file(self.snapshot_path)
        if new_sha != old_sha:
            diff = self._first_diff_block(new_start)
            raise MigrationError(f"完成校验失败：新址与原分区非逐字节相同，首个差异块 {diff}")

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
            "finished_at": now_iso(),
        }
        wal.append(T_COMPLETE, complete)
        with self.lock:
            run["finished_at"] = complete["finished_at"]
            self.result = complete
            self.state = "done"
            self.error = None
        self.emit(
            "success",
            f"逐字节校验通过：新址 [{complete['new_start_mib']} MiB, "
            f"{(new_start + PART_LEN) // MiB} MiB) 与原分区 SHA-256 一致；"
            f"前面腾出 [{PART_START // MiB} MiB, {complete['new_start_mib']} MiB) 共 {S} MiB",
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

    # ------------------------------------------------------------ status
    def status(self) -> dict[str, Any]:
        fp = self.sampler.snapshot()
        wal_bytes = self.wal_path.stat().st_size if self.wal_path.exists() else 0
        wal_frames = count_wal_frames(self.wal_path) if self.wal_path.exists() else 0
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
                    "new_end_bytes": run["new_start"] + PART_LEN,
                    "new_end_mib": (run["new_start"] + PART_LEN) // MiB,
                    "total_blocks": run["total_blocks"],
                    "committed_blocks": committed,
                    "progress": round(committed / PART_BLOCKS, 4),
                    "write_bytes_total": run["write_bytes"],
                    "current_block": run.get("current_block"),
                    "newly_copied": run.get("newly_copied", 0),
                    "interval_ms": run.get("interval_ms", 0),
                    "auto_pause_after": run.get("auto_pause_after"),
                    "recovered": bool(run.get("recovered")),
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
            },
            "sample": {
                "disk_exists": self.disk_path.exists(),
                "disk_bytes": self.disk_path.stat().st_size if self.disk_path.exists() else 0,
                "snapshot_exists": self.snapshot_path.exists(),
                "snapshot_bytes": self.snapshot_path.stat().st_size if self.snapshot_path.exists() else 0,
                "part_sha256": self.part_sha256,
            },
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
