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
  done: "迁移完成 · 双表已指新址",
  error: "错误",
};
const LEVEL_TEXT = { info: "信息", warn: "警告", success: "成功", error: "错误" };
const PHASE_TEXT = {
  copy: "① 拷贝分区正文",
  verify: "② 新址字节校验",
  tables: "③ 更新主/备 GPT",
  validate: "④ 双表识别核验",
  done: "已完成",
};
const POINTS_TEXT = { old: "指向旧址", new: "指向新址", other: "指向异常" };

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
    { name: "#1 front-expand [~0,8) 8M", mib: 8, cls: "seg-front" },
    { name: "#2 payload32 旧位 [8,40) 32M", mib: 32, cls: "seg-old" },
    { name: "空闲 [40,60) 20M", mib: 20, cls: "seg-free" },
    { name: "#3 tail-anchor [60,62) 4M", mib: 4, cls: "seg-p3" },
    { name: "空闲 [62,64) 2M", mib: 2, cls: "seg-free" },
  ];
  const after = [
    { name: "#1 front-expand [0,8)", mib: 8, cls: "seg-front" },
    { name: `腾出 [8,${8 + S}) ${S}M`, mib: S, cls: "seg-freed" },
    { name: `#2 新位 [${8 + S},${40 + S}) 32M`, mib: 32, cls: "seg-new" },
    { name: `空闲 [${40 + S},60) ${20 - S}M`, mib: 20 - S, cls: "seg-free" },
    { name: "#3 tail-anchor [60,62)", mib: 4, cls: "seg-p3" },
    { name: "空闲 [62,64) 2M", mib: 2, cls: "seg-free" },
  ];
  const barHtml = (segs) =>
    segs
      .map((s) => `<div class="seg ${s.cls}" style="flex:${s.mib} 1 0" title="${esc(s.name)}">${s.mib >= 3 ? esc(s.name) : ""}</div>`)
      .join("");
  $("bar-before").innerHTML = barHtml(before);
  $("bar-after").innerHTML = barHtml(after);
  renderRuler($("labels-before"), [0, 8, 40, 60, 62, 64]);
  renderRuler($("labels-after"), [0, 8, 8 + S, 40 + S, 60, 62, 64]);
}

function renderLayoutPreview(S) {
  const newStart = PART_START_MIB + S;
  const newEnd = PART_START_MIB + PART_LEN_MIB + S;
  const freedBytes = S * MIB;
  const newLba = 16384 + S * 2048;
  $("layout-preview").innerHTML =
    `右移 <b>${S} MiB</b>（= ${S * 256} 个 4 KiB 块）：分区 #2 新起址 ` +
    `<b>${newStart} MiB</b>（LBA ${newLba.toLocaleString()}，${hexAddr(newStart * MIB)}），` +
    `新尾址 <b>${newEnd} MiB</b>；前方腾出范围 ` +
    `<span class="freed-num">[8 MiB, ${newStart} MiB)</span> = ${freedBytes.toLocaleString()} B ` +
    `（<span class="freed-num">${S} MiB</span>），分区 #1 可扩容至 <b>${newStart} MiB</b> 结束。`;
}

/* ---------------- GPT panels */
function gptPanelHtml(title, subtitle, t) {
  if (!t) return `<h3>${title}</h3><div class="read-placeholder">无数据</div>`;
  if (!t.valid) {
    return `<h3>${title}<span class="flag bad">不可识别</span></h3>` +
      `<div class="gpt-kv"><span class="k">位置</span><span class="v">${esc(subtitle)}</span></div>` +
      `<div class="gpt-kv"><span class="k">错误</span><span class="v">${esc(t.error || "未知")}</span></div>`;
  }
  const pt = t.target_points_to;
  const ptCls = pt === "new" ? "good" : pt === "old" ? "info" : "bad";
  const ptText = pt === "new" ? "指向新址 ✓" : pt === "old" ? "仍指向旧址" : "指向异常";
  return `<h3>${title}<span class="flag good">可识别 ✓</span></h3>` +
    `<div class="gpt-kv"><span class="k">位置</span><span class="v">${esc(subtitle)}</span></div>` +
    `<div class="gpt-kv"><span class="k">分区 #2 起址</span><span class="v">LBA ${Number(t.target_first_lba).toLocaleString()}（${t.target_first_mib} MiB） <span class="flag ${ptCls}">${ptText}</span></span></div>` +
    `<div class="gpt-kv"><span class="k">my_lba / alternate</span><span class="v">${t.my_lba} / ${t.alternate_lba}</span></div>` +
    `<div class="gpt-kv"><span class="k">头 CRC32 / 表项 CRC32</span><span class="v">${t.header_crc32} / ${t.entries_crc32}</span></div>` +
    `<div class="gpt-kv"><span class="k">盘 GUID</span><span class="v">${esc(t.disk_guid)}</span></div>`;
}

function renderGpt(st) {
  const g = st.gpt;
  const pri = $("gpt-primary");
  const bak = $("gpt-backup");
  const wrap = $("gpt-entries-wrap");
  const crit = $("gpt-criterion");
  if (!g || !g.available) {
    pri.innerHTML = `<div class="read-placeholder">${esc((g && g.error) || "样盘初始化中…")}</div>`;
    bak.innerHTML = `<div class="read-placeholder">…</div>`;
    wrap.innerHTML = "";
    crit.className = "gpt-criterion pending";
    crit.textContent = "等待样盘就绪…";
    return;
  }
  pri.innerHTML = gptPanelHtml("主 GPT", `头 LBA ${g.header_lba_primary} · 表项 LBA ${g.entries_lba_primary}–33`, g.primary);
  bak.innerHTML = gptPanelHtml("备份 GPT", `表项 LBA ${g.entries_lba_backup}–131070 · 头 LBA ${g.header_lba_backup}`, g.backup);

  const src = g.primary.valid ? g.primary : g.backup.valid ? g.backup : null;
  if (src) {
    const rows = src.entries
      .map((e) => {
        const cls = e.index === g.target_index ? "target" : "";
        return `<tr class="${cls}">` +
          `<td>#${e.number}</td><td>${esc(e.name)}</td>` +
          `<td title="${esc(e.type_guid)}">${esc(e.type_guid.slice(0, 13))}…</td>` +
          `<td title="${esc(e.unique_guid)}">${esc(e.unique_guid.slice(0, 13))}…</td>` +
          `<td>${e.first_lba.toLocaleString()}</td><td>${e.last_lba.toLocaleString()}</td>` +
          `<td>${e.sectors.toLocaleString()}</td><td>${(e.first_bytes / MIB).toFixed(3)} MiB</td></tr>`;
      })
      .join("");
    wrap.innerHTML =
      `<table class="gpt-entries"><thead><tr>` +
      `<th>编号</th><th>名称</th><th>类型 GUID</th><th>唯一 GUID</th>` +
      `<th>起址 LBA</th><th>末址 LBA</th><th>长度(扇区)</th><th>起址(字节)</th>` +
      `</tr></thead><tbody>${rows}</tbody></table>` +
      `<div class="hint" style="margin-top:6px">表项来自${g.primary.valid ? "主" : "备份"} GPT（高亮行为待迁分区 #2）；` +
      `保护性 MBR：${g.protective_mbr ? "在位 ✓" : "缺失 ✗"}；主/备交叉引用：${g.consistent ? "一致 ✓" : "不一致/未齐"}</div>`;
  } else {
    wrap.innerHTML = `<div class="read-placeholder">两份 GPT 均不可识别</div>`;
  }

  if (g.both_recognized && g.both_point_to_new) {
    crit.className = "gpt-criterion ok";
    crit.textContent = `✓ 完成判据已满足：主/备 GPT 均可被分区工具独立识别，分区 #2 均指向新址 LBA ${Number(g.target_new_first_lba).toLocaleString()}。`;
  } else {
    const desc = (t) => (!t.valid ? "不可识别" : POINTS_TEXT[t.target_points_to] || "未知");
    crit.className = "gpt-criterion pending";
    crit.textContent =
      `完成判据未满足：主表［${desc(g.primary)}］/ 备表［${desc(g.backup)}］。` +
      "新址字节校验通过前两份表都保持原起址；两份表都被识别且指向新址后页面才报完成。";
  }
}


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
    `阶段=${PHASE_TEXT[run.phase] || run.phase}`,
    `shift=${run.shift_mib} MiB`,
    `当前块号=${run.current_block === null ? "–" : run.current_block}（降序拷贝）`,
    `新起址=${run.new_start_mib} MiB（LBA ${run.new_start_lba.toLocaleString()}）`,
    `累计正文写入=${fmtBytes(run.write_bytes_total)}`,
    `本次新增正文写入=${fmtBytes(run.body_write_bytes_this_run)}`,
  ];
  if (run.tables_updated && run.tables_updated.length) {
    parts.push(`GPT 已更新=${run.tables_updated.map((t) => (t === "primary" ? "主表" : "备表")).join("+")}`);
  }
  if (run.verify_done) parts.push("新址字节校验=已通过");
  if (run.auto_pause_after) parts.push(`自动暂停点=新搬 ${run.auto_pause_after} 块`);
  if (run.pause_after_first_table) parts.push("已设置=主表更新后暂停");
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
  $("wal-frames").textContent = st.wal.exists ? `${st.wal.frames} 个日志帧（INIT/BEGIN/COMMIT/VERIFY/GPT/COMPLETE）` : "开始迁移后生成写前日志";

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
    `在飞块 ${r.in_flight_count} 个（${r.in_flight_blocks.length ? r.in_flight_blocks.map((b) => "#" + b).join(", ") : "无"}），` +
    `新址字节校验 ${r.verify_done ? "已通过" : "未完成"}，GPT 已更新 ${(r.gpt_tables_updated || []).length}/2 份` +
    `${(r.gpt_tables_updated || []).length ? "（" + r.gpt_tables_updated.map((t) => (t === "primary" ? "主表" : "备表")).join("+") + "）" : ""}` +
    `，WAL 记账写入 ${fmtBytes(r.wal_write_bytes)}${r.torn_tail ? "；检测到残缺尾帧并已截断" : ""}。` +
    (st.state === "done" ? "续搬已完成：双表均指向新址。" : "工作线程据此跳过已提交块、补齐校验与 GPT 表。");
}

function renderResult(st) {
  const card = $("result-card");
  const r = st.result;
  if (!r || !r.match) { card.classList.add("hidden"); return; }
  card.classList.remove("hidden");
  const newEnd = r.new_range[1];
  const g = r.gpt || {};
  const preserved = g.preserved || {};
  const presText = [
    preserved.number ? "编号 ✓" : "编号 ✗",
    preserved.guid ? "唯一 GUID ✓" : "唯一 GUID ✗",
    preserved.length ? "长度 ✓" : "长度 ✗",
    preserved.others ? "其他表项 ✓" : "其他表项 ✗",
  ].join(" · ");
  $("result-body").innerHTML = `
    <div class="result-grid">
      <div class="result-item"><div class="k">右移量</div><div class="v">${r.shift_mib} MiB（${r.shift_mib * 256} 块）</div></div>
      <div class="result-item"><div class="k">新起址（分区 #2 起点）</div><div class="v">${r.new_start_mib} MiB<br/>LBA ${Number(g.target_first_lba || 0).toLocaleString()}<br/><span style="font-size:11px;color:#7a869c">${hexAddr(r.new_start_bytes)} · ${r.new_start_bytes.toLocaleString()} B</span></div></div>
      <div class="result-item"><div class="k">新分区范围 / 新尾址</div><div class="v">[${(r.new_range[0] / MIB)} MiB, ${newEnd / MIB} MiB)</div></div>
      <div class="result-item"><div class="k">前面腾出的范围</div><div class="v" style="color:#15803d">[8 MiB, ${r.new_start_mib} MiB)<br/>共 ${r.freed_mib} MiB = ${r.freed_bytes.toLocaleString()} B</div></div>
      <div class="result-item"><div class="k">GPT 双表识别</div><div class="v" style="font-size:12.5px">主表 ✓ 可识别 / 指新址<br/>备表 ✓ 可识别 / 指新址</div></div>
      <div class="result-item"><div class="k">表项保持性</div><div class="v" style="font-size:12.5px">${presText}</div></div>
      <div class="result-item"><div class="k">完成时间</div><div class="v" style="font-size:12.5px">${esc(r.finished_at)}</div></div>
      <div class="result-item"><div class="k">校验方式</div><div class="v" style="font-size:12.5px">新址 32 MiB 逐字节比对（SHA-256）＋ 主/备 GPT 独立解析核验</div></div>
    </div>
    <div class="sha-line">原分区 SHA-256：${esc(r.old_sha256)}</div>
    <div class="sha-line">新址分区 SHA-256：${esc(r.new_sha256)}</div>
    <div class="sha-line">分区 #2 唯一 GUID（迁移前后不变）：${esc(g.target_unique_guid || "–")}　·　长度 ${Number(g.target_sectors || 0).toLocaleString()} 扇区（32 MiB）　·　主表头 CRC ${esc(g.primary_header_crc32 || "–")}　备表头 CRC ${esc(g.backup_header_crc32 || "–")}</div>
    <div class="sha-line" style="border-color:#b7e4c7;background:#f0faf4">结论：新址字节与原分区完全相同，且主/备 GPT 均可被分区工具独立识别、分区 #2 均指向新址 —— 允许报告完成；前面腾出的 ${r.freed_mib} MiB 可分配给分区 #1 扩容。</div>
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
  renderGpt(st);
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
    if ($("pause-table-input").checked) body.pause_after_first_table = true;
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
