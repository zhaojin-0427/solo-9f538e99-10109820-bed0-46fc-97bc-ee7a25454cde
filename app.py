"""Flask 迁移演练页入口。

运行（开发/演练）::

    pip install -r requirements.txt
    python app.py            # 默认 DATA_DIR=./data，端口 5000

Docker Compose 下由 docker-compose.yml 注入 DATA_DIR=/data 并挂载 ./data。
"""

from __future__ import annotations

import hashlib
import os
import signal
import threading
import time
from pathlib import Path

from flask import Flask, jsonify, render_template, request, Response

from drill import (
    Engine,
    MigrationError,
    MAX_SHIFT_MIB,
    MIN_SHIFT_MIB,
    PART_BLOCKS,
)

ROOT = Path(__file__).resolve().parent
DATA_DIR = Path(os.environ.get("DATA_DIR", str(ROOT / "data")))
PORT = int(os.environ.get("PORT", "5000"))
AUTO_RESUME = os.environ.get("AUTO_RESUME", "true").strip().lower() in ("1", "true", "yes", "on")
RESUME_INTERVAL_MS = int(os.environ.get("RESUME_INTERVAL_MS", "0") or 0)

app = Flask(
    __name__,
    template_folder=str(ROOT / "templates"),
    static_folder=str(ROOT / "static"),
)
app.config["JSON_AS_ASCII"] = False

engine = Engine(DATA_DIR, auto_resume=AUTO_RESUME, resume_interval_ms=RESUME_INTERVAL_MS)


@app.get("/")
def index():
    return render_template("index.html")


@app.get("/api/health")
def health():
    st = engine.status()
    return jsonify(
        ok=True,
        status=st["state"],
        bootstrapping=st["bootstrapping"],
        pid=os.getpid(),
        time=st["server_time"],
    )


@app.get("/api/status")
def api_status():
    return jsonify(engine.status())


@app.post("/api/reset")
def api_reset():
    try:
        return jsonify({"ok": True, "status": engine.reset()})
    except MigrationError as exc:
        return jsonify({"ok": False, "error": str(exc)}), 409
    except Exception as exc:  # noqa: BLE001
        return jsonify({"ok": False, "error": f"{type(exc).__name__}: {exc}"}), 500


@app.post("/api/migrate/start")
def api_start():
    body = request.get_json(silent=True) or {}
    try:
        shift = int(body.get("shift_mib"))
    except (TypeError, ValueError):
        return jsonify({"ok": False, "error": "shift_mib 必须是 1~8 的整数 MiB"}), 400
    interval = body.get("interval_ms", 0)
    auto_pause = body.get("auto_pause_after")
    try:
        interval = int(interval)
    except (TypeError, ValueError):
        return jsonify({"ok": False, "error": "interval_ms 必须是整数"}), 400
    if auto_pause not in (None, "", 0):
        try:
            auto_pause = int(auto_pause)
        except (TypeError, ValueError):
            return jsonify({"ok": False, "error": "auto_pause_after 必须是整数块号"}), 400
    else:
        auto_pause = None
    pft_raw = body.get("pause_after_first_table", False)
    if isinstance(pft_raw, str):
        pause_first_table = pft_raw.strip().lower() in ("1", "true", "yes", "on")
    else:
        pause_first_table = bool(pft_raw)
    try:
        status = engine.start(
            shift,
            interval_ms=interval,
            auto_pause_after=auto_pause,
            pause_after_first_table=pause_first_table,
        )
    except MigrationError as exc:
        return jsonify({"ok": False, "error": str(exc)}), 409
    except Exception as exc:  # noqa: BLE001
        return jsonify({"ok": False, "error": f"{type(exc).__name__}: {exc}"}), 500
    return jsonify({"ok": True, "status": status})


@app.post("/api/migrate/pause")
def api_pause():
    try:
        return jsonify({"ok": True, "status": engine.pause()})
    except MigrationError as exc:
        return jsonify({"ok": False, "error": str(exc)}), 409


@app.post("/api/migrate/resume")
def api_resume():
    try:
        return jsonify({"ok": True, "status": engine.resume()})
    except MigrationError as exc:
        return jsonify({"ok": False, "error": str(exc)}), 409


@app.get("/api/read")
def api_read():
    try:
        block = int(request.args.get("block", ""))
    except (TypeError, ValueError):
        return jsonify({"ok": False, "error": "block 必须是 0~8191 的整数块号"}), 400
    shift_raw = request.args.get("shift")
    shift_hint = None
    if shift_raw not in (None, ""):
        try:
            shift_hint = int(shift_raw)
        except (TypeError, ValueError):
            return jsonify({"ok": False, "error": "shift 必须是整数 MiB"}), 400
        if not (MIN_SHIFT_MIB <= shift_hint <= MAX_SHIFT_MIB):
            return jsonify({"ok": False, "error": f"shift 须在 {MIN_SHIFT_MIB}~{MAX_SHIFT_MIB}"}), 400
    try:
        return jsonify({"ok": True, "read": engine.read_block(block, shift_hint=shift_hint)})
    except MigrationError as exc:
        return jsonify({"ok": False, "error": str(exc)}), 400


@app.get("/api/read/raw")
def api_read_raw():
    try:
        block = int(request.args.get("block", ""))
        data = engine.read_block_bytes(block)
    except (TypeError, ValueError):
        return jsonify({"ok": False, "error": "block 必须是 0~8191 的整数块号"}), 400
    except MigrationError as exc:
        return jsonify({"ok": False, "error": str(exc)}), 400
    resp = Response(data, mimetype="application/octet-stream")
    resp.headers["Content-Length"] = str(len(data))
    resp.headers["X-Block"] = str(block)
    resp.headers["X-Block-Sha256"] = hashlib.sha256(data).hexdigest()
    resp.headers["Cache-Control"] = "no-store"
    return resp


@app.post("/api/system/force-kill")
def api_force_kill():
    """演练用：0.4 s 后对本进程发 SIGKILL，模拟“强停服务”。

    在 Docker Compose 下容器会退出（restart=no），随后执行
    ``docker compose up -d`` 即由 WAL 回放续搬。
    """

    def _die() -> None:
        time.sleep(0.4)
        os.kill(os.getpid(), signal.SIGKILL)

    threading.Thread(target=_die, name="self-sigkill", daemon=True).start()
    return jsonify(
        ok=True,
        message="服务将在 0.4 秒后被 SIGKILL；请用 docker compose up -d（或原生重启 python app.py）恢复",
    )


@app.errorhandler(404)
def not_found(_err):
    if request.path.startswith("/api/"):
        return jsonify({"ok": False, "error": "not found"}), 404
    return render_template("index.html"), 404


if __name__ == "__main__":
    # 演练用途：单进程 + 线程（引擎状态在进程内；切勿开多 worker）。
    app.run(host="0.0.0.0", port=PORT, debug=False, use_reloader=False, threaded=True)
