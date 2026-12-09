#!/usr/bin/env python3
"""分区右移演练 —— 端到端实测脚本（仅标准库）。

用与 Docker Compose 相同的方式启动同一个 Flask 应用（``python app.py``，
DATA_DIR 指向项目 ``data/``，即 compose 中 ``./data:/data`` 的宿主机对应目录），
依次实测：

  A. 正常迁移（shift=3 MiB，全量跑完 + 完成校验 + 读块核对 + 占用/计量）
  B. 暂停读块（shift=5 MiB，新搬 1700 块后自动暂停；核对被覆盖原址、试读内容）
  C. 强停续搬（shift=2 MiB 慢速迁移中 SIGKILL 服务进程，重启后 WAL 回放续搬）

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
import subprocess
import sys
import time
import urllib.error
import urllib.request
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))
import drill  # noqa: E402  （纯标准库核心模块）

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


# ---------------------------------------------------------------- scenarios
def scenario_a(proc_holder: dict) -> None:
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

    rep = drill.replay_wal(DATA_DIR / drill.WAL_NAME)
    check("A WAL 回放：INIT shift=3", rep.init and rep.init.get("shift_mib") == 3)
    check("A WAL 回放：COMMIT 8192 块", len(rep.commits) == PART_BLOCKS, f"commits={len(rep.commits)}")
    check("A WAL 回放：COMPLETE 记录存在且 match", rep.complete and rep.complete.get("match") is True)
    check("A WAL 累计记账字节=32MiB", rep.write_bytes_total == drill.PART_LEN)


def scenario_b() -> None:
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
    verify_disk_region(5)


def scenario_c(proc_holder: dict) -> None:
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

    verify_disk_region(2)

    rep = drill.replay_wal(DATA_DIR / drill.WAL_NAME)
    check("C 同一 WAL 续用：仅 1 条 INIT 且 shift=2", rep.init and rep.init.get("shift_mib") == 2)
    check("C WAL 最终 COMMIT=8192（含重启后续搬）", len(rep.commits) == PART_BLOCKS, f"commits={len(rep.commits)}")
    check("C WAL 含 COMPLETE", rep.complete is not None and rep.complete.get("match") is True)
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


def main() -> int:
    if port_open():
        print(f"端口 {PORT} 已被占用，请先停止已在运行的 app.py / compose 服务", flush=True)
        return 2
    clean_data_dir()
    log(f"DATA_DIR={DATA_DIR}")
    log(f"SERVER_PY={SERVER_PY} PYTHONPATH={EXTRA_PYTHONPATH or '(继承)'} PORT={PORT}")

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
            scenario_a(holder)
        except Exception as exc:
            failed_scenarios.append("A")
            import traceback
            traceback.print_exc()
            check("场景 A 无异常", False, repr(exc))
        try:
            scenario_b()
        except Exception as exc:
            failed_scenarios.append("B")
            import traceback
            traceback.print_exc()
            check("场景 B 无异常", False, repr(exc))
        try:
            scenario_c(holder)
        except Exception as exc:
            failed_scenarios.append("C")
            import traceback
            traceback.print_exc()
            check("场景 C 无异常", False, repr(exc))
    finally:
        kill_server(holder["proc"], holder["logf"])
        # 清理可能残留的进程组
        try:
            if holder["proc"].poll() is None:
                os.killpg(os.getpgid(holder["proc"].pid), signal.SIGKILL)
        except Exception:
            pass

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
