#!/usr/bin/env python3
"""分区右移演练（主/备 GPT）—— 端到端实测脚本（仅标准库）。

用与 Docker Compose 相同的方式启动同一个 Flask 应用（``python app.py``，
DATA_DIR 指向项目 ``data/``，即 compose 中 ``./data:/data`` 的宿主机对应目录），
依次实测：

  A. 正常迁移（shift=3 MiB，全量跑完 + 字节校验 + 双 GPT 指新址 + 占用/计量）
  B. 暂停读块（shift=5 MiB，新搬 1700 块后自动暂停；核对被覆盖原址、试读内容、
     暂停时两份 GPT 仍指向原起址）
  C. 强停续搬（shift=2 MiB 慢速迁移中 SIGKILL 服务进程，重启后 WAL 回放续搬）
  D. 单表更新暂停（shift=4 MiB，主 GPT 更新后自动暂停 → SIGKILL → 重启补齐
     两份 GPT，且分区正文新增写入量为零）

GPT 识别用三条独立途径交叉验证：
  1. 本脚本自带的 GPT 解析器（不依赖 drill.py 的 GPT 代码，逐字段+CRC 校验）；
  2. util-linux 分区工具 partx（主表直接读；备份表通过“清零主表后回退”识别）；
  3. libblkid（blkid -p：PTTYPE=gpt / PTUUID=盘 GUID）。

运行（本机已装 Flask 时）：
    python3 scripts/e2e_native.py
若 Flask 装在独立 target 目录：
    PMD_PYTHONPATH=/path/to/pylibs PMD_SERVER_PYTHON=/usr/bin/python3 \
        python3 scripts/e2e_native.py

结果写入 docs/evidence/summary.json 与若干响应快照；任一断言失败则退出码 1。
"""

from __future__ import annotations

import hashlib
import json
import os
import shutil
import signal
import socket
import struct
import subprocess
import sys
import tempfile
import time
import urllib.error
import urllib.request
import uuid
import zlib
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))
import drill  # noqa: E402  （纯标准库核心模块；GPT 判定另有独立解析器，不复用其实现）

DATA_DIR = Path(os.environ.get("PMD_DATA_DIR", str(ROOT / "data")))
PORT = int(os.environ.get("PMD_PORT", "5000"))
BASE = f"http://127.0.0.1:{PORT}"
EVID = ROOT / "docs" / "evidence"
EVID.mkdir(parents=True, exist_ok=True)
SERVER_PY = os.environ.get("PMD_SERVER_PYTHON", sys.executable)
EXTRA_PYTHONPATH = os.environ.get("PMD_PYTHONPATH", "")

BLOCK = drill.BLOCK_SIZE
PART_BLOCKS = drill.PART_BLOCKS
MiB = drill.MiB

PARTX = shutil.which("partx")
BLKID = shutil.which("blkid")

checks: list[dict] = []
evidence: dict = {}


def log(msg: str) -> None:
    print(f"[{time.strftime('%H:%M:%S')}] {msg}", flush=True)


def check(name: str, cond: bool, detail: str = "") -> bool:
    checks.append({"name": name, "ok": bool(cond), "detail": str(detail)[:500]})
    print(f"  [{'PASS' if cond else 'FAIL'}] {name}" + (f" — {detail}" if detail and not cond else ""), flush=True)
    return bool(cond)


def save_evidence(name: str, obj) -> None:
    path = EVID / f"{name}.json"
    path.write_text(json.dumps(obj, ensure_ascii=False, indent=2, default=str))
    evidence[name] = str(path.relative_to(ROOT))


def http(method: str, path: str, body=None, timeout: int = 60):
    url = BASE + path
    data = json.dumps(body).encode() if body is not None else None
    headers = {"Content-Type": "application/json"} if body is not None else {}
    req = urllib.request.Request(url, data=data, headers=headers, method=method)
    try:
        with urllib.request.urlopen(req, timeout=timeout) as r:
            raw = r.read()
            try:
                return r.status, json.loads(raw.decode())
            except json.JSONDecodeError:
                return r.status, {"_raw": raw.decode(errors="replace")}
    except urllib.error.HTTPError as e:
        raw = e.read()
        try:
            return e.code, json.loads(raw.decode())
        except json.JSONDecodeError:
            return e.code, {"_raw": raw.decode(errors="replace")}


def http_raw(path: str, timeout: int = 30) -> tuple[int, bytes, dict]:
    req = urllib.request.Request(BASE + path, method="GET")
    try:
        with urllib.request.urlopen(req, timeout=timeout) as r:
            return r.status, r.read(), dict(r.headers)
    except urllib.error.HTTPError as e:
        return e.code, e.read(), dict(e.headers or {})


def wait_health(timeout: float = 60.0) -> bool:
    t0 = time.time()
    while time.time() - t0 < timeout:
        try:
            st, j = http("GET", "/api/health", timeout=3)
            if st == 200 and j.get("ok"):
                return True
        except Exception:
            pass
        time.sleep(0.3)
    return False


def wait_status(pred, timeout: float = 240.0, interval: float = 0.25):
    t0 = time.time()
    last = None
    while time.time() - t0 < timeout:
        try:
            st, j = http("GET", "/api/status", timeout=10)
            if st == 200:
                last = j
                if pred(j):
                    return j
        except Exception:
            pass
        time.sleep(interval)
    return last


def port_open() -> bool:
    s = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
    s.settimeout(0.5)
    try:
        return s.connect_ex(("127.0.0.1", PORT)) == 0
    finally:
        s.close()


def wait_port_down(timeout: float = 15.0) -> bool:
    t0 = time.time()
    while time.time() - t0 < timeout:
        if not port_open():
            return True
        time.sleep(0.2)
    return not port_open()


def host_block(path: Path, b: int) -> bytes:
    with open(path, "rb") as f:
        f.seek(b * BLOCK)
        data = f.read(BLOCK)
    assert len(data) == BLOCK, f"host block {b} short read from {path}"
    return data


def sha256(b: bytes) -> str:
    return hashlib.sha256(b).hexdigest()


def clean_data_dir() -> None:
    DATA_DIR.mkdir(parents=True, exist_ok=True)
    for name in (drill.DISK_NAME, drill.SNAPSHOT_NAME, drill.WAL_NAME, drill.FOOTPRINT_NAME):
        try:
            (DATA_DIR / name).unlink()
        except FileNotFoundError:
            pass
    for tmp in DATA_DIR.glob("*.tmp"):
        try:
            tmp.unlink()
        except OSError:
            pass


def start_server(log_name: str):
    env = os.environ.copy()
    env["DATA_DIR"] = str(DATA_DIR)
    env["PORT"] = str(PORT)
    env["AUTO_RESUME"] = "true"
    env["RESUME_INTERVAL_MS"] = "0"
    if EXTRA_PYTHONPATH:
        env["PYTHONPATH"] = EXTRA_PYTHONPATH + (os.pathsep + env["PYTHONPATH"] if env.get("PYTHONPATH") else "")
    logf = open(ROOT / "docs" / log_name, "wb")
    proc = subprocess.Popen(
        [SERVER_PY, str(ROOT / "app.py")],
        cwd=str(ROOT),
        env=env,
        stdout=logf,
        stderr=subprocess.STDOUT,
        start_new_session=True,
    )
    return proc, logf


def kill_server(proc, logf, group: bool = False) -> None:
    if proc.poll() is None:
        if group:
            try:
                os.killpg(os.getpgid(proc.pid), signal.SIGKILL)
            except ProcessLookupError:
                pass
        else:
            proc.kill()  # SIGKILL
        try:
            proc.wait(timeout=10)
        except subprocess.TimeoutExpired:
            proc.kill()
            proc.wait(timeout=5)
    try:
        logf.close()
    except Exception:
        pass


def assert_read_matches_snapshot(label: str, b: int, shift_hint=None) -> dict:
    """试读 API + raw 端点都必须等于宿主机上的搬迁前副本块。"""
    qs = f"?block={b}" + (f"&shift={shift_hint}" if shift_hint else "")
    st, j = http("GET", "/api/read" + qs)
    assert st == 200 and j.get("ok"), f"read api {b}: {j}"
    r = j["read"]
    snap_blk = host_block(DATA_DIR / drill.SNAPSHOT_NAME, b)
    check(f"{label} 试读块 #{b} SHA-256 == 搬迁前副本", r["sha256"] == sha256(snap_blk),
          f"api={r['sha256'][:16]} snap={sha256(snap_blk)[:16]}")
    rst, raw, _hdr = http_raw(f"/api/read/raw?block={b}")
    check(f"{label} raw 端点块 #{b} 逐字节相同", rst == 200 and raw == snap_blk,
          f"status={rst} len={len(raw)}")
    # 生成器独立校验样盘内容来源
    tag = "PART"
    gen = drill.gen_block(0x200000000 + b, tag, b)
    check(f"{label} 块 #{b} 与确定性生成器一致", snap_blk == gen)
    return r


def verify_disk_region(shift_mib: int) -> str:
    new_start = drill.PART_START + shift_mib * MiB
    h = hashlib.sha256()
    with open(DATA_DIR / drill.DISK_NAME, "rb") as f:
        f.seek(new_start)
        remaining = drill.PART_LEN
        while remaining:
            chunk = f.read(min(1 << 20, remaining))
            h.update(chunk)
            remaining -= len(chunk)
    snap_sha = drill.sha256_file(DATA_DIR / drill.SNAPSHOT_NAME)
    check(f"宿主机独立校验 shift={shift_mib} 新址 32MiB == 原分区副本", h.hexdigest() == snap_sha,
          f"new={h.hexdigest()[:16]} snap={snap_sha[:16]}")
    return h.hexdigest()


# ---------------------------------------------------------------- 独立 GPT 解析器
# 注意：本解析器是脚本内自包含实现（不调用 drill.py 的任何 GPT 函数），
# 以“第二个实现”的身份独立识别主/备 GPT，模拟分区工具的判定过程。
GPT_SEC = 512


def host_parse_gpt(path: Path) -> dict:
    data = Path(path).read_bytes()
    nsec = len(data) // GPT_SEC
    res: dict = {"sectors": nsec}
    mbr = data[:GPT_SEC]
    res["mbr_ok"] = mbr[510:512] == b"\x55\xaa" and mbr[446 + 4] == 0xEE
    for which, h_lba, e_lba, alt in (
        ("primary", 1, 2, nsec - 1),
        ("backup", nsec - 1, nsec - 33, 1),
    ):
        t: dict = {"valid": False, "error": None}
        try:
            sec = data[h_lba * GPT_SEC : (h_lba + 1) * GPT_SEC]
            if sec[:8] != b"EFI PART":
                raise ValueError("签名不是 EFI PART")
            _rev, hsize, hcrc, _ = struct.unpack_from("<IIII", sec, 8)
            body = bytearray(sec[:hsize])
            struct.pack_into("<I", body, 16, 0)
            if (zlib.crc32(bytes(body)) & 0xFFFFFFFF) != hcrc:
                raise ValueError("头 CRC32 不符")
            my, al, fu, lu = struct.unpack_from("<QQQQ", sec, 24)
            if my != h_lba or al != alt:
                raise ValueError(f"my/alternate LBA 交叉引用错误 my={my} alt={al}")
            disk_guid = str(uuid.UUID(bytes_le=bytes(sec[56:72])))
            elba, cnt, esz, ecrc = struct.unpack_from("<QIII", sec, 72)
            if elba != e_lba or cnt != 128 or esz != 128:
                raise ValueError(f"表项位置/规格异常 elba={elba} cnt={cnt} esz={esz}")
            eraw = data[e_lba * GPT_SEC : e_lba * GPT_SEC + cnt * esz]
            if (zlib.crc32(eraw) & 0xFFFFFFFF) != ecrc:
                raise ValueError("表项 CRC32 不符")
            entries = []
            for i in range(cnt):
                e = eraw[i * 128 : (i + 1) * 128]
                if e[:16] == b"\x00" * 16:
                    continue
                first, last, attrs = struct.unpack_from("<QQQ", e, 32)
                if not (fu <= first <= last <= lu):
                    raise ValueError(f"表项 #{i + 1} 起止越界 [{first},{last}]")
                entries.append(
                    {
                        "index": i,
                        "type": str(uuid.UUID(bytes_le=e[0:16])),
                        "guid": str(uuid.UUID(bytes_le=e[16:32])),
                        "first": first,
                        "last": last,
                        "attrs": attrs,
                        "name": e[56:].decode("utf-16-le", errors="replace").rstrip("\x00"),
                    }
                )
            t.update(
                valid=True,
                my_lba=my,
                alternate_lba=al,
                disk_guid=disk_guid,
                entries=entries,
                entries_crc=ecrc,
                header_crc=hcrc,
            )
        except Exception as exc:  # noqa: BLE001
            t["error"] = str(exc)
        res[which] = t
    res["both_valid"] = bool(res["primary"]["valid"] and res["backup"]["valid"])
    return res


def partx_entries(image: Path):
    """用 util-linux partx 读取主 GPT 表项（真实分区工具视角）。"""
    if not PARTX:
        return None
    r = subprocess.run(
        [PARTX, "--show", "--noheadings", "--output", "NR,START,SECTORS,UUID,NAME", str(image)],
        capture_output=True, text=True, timeout=30,
    )
    if r.returncode != 0:
        return None
    out = []
    for line in r.stdout.splitlines():
        parts = line.split()
        if len(parts) >= 5:
            out.append(
                {
                    "nr": int(parts[0]),
                    "start": int(parts[1]),
                    "sectors": int(parts[2]),
                    "uuid": parts[3],
                    "name": " ".join(parts[4:]),
                }
            )
    return out


def partx_entries_backup_only(image: Path, tmpdir: str):
    """清零主 GPT（保留保护性 MBR）后再让 partx 识别 —— 表项只能来自备份 GPT。"""
    if not PARTX:
        return None
    cp = Path(tmpdir) / "backup-only.img"
    shutil.copyfile(image, cp)
    with open(cp, "r+b") as f:
        f.seek(GPT_SEC)
        f.write(b"\x00" * GPT_SEC * 33)  # LBA 1..33 清零
    try:
        return partx_entries(cp)
    finally:
        try:
            cp.unlink()
        except OSError:
            pass


def blkid_probe(image: Path):
    if not BLKID:
        return None
    r = subprocess.run(
        [BLKID, "-p", "-o", "export", str(image)],
        capture_output=True, text=True, timeout=30,
    )
    if r.returncode != 0:
        return None
    return dict(line.split("=", 1) for line in r.stdout.splitlines() if "=" in line)


def assert_gpt_state(label: str, expect_target_lba: int, tmpdir: str) -> None:
    """三条独立途径核验：自带解析器、partx（主表/仅备份表）、blkid。"""
    img = DATA_DIR / drill.DISK_NAME
    g = host_parse_gpt(img)
    check(f"{label} 保护性 MBR 在位（0xEE / 0x55AA）", g["mbr_ok"])
    check(f"{label} 独立解析器：主/备 GPT 均可识别", g["both_valid"],
          f"primary_err={g['primary'].get('error')} backup_err={g['backup'].get('error')}")
    base = {p["index"]: p for p in drill.base_partitions()}
    for which, cn in (("primary", "主表"), ("backup", "备表")):
        t = g[which]
        entries = t.get("entries", [])
        tgt = next((e for e in entries if e["index"] == drill.TARGET_INDEX), None)
        check(f"{label} {cn}：分区 #2 起址 LBA == {expect_target_lba}",
              tgt is not None and tgt["first"] == expect_target_lba,
              f"entries={entries}")
        check(f"{label} {cn}：分区 #2 唯一 GUID/名称/长度保持原值",
              tgt is not None
              and tgt["guid"] == drill.TARGET_PART_GUID
              and tgt["name"] == drill.TARGET_PART_NAME
              and tgt["last"] - tgt["first"] + 1 == drill.PART_SECTORS,
              f"tgt={tgt}")
        others = [e for e in entries if e["index"] != drill.TARGET_INDEX]
        ok_others = len(others) == 2 and all(
            e["guid"] == base[e["index"]]["unique_guid"]
            and e["first"] == base[e["index"]]["first_lba"]
            and e["last"] == base[e["index"]]["last_lba"]
            and e["name"] == base[e["index"]]["name"]
            for e in others
        )
        check(f"{label} {cn}：其他表项（#1/#3）保留原值", ok_others, f"others={others}")
        check(f"{label} {cn}：盘 GUID 一致", t.get("disk_guid") == drill.DISK_GUID,
              f"disk_guid={t.get('disk_guid')}")

    pe = partx_entries(img)
    if pe is not None:
        p2 = next((e for e in pe if e["nr"] == drill.TARGET_INDEX + 1), None)
        check(f"{label} partx 识别主 GPT：分区 #2 起址 == {expect_target_lba}",
              p2 is not None and p2["start"] == expect_target_lba, str(pe))
        check(f"{label} partx：分区 #2 UUID 保持原标识",
              p2 is not None and p2["uuid"].lower() == drill.TARGET_PART_GUID.lower()
              and p2["sectors"] == drill.PART_SECTORS, str(p2))
        check(f"{label} partx：共 3 个分区且 #1/#3 起址不变",
              len(pe) == 3
              and pe[0]["start"] == drill.FRONT_FIRST_LBA
              and pe[2]["start"] == drill.TAIL_FIRST_LBA, str(pe))
    else:
        check(f"{label} partx 可用性", PARTX is not None, "partx 不可用或读取失败")

    pb = partx_entries_backup_only(img, tmpdir)
    if pb is not None:
        p2 = next((e for e in pb if e["nr"] == drill.TARGET_INDEX + 1), None)
        check(f"{label} partx 仅凭备份 GPT 仍可识别：分区 #2 起址 == {expect_target_lba}",
              p2 is not None and p2["start"] == expect_target_lba, str(pb))
    else:
        check(f"{label} partx 备份表回退识别", PARTX is not None, "partx 不可用或备份表识别失败")

    bp = blkid_probe(img)
    if bp is not None:
        check(f"{label} blkid 识别 PTTYPE=gpt 且 PTUUID == 盘 GUID",
              bp.get("PTTYPE") == "gpt" and bp.get("PTUUID", "").lower() == drill.DISK_GUID.lower(),
              str(bp))
    else:
        check(f"{label} blkid 可用性", BLKID is not None, "blkid 不可用或探测失败")


def assert_status_gpt(label: str, st: dict, expect: str) -> None:
    """页面状态里的实时 GPT 解析：expect = 'old'|'new'（两份表应一致指向）。"""
    g = st.get("gpt") or {}
    check(f"{label} 状态接口：主/备 GPT 均可识别", bool(g.get("both_recognized")),
          json.dumps({w: (g.get(w) or {}).get("error") for w in ("primary", "backup")}, ensure_ascii=False))
    check(f"{label} 状态接口：两份表均{expect == 'old' and '指向旧址' or '指向新址'}",
          (g.get("primary") or {}).get("target_points_to") == expect
          and (g.get("backup") or {}).get("target_points_to") == expect,
          f"primary={(g.get('primary') or {}).get('target_points_to')} "
          f"backup={(g.get('backup') or {}).get('target_points_to')}")


# ---------------------------------------------------------------- scenarios
def scenario_a(proc_holder: dict, tmpdir: str) -> None:
    log("=" * 70)
    log("场景 A：正常迁移（shift=3 MiB，全量）")
    st, j = http("GET", "/")
    html = ""
    try:
        with urllib.request.urlopen(BASE + "/", timeout=10) as r:
            html = r.read().decode()
    except Exception:
        pass
    check("首页 HTML 可访问且含中文标题", "分区右移迁移演练" in html and "app.js" in html)

    st, j = http("POST", "/api/reset")
    check("A 重置环境成功", st == 200 and j.get("ok"), str(j)[:200])
    st = wait_status(lambda s: not s["bootstrapping"] and s["state"] == "ready", timeout=60)
    check("A 重置后状态 ready", st is not None and st["state"] == "ready", str(st and st["state"]))

    # 迁移前：两份 GPT 都应指向原起址，且可被识别
    assert_status_gpt("A 迁移前", st, "old")
    g0 = host_parse_gpt(DATA_DIR / drill.DISK_NAME)
    check("A 迁移前 独立解析器：双表分区 #2 均在 LBA 16384（8 MiB）",
          g0["both_valid"]
          and all(next(e for e in g0[w]["entries"] if e["index"] == drill.TARGET_INDEX)["first"] == drill.PART_START_LBA
                  for w in ("primary", "backup")))
    save_evidence("A-gpt-before", g0)

    t0 = time.time()
    st, j = http("POST", "/api/migrate/start", {"shift_mib": 3, "interval_ms": 0})
    check("A 启动迁移 shift=3", st == 200 and j.get("ok"), str(j)[:300])

    final = wait_status(lambda s: s["state"] == "done" or s["state"] == "error", timeout=300)
    elapsed = time.time() - t0
    check("A 迁移到达 done", final is not None and final["state"] == "done",
          f"state={final and final['state']} err={final and final.get('error')} 用时={elapsed:.1f}s")
    save_evidence("A-final-status", final)
    evidence["A_elapsed_s"] = round(elapsed, 1)

    res = final and final.get("result") or {}
    check("A result.match=True", bool(res.get("match")), str(res)[:300])
    check("A 新起址=11 MiB", res.get("new_start_mib") == 11 and res.get("new_start_bytes") == 11 * MiB,
          f"new_start_mib={res.get('new_start_mib')}")
    check("A 腾出范围 [8MiB,11MiB) = 3 MiB",
          res.get("freed_start_bytes") == drill.PART_START and res.get("freed_end_bytes") == 11 * MiB
          and res.get("freed_bytes") == 3 * MiB and res.get("freed_mib") == 3, str(res)[:300])
    run = final["run"]
    check("A 提交块数=8192", run["committed_blocks"] == PART_BLOCKS, str(run["committed_blocks"]))
    check("A 累计写入字节=32 MiB", run["write_bytes_total"] == drill.PART_LEN, str(run["write_bytes_total"]))
    check("A 完成阶段标记 phase=done 且双表已更新", run.get("phase") == "done"
          and sorted(run.get("tables_updated") or []) == ["backup", "primary"],
          f"phase={run.get('phase')} tables={run.get('tables_updated')}")

    # 完成判据：状态接口里两份 GPT 均可识别且指向新址
    assert_status_gpt("A 完成后", final, "new")
    gres = res.get("gpt") or {}
    check("A result.gpt：双表识别+指向新址+保持性全通过",
          gres.get("both_recognized") is True and gres.get("both_point_to_new") is True
          and all((gres.get("preserved") or {}).values()),
          json.dumps(gres, ensure_ascii=False)[:400])
    check("A result.gpt：分区 #2 新起址 LBA 22528、唯一 GUID 不变",
          gres.get("target_first_lba") == 11 * MiB // 512
          and gres.get("target_unique_guid") == drill.TARGET_PART_GUID
          and gres.get("target_sectors") == drill.PART_SECTORS, json.dumps(gres)[:300])

    fp = final["footprint"]
    peak = max(fp["peak_apparent"], fp["peak_allocated"])
    check("A 镜像外峰值 <= 36 MiB", peak <= drill.EXTERNAL_LIMIT_BYTES,
          f"peak_app={fp['peak_apparent']} peak_alloc={fp['peak_allocated']} limit={drill.EXTERNAL_LIMIT_BYTES}")
    evidence["A_peak_apparent"] = fp["peak_apparent"]
    evidence["A_peak_allocated"] = fp["peak_allocated"]
    evidence["A_wal_bytes"] = final["wal"]["bytes"]
    evidence["A_wal_frames"] = final["wal"]["frames"]
    names = {f["name"] for f in fp["files"]}
    check("A 外部文件含 32MiB 原分区副本", drill.SNAPSHOT_NAME in names
          and (DATA_DIR / drill.SNAPSHOT_NAME).stat().st_size == drill.PART_LEN)
    check("A WAL 存在且非空", final["wal"]["exists"] and final["wal"]["bytes"] > 0, str(final["wal"]))

    for b in (0, 1, 2047, 4096, 6911, 8191, 1234, 7777):
        assert_read_matches_snapshot("A", b, shift_hint=3)

    verify_disk_region(3)
    # 三途径 GPT 核验（独立解析器 + partx 主表/仅备表 + blkid）
    assert_gpt_state("A", 11 * MiB // 512, tmpdir)

    rep = drill.replay_wal(DATA_DIR / drill.WAL_NAME)
    check("A WAL 回放：INIT shift=3 且为 gpt-v1 格式",
          rep.init and rep.init.get("shift_mib") == 3 and rep.init.get("disk_format") == "gpt-v1")
    check("A WAL 回放：COMMIT 8192 块", len(rep.commits) == PART_BLOCKS, f"commits={len(rep.commits)}")
    check("A WAL 回放：VERIFY 帧存在", rep.verify is not None and rep.verify.get("new_sha256"))
    check("A WAL 回放：GPT 帧 主+备 各一条", rep.gpt_done == {"primary", "backup"}
          and rep.frame_counts.get("GPT") == 2, str(rep.frame_counts))
    check("A WAL 回放：COMPLETE 记录存在且 match", rep.complete and rep.complete.get("match") is True)
    check("A WAL 累计记账字节=32MiB", rep.write_bytes_total == drill.PART_LEN)


def scenario_b(tmpdir: str) -> None:
    log("=" * 70)
    log("场景 B：暂停读块（shift=5，自动暂停于新搬 1700 块）")
    st, j = http("POST", "/api/reset")
    check("B 重置环境成功", st == 200 and j.get("ok"), str(j)[:200])
    wait_status(lambda s: not s["bootstrapping"] and s["state"] == "ready", timeout=60)

    st, j = http("POST", "/api/migrate/start",
                 {"shift_mib": 5, "interval_ms": 0, "auto_pause_after": 1700})
    check("B 启动 shift=5 且自动暂停点=1700", st == 200 and j.get("ok"), str(j)[:300])

    paused = wait_status(
        lambda s: s["state"] == "paused" and s.get("run") and s["run"]["committed_blocks"] >= 1700,
        timeout=180,
    )
    check("B 已在 1700 块后暂停", paused is not None and paused["state"] == "paused"
          and paused["run"]["committed_blocks"] == 1700,
          f"state={paused and paused['state']} committed={paused and paused['run']['committed_blocks']}")
    save_evidence("B-paused-status", paused)
    fp = paused["footprint"]
    peak = max(fp["peak_apparent"], fp["peak_allocated"])
    check("B 暂停时镜像外峰值 <= 36 MiB", peak <= drill.EXTERNAL_LIMIT_BYTES,
          f"peak={peak}")
    evidence["B_peak_apparent"] = fp["peak_apparent"]

    # 需求：新址字节校验通过前，两份 GPT 都必须保留原起址
    assert_status_gpt("B 暂停（校验前）", paused, "old")
    gb = host_parse_gpt(DATA_DIR / drill.DISK_NAME)
    check("B 暂停（校验前）独立解析器：双表分区 #2 仍在 LBA 16384",
          gb["both_valid"]
          and all(next(e for e in gb[w]["entries"] if e["index"] == drill.TARGET_INDEX)["first"] == drill.PART_START_LBA
                  for w in ("primary", "backup")))
    save_evidence("B-gpt-paused-old-start", gb)
    rep_b = drill.replay_wal(DATA_DIR / drill.WAL_NAME)
    check("B 暂停时 WAL 尚无 VERIFY/GPT/COMPLETE 帧",
          rep_b.verify is None and not rep_b.gpt_done and rep_b.complete is None,
          str(rep_b.frame_counts))

    # 降序拷贝 + shift=5MiB => d=1280；已搬最高 1700 块 => 原址逻辑块 [7772..8191] 被覆盖
    d = 5 * 256
    snap_path = DATA_DIR / drill.SNAPSHOT_NAME
    disk_path = DATA_DIR / drill.DISK_NAME

    def old_slot(b: int) -> bytes:
        with open(disk_path, "rb") as f:
            f.seek(drill.PART_START + b * BLOCK)
            return f.read(BLOCK)

    s8191 = host_block(snap_path, 8191)
    old8191 = old_slot(8191)
    check("B 暂停时块 #8191 原址槽已被目标内容覆盖", old8191 != s8191)
    check("B 覆盖 #8191 的正是新址块 #6911 的内容（重叠映射 j=i+d）",
          old8191 == host_block(snap_path, 8191 - d), f"d={d}")
    old8000 = old_slot(8000)
    check("B 块 #8000 原址被 #6720 内容覆盖", old8000 == host_block(snap_path, 8000 - d))
    check("B 块 #0 原址仍为原内容（尚未轮到）", old_slot(0) == host_block(snap_path, 0))
    check("B 块 #6492（下一块）原址仍完好", old_slot(6492) == host_block(snap_path, 6492))

    r_over = assert_read_matches_snapshot("B-暂停", 8191, shift_hint=5)
    save_evidence("B-read-block-8191-overwritten", r_over)
    check("B API 标记 #8191 旧槽不匹配/新址已含/WAL已提交",
          r_over["old_slot_matches_original"] is False
          and r_over["new_slot"]["new_slot_matches_original"] is True
          and r_over["new_slot"]["block_committed_in_wal"] is True,
          json.dumps({"old": r_over["old_slot_matches_original"], "new": r_over["new_slot"]}, ensure_ascii=False))

    r_low = assert_read_matches_snapshot("B-暂停", 0, shift_hint=5)
    check("B API 标记 #0 旧槽完好/新址未写/WAL未提交",
          r_low["old_slot_matches_original"] is True
          and r_low["new_slot"]["new_slot_matches_original"] is False
          and r_low["new_slot"]["block_committed_in_wal"] is False,
          json.dumps({"old": r_low["old_slot_matches_original"], "new": r_low["new_slot"]}, ensure_ascii=False))

    for b in (1, 1280, 6492, 7772, 7999):
        assert_read_matches_snapshot("B-暂停", b, shift_hint=5)

    # 暂停期间服务仍可读（上面的请求全部成功即证明）；再验证暂停态 API 健康
    st, h = http("GET", "/api/health")
    check("B 暂停期间 /api/health 正常", st == 200 and h.get("ok") and h.get("status") == "paused", str(h)[:200])

    t0 = time.time()
    st, j = http("POST", "/api/migrate/resume")
    check("B 点击继续成功", st == 200 and j.get("ok"), str(j)[:200])
    done = wait_status(lambda s: s["state"] == "done" or s["state"] == "error", timeout=300)
    check("B 续搬后到达 done", done is not None and done["state"] == "done",
          f"state={done and done['state']} err={done and done.get('error')} 用时={time.time()-t0:.1f}s")
    save_evidence("B-final-status", done)
    res = done["result"]
    check("B 完成布局 shift=5：新起址 13MiB，腾出 5MiB [8,13)",
          res["new_start_mib"] == 13 and res["freed_mib"] == 5 and res["freed_bytes"] == 5 * MiB, str(res)[:300])
    check("B 最终写入记账=32MiB、8192 块",
          done["run"]["write_bytes_total"] == drill.PART_LEN and done["run"]["committed_blocks"] == PART_BLOCKS)
    assert_status_gpt("B 完成后", done, "new")
    verify_disk_region(5)
    assert_gpt_state("B", 13 * MiB // 512, tmpdir)


def scenario_c(proc_holder: dict, tmpdir: str) -> None:
    log("=" * 70)
    log("场景 C：强停服务 + WAL 重启续搬（shift=2，慢速 70ms/块）")
    proc1 = proc_holder["proc"]
    logf1 = proc_holder["logf"]

    st, j = http("POST", "/api/reset")
    check("C 重置环境成功（在旧进程上）", st == 200 and j.get("ok"), str(j)[:200])
    wait_status(lambda s: not s["bootstrapping"] and s["state"] == "ready", timeout=60)

    st, j = http("POST", "/api/migrate/start",
                 {"shift_mib": 2, "interval_ms": 70, "auto_pause_after": None})
    check("C 启动慢速迁移 shift=2", st == 200 and j.get("ok"), str(j)[:300])

    pre = wait_status(
        lambda s: s["state"] == "running" and s.get("run") and s["run"]["committed_blocks"] >= 60,
        timeout=120,
    )
    check("C 强停前已搬 >=60 块", pre is not None and pre["run"]["committed_blocks"] >= 60,
          f"committed={pre and pre['run']['committed_blocks']}")
    pre_committed = pre["run"]["committed_blocks"]
    pre_write = pre["run"]["write_bytes_total"]
    pre_pid = pre["pid"]
    wal_before = (DATA_DIR / drill.WAL_NAME).stat().st_size
    log(f"C 强停前：pid={pre_pid} committed={pre_committed} write={pre_write} wal={wal_before}B")
    save_evidence("C-before-kill", {"status": pre, "pre_committed": pre_committed})
    # 拷贝中途：两份 GPT 必须仍指向原起址
    assert_status_gpt("C 强停前（拷贝中）", pre, "old")

    # —— 强停：SIGKILL 服务进程（等价 docker compose kill / docker kill）——
    log("C 发送 SIGKILL 强停 Flask 服务进程…")
    proc1.kill()
    try:
        rc = proc1.wait(timeout=10)
    except subprocess.TimeoutExpired:
        proc1.kill()
        rc = proc1.wait(timeout=5)
    check("C 服务进程被 SIGKILL（returncode=-9）", rc == -9, f"returncode={rc}")
    try:
        logf1.close()
    except Exception:
        pass
    down = wait_port_down(15)
    check("C 强停后端口 5000 关闭", down)
    check("C WAL 文件仍在磁盘上且非空", (DATA_DIR / drill.WAL_NAME).exists() and wal_before > 0)

    # —— 重启：等价 docker compose up -d（同一 DATA_DIR 卷）——
    log("C 重新启动服务进程（同 DATA_DIR，AUTO_RESUME=true）…")
    proc2, logf2 = start_server("e2e-server-c-restart.log")
    proc_holder["proc"] = proc2
    proc_holder["logf"] = logf2
    up = wait_health(60)
    check("C 重启后 /api/health 恢复", up)

    # 恢复期间试读：在续搬进行中反复读块，必须始终等于搬迁前内容
    recovery_states: list[str] = []
    read_during_ok = 0
    read_during_total = 0
    t0 = time.time()
    early = None
    while time.time() - t0 < 12:
        try:
            st, j = http("GET", "/api/status", timeout=5)
            if st == 200:
                recovery_states.append(j["state"])
                if early is None and j.get("recovery"):
                    early = j
                b = 100
                rst, rj = http("GET", f"/api/read?block={b}&shift=2", timeout=10)
                if rst == 200 and rj.get("ok"):
                    read_during_total += 1
                    snap_blk = host_block(DATA_DIR / drill.SNAPSHOT_NAME, b)
                    if rj["read"]["sha256"] == sha256(snap_blk):
                        read_during_ok += 1
        except Exception:
            pass
        if any(s == "done" for s in recovery_states):
            break
        time.sleep(0.4)
    save_evidence("C-recovery-early-status", early or {"note": "no recovery payload captured"})
    evidence["C_recovery_states_seen"] = sorted(set(recovery_states))
    check("C 恢复期间观察到 recovering/running 状态",
          any(s in ("recovering", "running") for s in recovery_states), str(sorted(set(recovery_states))))
    check(f"C 恢复期间试读全部返回搬迁前内容（{read_during_ok}/{read_during_total} 次）",
          read_during_total > 0 and read_during_ok == read_during_total,
          f"ok={read_during_ok} total={read_during_total}")

    final = wait_status(lambda s: s["state"] == "done" or s["state"] == "error", timeout=300)
    check("C 重启续搬到达 done", final is not None and final["state"] == "done",
          f"state={final and final['state']} err={final and final.get('error')}")
    save_evidence("C-final-status", final)

    res = final and final.get("result") or {}
    check("C 最终结果 shift=2：新起址 10MiB，腾出 [8,10) 2MiB",
          res.get("shift_mib") == 2 and res.get("new_start_mib") == 10
          and res.get("freed_mib") == 2 and res.get("freed_bytes") == 2 * MiB and res.get("match") is True,
          str(res)[:300])
    check("C 最终 8192 块全部提交", final["run"]["committed_blocks"] == PART_BLOCKS,
          str(final["run"]["committed_blocks"]))
    check("C 跨重启累计写入记账=32MiB（WAL 回放求和）",
          final["run"]["write_bytes_total"] == drill.PART_LEN,
          str(final["run"]["write_bytes_total"]))
    rec = final.get("recovery") or {}
    check("C WAL 回放恢复提交数 >= 强停前提交数",
          int(rec.get("replayed_committed_blocks", 0)) >= pre_committed,
          f"replayed={rec.get('replayed_committed_blocks')} pre_kill={pre_committed}")
    check("C 恢复信息记录在案", bool(rec), str(rec)[:300])
    assert_status_gpt("C 完成后", final, "new")

    verify_disk_region(2)
    assert_gpt_state("C", 10 * MiB // 512, tmpdir)

    rep = drill.replay_wal(DATA_DIR / drill.WAL_NAME)
    check("C 同一 WAL 续用：仅 1 条 INIT 且 shift=2", rep.init and rep.init.get("shift_mib") == 2)
    check("C WAL 最终 COMMIT=8192（含重启后续搬）", len(rep.commits) == PART_BLOCKS, f"commits={len(rep.commits)}")
    check("C WAL 含 VERIFY/GPT×2/COMPLETE", rep.verify is not None
          and rep.frame_counts.get("GPT") == 2 and rep.complete is not None
          and rep.complete.get("match") is True, str(rep.frame_counts))
    check("C WAL 累计字节=32MiB", rep.write_bytes_total == drill.PART_LEN)

    fp = final["footprint"]
    peak = max(fp["peak_apparent"], fp["peak_allocated"])
    check("C 强停续搬全程镜像外峰值 <= 36 MiB（峰值跨重启保留）", peak <= drill.EXTERNAL_LIMIT_BYTES,
          f"peak_app={fp['peak_apparent']} peak_alloc={fp['peak_allocated']}")
    evidence["C_peak_apparent"] = fp["peak_apparent"]
    evidence["C_peak_allocated"] = fp["peak_allocated"]
    evidence["C_pre_committed"] = pre_committed
    evidence["C_read_during_recovery"] = f"{read_during_ok}/{read_during_total}"

    # 续搬完成后再抽读若干块
    for b in (0, 255, 1000, 4096, 8191):
        assert_read_matches_snapshot("C-完成", b, shift_hint=2)


def scenario_d(proc_holder: dict, tmpdir: str) -> None:
    log("=" * 70)
    log("场景 D：单表更新暂停 → 强停 → 重启补齐双表（shift=4，正文零新增写入）")
    proc1 = proc_holder["proc"]
    logf1 = proc_holder["logf"]

    st, j = http("POST", "/api/reset")
    check("D 重置环境成功", st == 200 and j.get("ok"), str(j)[:200])
    wait_status(lambda s: not s["bootstrapping"] and s["state"] == "ready", timeout=60)

    st, j = http("POST", "/api/migrate/start",
                 {"shift_mib": 4, "interval_ms": 0, "pause_after_first_table": True})
    check("D 启动 shift=4 且“主表更新后暂停”", st == 200 and j.get("ok"), str(j)[:300])

    paused = wait_status(
        lambda s: s["state"] == "paused" and s.get("run")
        and (s["run"].get("tables_updated") or []) == ["primary"],
        timeout=300,
    )
    check("D 已停在“仅主 GPT 已更新”", paused is not None and paused["state"] == "paused",
          f"state={paused and paused['state']} tables={paused and paused['run'].get('tables_updated')}")
    save_evidence("D-paused-status", paused)
    run = paused["run"]
    check("D 暂停时正文 8192 块已全部提交", run["committed_blocks"] == PART_BLOCKS,
          str(run["committed_blocks"]))
    check("D 暂停时阶段=tables 且页面未报完成", run.get("phase") == "tables" and paused["state"] != "done",
          f"phase={run.get('phase')}")

    # 页面状态：主表指新址、备表仍指旧址，双表各自可识别
    gstat = paused.get("gpt") or {}
    check("D 状态接口：主表指新址 / 备表指旧址 / 双表可识别",
          (gstat.get("primary") or {}).get("target_points_to") == "new"
          and (gstat.get("backup") or {}).get("target_points_to") == "old"
          and gstat.get("both_recognized") is True
          and gstat.get("both_point_to_new") is False,
          json.dumps({w: (gstat.get(w) or {}).get("target_points_to") for w in ("primary", "backup")}))

    # 宿主机独立解析：主表新址 LBA 24576、备表旧址 LBA 16384
    new_lba = (drill.PART_START + 4 * MiB) // 512
    gd = host_parse_gpt(DATA_DIR / drill.DISK_NAME)
    check("D 独立解析器：主表 #2=LBA24576（新）/ 备表 #2=LBA16384（旧），双表各自有效",
          gd["both_valid"]
          and next(e for e in gd["primary"]["entries"] if e["index"] == drill.TARGET_INDEX)["first"] == new_lba
          and next(e for e in gd["backup"]["entries"] if e["index"] == drill.TARGET_INDEX)["first"] == drill.PART_START_LBA)
    save_evidence("D-gpt-one-table-updated", gd)

    # WAL：正文帧已齐、VERIFY=1、GPT=1、无 COMPLETE
    rep1 = drill.replay_wal(DATA_DIR / drill.WAL_NAME)
    fc1 = rep1.frame_counts
    check("D 强停前 WAL：BEGIN/COMMIT 各 8192、VERIFY=1、GPT=1、无 COMPLETE",
          fc1.get("BLOCK_BEGIN") == PART_BLOCKS and fc1.get("BLOCK_COMMIT") == PART_BLOCKS
          and fc1.get("VERIFY") == 1 and fc1.get("GPT") == 1 and "COMPLETE" not in fc1,
          str(fc1))
    wal_bytes_before = (DATA_DIR / drill.WAL_NAME).stat().st_size
    save_evidence("D-before-kill", {"status": paused, "wal_frame_counts": fc1, "wal_bytes": wal_bytes_before})

    # —— 强停 ——
    log("D 发送 SIGKILL 强停服务进程…")
    proc1.kill()
    try:
        rc = proc1.wait(timeout=10)
    except subprocess.TimeoutExpired:
        proc1.kill()
        rc = proc1.wait(timeout=5)
    check("D 服务进程被 SIGKILL（returncode=-9）", rc == -9, f"returncode={rc}")
    try:
        logf1.close()
    except Exception:
        pass
    check("D 强停后端口 5000 关闭", wait_port_down(15))

    # —— 用原卷重启：应补齐两份 GPT，且正文新增写入为零 ——
    log("D 用同一 DATA_DIR 重启服务（AUTO_RESUME=true）…")
    proc2, logf2 = start_server("e2e-server-d-restart.log")
    proc_holder["proc"] = proc2
    proc_holder["logf"] = logf2
    check("D 重启后 /api/health 恢复", wait_health(60))

    final = wait_status(lambda s: s["state"] == "done" or s["state"] == "error", timeout=300)
    check("D 重启后补齐双表并到达 done", final is not None and final["state"] == "done",
          f"state={final and final['state']} err={final and final.get('error')}")
    save_evidence("D-final-status", final)

    frun = final["run"]
    check("D 恢复新增正文写入为零（newly_copied=0 / 0 B）",
          frun["newly_copied"] == 0 and frun["body_write_bytes_this_run"] == 0,
          f"newly={frun['newly_copied']} bytes={frun['body_write_bytes_this_run']}")
    rec = final.get("recovery") or {}
    check("D 恢复回放：8192 块全部已提交、VERIFY 已过、主表已更",
          rec.get("replayed_committed_blocks") == PART_BLOCKS
          and rec.get("verify_done") is True
          and rec.get("gpt_tables_updated") == ["primary"],
          json.dumps(rec, ensure_ascii=False)[:300])

    rep2 = drill.replay_wal(DATA_DIR / drill.WAL_NAME)
    fc2 = rep2.frame_counts
    check("D 重启后 WAL：BEGIN/COMMIT 未新增（仍各 8192），GPT 1→2，COMPLETE=1",
          fc2.get("BLOCK_BEGIN") == PART_BLOCKS and fc2.get("BLOCK_COMMIT") == PART_BLOCKS
          and fc2.get("VERIFY") == 1 and fc2.get("GPT") == 2 and fc2.get("COMPLETE") == 1,
          f"before={fc1} after={fc2}")
    check("D 正文写入记账仍=32MiB（无新增）", rep2.write_bytes_total == drill.PART_LEN)

    assert_status_gpt("D 完成后", final, "new")
    res = final.get("result") or {}
    gres = res.get("gpt") or {}
    check("D result.gpt：双表识别+指新址+保持性全通过",
          gres.get("both_recognized") is True and gres.get("both_point_to_new") is True
          and all((gres.get("preserved") or {}).values()), json.dumps(gres)[:300])
    verify_disk_region(4)
    assert_gpt_state("D", new_lba, tmpdir)

    fp = final["footprint"]
    peak = max(fp["peak_apparent"], fp["peak_allocated"])
    check("D 全程镜像外峰值 <= 36 MiB", peak <= drill.EXTERNAL_LIMIT_BYTES, f"peak={peak}")
    evidence["D_peak_apparent"] = fp["peak_apparent"]
    evidence["D_wal_bytes_before_kill"] = wal_bytes_before
    evidence["D_frame_counts_before"] = fc1
    evidence["D_frame_counts_after"] = fc2


def main() -> int:
    if port_open():
        print(f"端口 {PORT} 已被占用，请先停止已在运行的 app.py / compose 服务", flush=True)
        return 2
    clean_data_dir()
    tmpdir = tempfile.mkdtemp(prefix="pmd-gpt-")
    log(f"DATA_DIR={DATA_DIR}")
    log(f"SERVER_PY={SERVER_PY} PYTHONPATH={EXTRA_PYTHONPATH or '(继承)'} PORT={PORT}")
    log(f"分区工具：partx={PARTX or '不可用'} blkid={BLKID or '不可用'}；临时目录={tmpdir}")

    proc, logf = start_server("e2e-server.log")
    holder = {"proc": proc, "logf": logf}
    failed_scenarios = []
    try:
        if not wait_health(90):
            log("首个服务启动失败，见 docs/e2e-server.log")
            print((ROOT / "docs" / "e2e-server.log").read_text(errors="replace")[-3000:])
            return 2
        log("服务已就绪，等待样盘/WAL 引导完成…")
        booted = wait_status(lambda s: not s["bootstrapping"], timeout=120)
        if booted is None:
            log("引导超时，见 docs/e2e-server.log")
            return 2
        log(f"引导完成，初始状态={booted['state']}；开始场景 A")
        try:
            scenario_a(holder, tmpdir)
        except Exception as exc:
            failed_scenarios.append("A")
            import traceback
            traceback.print_exc()
            check("场景 A 无异常", False, repr(exc))
        try:
            scenario_b(tmpdir)
        except Exception as exc:
            failed_scenarios.append("B")
            import traceback
            traceback.print_exc()
            check("场景 B 无异常", False, repr(exc))
        try:
            scenario_c(holder, tmpdir)
        except Exception as exc:
            failed_scenarios.append("C")
            import traceback
            traceback.print_exc()
            check("场景 C 无异常", False, repr(exc))
        try:
            scenario_d(holder, tmpdir)
        except Exception as exc:
            failed_scenarios.append("D")
            import traceback
            traceback.print_exc()
            check("场景 D 无异常", False, repr(exc))
    finally:
        kill_server(holder["proc"], holder["logf"])
        # 清理可能残留的进程组
        try:
            if holder["proc"].poll() is None:
                os.killpg(os.getpgid(holder["proc"].pid), signal.SIGKILL)
        except Exception:
            pass
        shutil.rmtree(tmpdir, ignore_errors=True)

    passed = sum(1 for c in checks if c["ok"])
    failed = len(checks) - passed
    summary = {
        "total_checks": len(checks),
        "passed": passed,
        "failed": failed,
        "failed_scenarios": failed_scenarios,
        "checks": checks,
        "metrics": evidence,
        "generated_at": time.strftime("%Y-%m-%d %H:%M:%S"),
    }
    save_evidence("summary", summary)
    (EVID / "summary.json").write_text(json.dumps(summary, ensure_ascii=False, indent=2))
    log("=" * 70)
    log(f"实测断言：{passed} 通过 / {failed} 失败；证据目录 docs/evidence/")
    if failed:
        log("失败项：")
        for c in checks:
            if not c["ok"]:
                log(f"  - {c['name']} :: {c['detail']}")
    return 1 if failed or failed_scenarios else 0


if __name__ == "__main__":
    sys.exit(main())
