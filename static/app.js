/* 分区右移迁移演练页 —— 原生 JS，无外部依赖 */
"use strict";

const MIB = 1024 * 1024;
const PART_START_MIB = 8;
const PART_LEN_MIB = 32;
const DISK_MIB = 64;
const BLOCKS = 8192;
const LIMIT_MIB = 36;

const STATE_TEXT = {
  booting: "环境初始化中",
  ready: "样盘就绪 · 可开始",
  running: "迁移进行中",
  paused: "已暂停（仍可试读）",
  recovering: "WAL 恢复/续搬中",
  done: "迁移完成 · 校验通过",
  error: "错误",
};
const LEVEL_TEXT = { info: "信息", warn: "警告", success: "成功", error: "错误" };

const $ = (id) => document.getElementById(id);

function fmtBytes(n) {
  if (n === null || n === undefined) return "–";
  if (n >= MIB) return `${(n / MIB).toFixed(3)} MiB（${Number(n).toLocaleString()} B）`;
  if (n >= 1024) return `${(n / 1024).toFixed(1)} KiB（${Number(n).toLocaleString()} B）`;
  return `${Number(n).toLocaleString()} B`;
}
function fmtMiB(n, digits = 2) {
  return n === null || n === undefined ? "–" : `${(n / MIB).toFixed(digits)} MiB`;
}
function hexAddr(n) {
  return "0x" + n.toString(16).toUpperCase().padStart(8, "0");
}
function esc(s) {
  return String(s == null ? "" : s).replace(/[&<>"']/g, (c) =>
    ({ "&": "&amp;", "<": "&lt;", ">": "&gt;", '"': "&quot;", "'": "&#39;" }[c]));
}

let lastStatus = null;
let firstLoad = true;

async function api(method, url, body) {
  const opts = { method, headers: {} };
  if (body !== undefined) {
    opts.headers["Content-Type"] = "application/json";
    opts.body = JSON.stringify(body);
  }
  const resp = await fetch(url, opts);
  let data = null;
  try { data = await resp.json(); } catch (_) { /* non-json */ }
  if (!resp.ok || (data && data.ok === false)) {
    throw new Error((data && data.error) || `请求失败 HTTP ${resp.status}`);
  }
  return data;
}

function flash(msg, kind = "") {
  const el = $("action-msg");
  el.textContent = msg || "";
  el.className = "action-msg" + (kind ? " " + kind : "");
}

/* ---------------- shift controls / layout diagram */
function currentShift() {
  const v = parseInt($("shift-input").value, 10);
  if (Number.isInteger(v) && v >= 1 && v <= 8) return v;
  return 3;
}

function syncShiftControls(v) {
  v = Math.max(1, Math.min(8, parseInt(v, 10) || 1));
  $("shift-range").value = String(v);
  $("shift-input").value = String(v);
  document.querySelectorAll(".quick-chip").forEach((c) => {
    c.classList.toggle("active", parseInt(c.dataset.s, 10) === v);
  });
  renderLayoutPreview(v);
  renderBars(v);
}

function buildQuickChips() {
  const box = $("shift-quick");
  for (let s = 1; s <= 8; s++) {
    const b = document.createElement("button");
    b.type = "button";
    b.className = "quick-chip";
    b.dataset.s = String(s);
    b.textContent = `${s} MiB`;
    b.addEventListener("click", () => syncShiftControls(s));
    box.appendChild(b);
  }
}

function renderRuler(container, boundariesMib) {
  container.className = "ruler";
  container.innerHTML = boundariesMib
    .map((m, i) => {
      const pct = (m / DISK_MIB) * 100;
      const cls = i === 0 ? "first" : i === boundariesMib.length - 1 ? "last" : "";
      return `<span class="${cls}" style="left:${pct}%">${m}M</span>`;
    })
    .join("");
}

function renderBars(S) {
  const before = [
    { name: "前部待扩容 [0,8) 8M", mib: 8, cls: "seg-front" },
    { name: "待迁分区旧位 [8,40) 32M", mib: 32, cls: "seg-old" },
    { name: "尾部 [40,64) 24M", mib: 24, cls: "seg-tail" },
  ];
  const after = [
    { name: "原前分区 [0,8)", mib: 8, cls: "seg-front" },
    { name: `腾出 [8,${8 + S}) ${S}M`, mib: S, cls: "seg-freed" },
    { name: `新分区 [${8 + S},${40 + S}) 32M`, mib: 32, cls: "seg-new" },
    { name: `尾部剩余 [${40 + S},64) ${24 - S}M`, mib: 24 - S, cls: "seg-tail" },
  ];
  const barHtml = (segs) =>
    segs
      .map((s) => `<div class="seg ${s.cls}" style="flex:${s.mib} 1 0" title="${esc(s.name)}">${s.mib >= 3 ? esc(s.name) : ""}</div>`)
      .join("");
  $("bar-before").innerHTML = barHtml(before);
  $("bar-after").innerHTML = barHtml(after);
  renderRuler($("labels-before"), [0, 8, 40, 64]);
  renderRuler($("labels-after"), [0, 8, 8 + S, 40 + S, 64]);
}

function renderLayoutPreview(S) {
  const newStart = PART_START_MIB + S;
  const newEnd = PART_START_MIB + PART_LEN_MIB + S;
  const freedBytes = S * MIB;
  $("layout-preview").innerHTML =
    `右移 <b>${S} MiB</b>（= ${S * 256} 个 4 KiB 块）：新起址 ` +
    `<b>${newStart} MiB</b>（${hexAddr(newStart * MIB)}，${(newStart * MIB).toLocaleString()} B），` +
    `新尾址 <b>${newEnd} MiB</b>；前方腾出范围 ` +
    `<span class="freed-num">[8 MiB, ${newStart} MiB)</span> = ${freedBytes.toLocaleString()} B ` +
    `（<span class="freed-num">${S} MiB</span>），前面的分区可扩容至 <b>${newStart} MiB</b> 结束。`;
}

/* ---------------- status rendering */
function renderBadge(st) {
  const badge = $("state-badge");
  const cls = `badge badge-${st.state === "booting" ? "booting" : st.state}`;
  badge.className = cls;
  let text = STATE_TEXT[st.state] || st.state;
  if (st.state === "running" && st.run) text = `迁移中 ${st.run.committed_blocks}/${BLOCKS}`;
  if (st.state === "paused" && st.run) text = `已暂停 ${st.run.committed_blocks}/${BLOCKS}`;
  if (st.state === "recovering" && st.recovery) text = `WAL 续搬 ${st.recovery.replayed_committed_blocks}/${BLOCKS}`;
  badge.textContent = text;
  $("pid-label").textContent = `pid=${st.pid}`;
}

function renderControls(st) {
  const s = st.state;
  $("btn-start").disabled = s !== "ready";
  $("btn-pause").disabled = s !== "running";
  $("btn-resume").disabled = s !== "paused";
  $("btn-reset").disabled = st.bootstrapping;
  $("btn-kill").disabled = false;
}

function renderProgress(st) {
  const run = st.run;
  const bar = $("progress-bar");
  const pct = run ? Math.round(run.progress * 100) : 0;
  bar.style.width = `${pct}%`;
  bar.className = "progress-bar" + (st.state === "done" ? " done" : st.state === "paused" ? " paused" : "");
  $("progress-pct").textContent = run ? `${pct}%` : "0%";
  if (!run) {
    $("progress-text").textContent = st.bootstrapping ? "样盘/日志初始化中…" : "尚未开始";
    $("progress-detail").textContent = st.error ? `错误：${st.error}` : "";
    return;
  }
  $("progress-text").textContent =
    `${STATE_TEXT[st.state]} · 已提交 ${run.committed_blocks.toLocaleString()} / ${run.total_blocks} 块` +
    (run.recovered ? "（WAL 恢复后继续）" : "");
  const parts = [
    `shift=${run.shift_mib} MiB`,
    `当前块号=${run.current_block === null ? "–" : run.current_block}（降序拷贝）`,
    `新起址=${run.new_start_mib} MiB`,
    `累计写入=${fmtBytes(run.write_bytes_total)}`,
  ];
  if (run.auto_pause_after) parts.push(`自动暂停点=新搬 ${run.auto_pause_after} 块`);
  if (run.paused_at && st.state === "paused") parts.push(`暂停于 ${run.paused_at}`);
  $("progress-detail").textContent = parts.join(" · ");
}

function renderMetrics(st) {
  const fp = st.footprint;
  $("fp-current").textContent = fmtMiB(fp.current_apparent, 3);
  $("fp-current-bytes").textContent = `表观 ${fmtBytes(fp.current_apparent)} · 实际分配 ${fmtBytes(fp.current_allocated)}`;
  $("fp-peak").textContent = fmtMiB(fp.peak_apparent, 3);
  $("fp-peak-bytes").textContent = `表观峰值 ${fmtBytes(fp.peak_apparent)} · 分配峰值 ${fmtBytes(fp.peak_allocated)}`;
  const ratio = Math.max(fp.peak_apparent, fp.peak_allocated) / st.constants.external_limit_bytes;
  const gauge = $("fp-gauge-bar");
  gauge.style.width = `${Math.min(100, ratio * 100).toFixed(1)}%`;
  gauge.classList.toggle("warn", ratio > 0.85);
  const within = fp.peak_allocated <= st.constants.external_limit_bytes && fp.peak_apparent <= st.constants.external_limit_bytes;
  const withinEl = $("fp-within");
  withinEl.textContent = within ? "未超限 ✓" : "已超限 ✗";
  withinEl.className = within ? "fp-ok" : "fp-bad";
  $("fp-limit-bytes").textContent = st.constants.external_limit_bytes.toLocaleString();

  const wb = st.run ? st.run.write_bytes_total : (st.result ? st.result.write_bytes : 0);
  $("write-bytes").textContent = fmtBytes(wb);
  $("write-mib").textContent = `${(wb / MIB).toFixed(3)} MiB / 32.000 MiB（8192 × 4096 B）`;
  $("wal-size").textContent = st.wal.exists ? fmtBytes(st.wal.bytes) : "无 WAL";
  $("wal-frames").textContent = st.wal.exists ? `${st.wal.frames} 个日志帧（INIT/BEGIN/COMMIT/COMPLETE）` : "开始迁移后生成写前日志";

  $("files-tbody").innerHTML = (fp.files || [])
    .filter((f) => f.name !== ".gitkeep")
    .map((f) => `<tr><td><code>${esc(f.name)}</code></td><td>${fmtBytes(f.size)}</td><td>${fmtBytes(f.allocated)}</td></tr>`)
    .join("") || `<tr><td colspan="3" class="hint">暂无文件</td></tr>`;
}

function renderRecovery(st) {
  const box = $("recovery-box");
  if (!st.recovery) { box.classList.add("hidden"); box.innerHTML = ""; return; }
  const r = st.recovery;
  box.classList.remove("hidden");
  box.innerHTML =
    `🛟 写前日志恢复信息：run=${esc(r.run_id || "–")}，右移 <b>${r.shift_mib}</b> MiB；` +
    `重启回放已提交 <b>${r.replayed_committed_blocks}/${BLOCKS}</b> 块，` +
    `在飞块 ${r.in_flight_count} 个（${r.in_flight_blocks.length ? r.in_flight_blocks.map((b) => "#" + b).join(", ") : "无"}）` +
    `，WAL 记账写入 ${fmtBytes(r.wal_write_bytes)}${r.torn_tail ? "；检测到残缺尾帧并已截断" : ""}。` +
    (st.state === "done" ? "续搬已完成并通过逐字节校验。" : "工作线程据此跳过已提交块、重放在飞块。");
}

function renderResult(st) {
  const card = $("result-card");
  const r = st.result;
  if (!r || !r.match) { card.classList.add("hidden"); return; }
  card.classList.remove("hidden");
  const newEnd = r.new_range[1];
  $("result-body").innerHTML = `
    <div class="result-grid">
      <div class="result-item"><div class="k">右移量</div><div class="v">${r.shift_mib} MiB（${r.shift_mib * 256} 块）</div></div>
      <div class="result-item"><div class="k">新起址（分区起点）</div><div class="v">${r.new_start_mib} MiB<br/>${hexAddr(r.new_start_bytes)}<br/><span style="font-size:11px;color:#7a869c">${r.new_start_bytes.toLocaleString()} B</span></div></div>
      <div class="result-item"><div class="k">新分区范围 / 新尾址</div><div class="v">[${(r.new_range[0] / MIB)} MiB, ${newEnd / MIB} MiB)</div></div>
      <div class="result-item"><div class="k">前面腾出的范围</div><div class="v" style="color:#15803d">[8 MiB, ${r.new_start_mib} MiB)<br/>共 ${r.freed_mib} MiB = ${r.freed_bytes.toLocaleString()} B</div></div>
      <div class="result-item"><div class="k">完成时间</div><div class="v" style="font-size:12.5px">${esc(r.finished_at)}</div></div>
      <div class="result-item"><div class="k">校验方式</div><div class="v" style="font-size:12.5px">新址 32 MiB 与原分区副本逐字节比对（SHA-256）</div></div>
    </div>
    <div class="sha-line">原分区 SHA-256：${esc(r.old_sha256)}</div>
    <div class="sha-line">新址分区 SHA-256：${esc(r.new_sha256)}</div>
    <div class="sha-line" style="border-color:#b7e4c7;background:#f0faf4">结论：两者完全相同，允许报告完成；前面腾出的 ${r.freed_mib} MiB 可分配给前方待扩容分区。</div>
  `;
}

function renderEvents(st) {
  $("event-log").innerHTML = (st.events || [])
    .map((e) => `<li><span class="t">${esc(e.time)}</span>` +
      `<span class="lv lv-${esc(e.level)}">${LEVEL_TEXT[e.level] || e.level}</span>` +
      `<span class="msg">${esc(e.msg)}</span></li>`)
    .join("");
}

function renderStatus(st) {
  lastStatus = st;
  renderBadge(st);
  renderControls(st);
  renderProgress(st);
  renderMetrics(st);
  renderRecovery(st);
  renderResult(st);
  renderEvents(st);
}

async function refresh() {
  try {
    const st = await api("GET", "/api/status");
    $("kill-banner").classList.add("hidden");
    renderStatus(st);
  } catch (e) {
    $("kill-banner").classList.remove("hidden");
  }
}

/* ---------------- block read */
async function doRead() {
  const b = parseInt($("block-input").value, 10);
  if (!Number.isInteger(b) || b < 0 || b >= BLOCKS) {
    $("read-result").innerHTML = `<div class="read-placeholder" style="color:var(--danger)">块号必须是 0～${BLOCKS - 1} 的整数</div>`;
    return;
  }
  const shiftRaw = $("read-shift-input").value.trim();
  const qs = new URLSearchParams({ block: String(b) });
  if (shiftRaw) qs.set("shift", shiftRaw);
  $("raw-link").href = `/api/read/raw?block=${b}`;
  $("read-result").innerHTML = `<div class="read-placeholder">正在读取块 #${b} 的搬迁前内容…</div>`;
  try {
    const data = await api("GET", `/api/read?${qs.toString()}`);
    renderRead(data.read);
  } catch (e) {
    $("read-result").innerHTML = `<div class="read-placeholder" style="color:var(--danger)">试读失败：${esc(e.message)}</div>`;
  }
}

function renderRead(r) {
  const flags = [];
  if (r.old_slot_matches_original) {
    flags.push(`<span class="flag good">旧址槽位仍是原内容</span>`);
  } else {
    flags.push(`<span class="flag bad">旧址槽位已被覆盖（读到的仍是搬迁前副本）</span>`);
  }
  if (r.new_slot) {
    const n = r.new_slot;
    if (n.new_slot_matches_original) {
      flags.push(`<span class="flag good">新址偏移 ${n.new_offset_mib} MiB 已含本块原内容</span>`);
    } else {
      flags.push(`<span class="flag info">新址偏移 ${n.new_offset_mib} MiB 尚未写入本块</span>`);
    }
    flags.push(n.block_committed_in_wal
      ? `<span class="flag good">WAL 已 COMMIT 块 #${r.block}</span>`
      : `<span class="flag info">WAL 尚未 COMMIT 块 #${r.block}</span>`);
  }
  $("read-result").innerHTML = `
    <div class="read-meta">
      <div class="kv"><span class="k">逻辑块号</span><span class="v">#${r.block} / ${BLOCKS - 1}（4 KiB）</span></div>
      <div class="kv"><span class="k">分区内偏移</span><span class="v">${r.partition_relative_offset.toLocaleString()} B</span></div>
      <div class="kv"><span class="k">对应旧绝对偏移</span><span class="v">${r.old_offset.toLocaleString()} B（${r.old_offset_mib} MiB，${hexAddr(r.old_offset)}）</span></div>
      <div class="kv"><span class="k">试读数据源</span><span class="v">${esc(r.source)}（搬迁前副本）</span></div>
      <div class="kv" style="grid-column:1/-1"><span class="k">SHA-256</span><span class="v">${r.sha256}</span></div>
      <div class="kv"><span class="k">CRC32</span><span class="v">${r.crc32}</span></div>
    </div>
    <div class="flag-row">${flags.join("")}</div>
    <pre class="hex-pre">${esc(r.hex_dump)}</pre>
  `;
}

/* ---------------- wiring */
function wire() {
  buildQuickChips();
  syncShiftControls($("shift-input").value);

  $("shift-range").addEventListener("input", (e) => syncShiftControls(e.target.value));
  $("shift-input").addEventListener("input", (e) => syncShiftControls(e.target.value));

  $("btn-start").addEventListener("click", async () => {
    const S = currentShift();
    const interval = parseInt($("interval-input").value, 10) || 0;
    const apRaw = $("autopause-input").value.trim();
    const body = { shift_mib: S, interval_ms: interval };
    if (apRaw) body.auto_pause_after = parseInt(apRaw, 10);
    $("btn-start").disabled = true;
    flash(`正在启动右移 ${S} MiB 迁移…`);
    try {
      await api("POST", "/api/migrate/start", body);
      flash(`迁移已启动：右移 ${S} MiB`, "ok");
      await refresh();
    } catch (e) {
      flash(`启动失败：${e.message}`, "err");
      await refresh();
    }
  });

  $("btn-pause").addEventListener("click", async () => {
    try { await api("POST", "/api/migrate/pause"); flash("已请求暂停（当前块写完后停在边界）", "ok"); await refresh(); }
    catch (e) { flash(`暂停失败：${e.message}`, "err"); }
  });

  $("btn-resume").addEventListener("click", async () => {
    try { await api("POST", "/api/migrate/resume"); flash("已继续迁移", "ok"); await refresh(); }
    catch (e) { flash(`继续失败：${e.message}`, "err"); }
  });

  $("btn-reset").addEventListener("click", async () => {
    if (!confirm("确定重置？将删除样盘、原分区副本与 WAL，并重新生成 64 MiB 样盘。")) return;
    $("btn-reset").disabled = true;
    flash("正在重置样盘环境（重建 64 MiB 样盘与 32 MiB 副本）…");
    try {
      await api("POST", "/api/reset");
      $("read-result").innerHTML = `<div class="read-placeholder">环境已重置。输入块号后点击“试读”。</div>`;
      flash("环境已重置，可以开始新演练", "ok");
      await refresh();
    } catch (e) {
      flash(`重置失败：${e.message}`, "err");
      await refresh();
    }
  });

  $("btn-kill").addEventListener("click", async () => {
    if (!confirm("将对 Flask 服务进程发送 SIGKILL（强停）。\n之后需执行 docker compose up -d 或重新运行 python app.py。\n确定继续？")) return;
    try {
      await api("POST", "/api/system/force-kill");
      flash("强停指令已发出，服务即将退出…", "err");
    } catch (e) {
      flash(`强停请求失败：${e.message}`, "err");
    }
  });

  $("btn-read").addEventListener("click", doRead);
  $("block-input").addEventListener("keydown", (e) => { if (e.key === "Enter") doRead(); });
  $("read-shift-input").addEventListener("keydown", (e) => { if (e.key === "Enter") doRead(); });

  setInterval(() => {
    $("clock").textContent = new Date().toLocaleTimeString("zh-CN", { hour12: false });
  }, 1000);
  $("clock").textContent = new Date().toLocaleTimeString("zh-CN", { hour12: false });

  refresh().then(() => {
    if (firstLoad) { firstLoad = false; doRead(); }
  });
  setInterval(refresh, 1000);
}

document.addEventListener("DOMContentLoaded", wire);
