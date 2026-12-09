# 实现与实测报告：虚拟盘分区右移 Flask 迁移演练

> 任务：给虚拟盘前面的分区扩容，先把后面的 32 MiB 分区在 64 MiB raw 样盘上向右挪
> 1～8 MiB；Flask 演练页支持整 MiB 右移量、按分区内 4 KiB 块号试读；迁移/恢复期间
> 试读必须恒为搬迁前内容；可在“原址部分已被目标内容覆盖、尚未搬完”时暂停、暂停可读、
> 可强停服务；用写前日志从原卷重启续搬；新址与原分区逐字节相同才报完成并显示新起址与
> 前面腾出范围；镜像之外持久盘占用峰值 ≤ 36 MiB，页面报告峰值与累计写入字节；
> Docker Compose 启动；交付前核对并实跑三类场景。

**结论**：应用与编排交付物已完成；自动化端到端实测 **116 项断言全部通过**，覆盖
正常迁移、暂停读块（含原址被覆盖的字节级证据）、SIGKILL 强停后 WAL 重启续搬；
页面“强停服务”按钮链路另行手工验证通过；镜像外持久占用峰值实测 **≈32.95 MiB**
（上限 36 MiB，余量 ≈3.05 MiB），全量迁移累计写入 **33,554,432 B（32 MiB）**。

**环境限制（如实说明）**：本次工作所在的智能体沙箱本身是无特权容器，没有
`docker`/`docker compose` 二进制、没有 `/var/run/docker.sock`，且 `unshare -U`
被禁止（无法 rootless 运行守护进程），因此 **`docker compose build/up` 未能在该
沙箱内实际执行**。作为等价验证，我用与 Compose 完全相同的启动命令
（`python app.py`、`DATA_DIR` 指向项目 `data/`——即 compose 中 `./data:/data`
的宿主机目录、`AUTO_RESUME=true`）在本机 Python 3.11 + Flask 3.1.3 下实跑了
全部场景，强停采用真实 `SIGKILL`（与 `docker compose kill` 等价）并重启同一
数据目录。Dockerfile/compose 已通过 YAML 解析、依赖版本与路径核对；在有 Docker
的主机上执行 `docker compose up --build -d` 即可按 README 复现。

---

## 1. 交付物

| 文件 | 作用 |
| --- | --- |
| `drill.py` | 纯标准库核心：样盘确定性生成、WAL 帧日志与回放、迁移状态机/后台线程、占用采样器、试读 |
| `app.py` | Flask 路由、页面与 JSON API、`/api/system/force-kill` 自毁端点、进程入口 |
| `templates/index.html` | 中文演练页（布局图、参数、控制、试读、计量、结果、事件流） |
| `static/style.css`、`static/app.js` | 样式与原生 JS（1 s 轮询、无外部 CDN 依赖） |
| `Dockerfile` | `python:3.12-slim` + `Flask==3.1.3`，`DATA_DIR=/data`，单进程启动 |
| `docker-compose.yml` | 服务 `partition-move-drill`：`5000:5000`、`./data:/data`、健康检查、`AUTO_RESUME=true` |
| `requirements.txt` | `Flask==3.1.3`（与本机实测版本一致） |
| `scripts/e2e_native.py` | 三场景端到端实测（标准库；自动拉起/强杀/重启服务；116 条断言；证据落盘） |
| `scripts/run_e2e_native.sh` | 本机实测入口（缺 Flask 时尝试 pip 安装） |
| `README.md` | 运行与操作手册、API、设计说明、限制 |
| `docs/evidence/summary.json` 等 | 最后一次全绿运行的逐条断言与状态快照 |
| `docs/e2e-native-run.log`、`docs/e2e-server*.log`、`docs/manual-demo-server.log` | 实测控制台与服务日志 |
| `data/.gitkeep` | 运行期状态目录占位；样盘/副本/WAL 首启自动生成（已清理本次实测产物） |

## 2. 实现说明

### 2.1 布局与块数学

- 样盘 `sample-disk.img`：`64 MiB = 67,108,864 B`，共 16,384 个 4 KiB 块。
- 待迁分区 P：`PART_START = 8 MiB = 8,388,608 B`，`PART_LEN = 32 MiB`，
  区间 `[8 MiB, 40 MiB)`，逻辑块号 `b ∈ [0, 8192)`（`PART_BLOCKS=8192`）。
- 右移量 `S ∈ {1..8}` 整 MiB；新起址 `new_start = 8 + S` MiB，新尾址
  `40 + S` MiB，最大 `48 MiB < 64 MiB`，不越界。
- 因为 `1 MiB = 256 × 4 KiB`，右移的块偏移恒为 `d = 256·S` 个块；
  新址块 `i` 的物理写入位置恰好落在旧分区逻辑槽 `i + d` 上（块对齐、无半块重叠）。
- 前面腾出范围：`[8 MiB, 8 + S MiB)`，长度 `S MiB`，即前方待扩容分区可扩展到
  新起址 `8 + S` MiB。页面与完成结果同时给出 MiB、字节数与十六进制地址
  （如 S=3 → 新起址 `11 MiB = 11,534,336 B = 0x00B00000`）。

### 2.2 样盘内容

`build_sample()` 生成确定性内容：每个 4 KiB 块前 64 字节为头部
（magic `GSBDISK1`、区域标签 `FRONT/PART/TAIL`、种子、块序号与
`GSB-MOVE|PART|000123|4K` 标识），其余 512 个 8 字节字由 splitmix64
按 `(区域种子, 块号)` 填充。相同输入永远得到相同字节，因此：

- 暂停时可直接从块头看出“这个旧槽现在装的是哪个块”；
- E2E 可用 `drill.gen_block()` 独立再生成期望块与副本比对；
- 不依赖随机种子或外部数据。

首启（或重置）时在写样盘的同时，把分区 `[8,40) MiB` 原样复制为
`original-partition.bin`（32 MiB，原子替换 + fsync），并计算 SHA-256。

### 2.3 迁移算法：降序拷贝 + 逐块核对

工作线程按块号 **8191 → 0 降序**处理（`drill.py:767`）。右移重叠场景下，
新址块 `i` 会覆盖旧槽 `i+d`（块号更大、地址更高）；降序保证被覆盖的高号源块
早已拷贝，而当前块 `b` 自己的旧槽只会被更低号的 `b-d` 写入覆盖（那是后续才
处理的块），所以每个源块在读取时必定完好。实现还在每次读取后把源块与不可变
副本 `original-partition.bin` 对应块逐字节比较，不一致立即 `error` 中止，
杜绝在被破坏的源上继续搬运。

每块的持久化顺序（写前日志语义）：

1. `BLOCK_BEGIN` 帧：`{b, crc32(源块), old_off, new_off}`，append+flush+fsync；
2. `os.pwrite` 4096 B 到新偏移，`os.fsync(disk_fd)`；
3. `BLOCK_COMMIT` 帧：`{b, bytes:4096}`，append+flush+fsync；
4. 内存进度（已提交集合、累计字节、当前块）加锁更新。

控制：`gate` Event 实现块边界暂停（手动暂停 / `auto_pause_after` 一次性自动
暂停点）；节拍 `interval_ms` 以 20 ms 切片等待，暂停可在 ~20 ms 内生效；
`cancel_event` 供重置取消并唤醒等待。自动暂停点触发一次后即消费
（`auto_pause = None`），避免“继续后立刻再次暂停”。

暂停现场的覆盖范围由已提交集合推算：旧逻辑块 `j` 已被覆盖当且仅当
`j-d ∈ committed`。例如 S=5（d=1280）、自动暂停于新搬 1700 块
（已提交 `{6492..8191}`），则原址被覆盖区间为 `[7772..8191]`。

### 2.4 试读一致性（核心需求）

`GET /api/read` 与 `/api/read/raw` **一律从 `original-partition.bin` 读取**
逻辑块 `b` 的搬迁前字节（`os.pread`，与迁移写路径互不干扰），因此无论镜像
当前处于“未开始 / 部分覆盖 / 暂停 / 强停后恢复中 / 已完成”，试读都返回
搬迁前对应块内容。响应同时附带实时诊断：

- `old_slot_matches_original`：镜像旧绝对偏移处当前字节是否仍等于原块
  （暂停演示中为 false，直观证明原址已被目标内容覆盖）；
- `new_slot.*`：按当前/指定 shift 计算的新偏移处是否已含本块、WAL 是否已 COMMIT；
- `sha256`、`crc32`、256 行十六进制+ASCII dump。

页面③把这些标记渲染成绿/红徽标；`/api/read/raw` 返回原始 4096 B 并带
`X-Block-Sha256` 头，可用 `curl`/`cmp`/`dd` 独立核对。

### 2.5 WAL 与强停续搬

`wal.log` 为追加式二进制帧：文件头 `GSBWAL1` + 版本；每帧
`u32 frame_len | u32 type | u32 payload_len | JSON payload | u32 crc32`。
类型：`INIT`（run 参数、shift、布局、副本 SHA）、`BLOCK_BEGIN`、
`BLOCK_COMMIT`、`COMPLETE`。每帧单独 open/append/flush/fsync。

启动引导 `_bootstrap()`：

1. 样盘/副本缺失则重建；打开只读 fd；
2. `replay_wal()` 顺序校验帧 CRC；尾部残缺帧（SIGKILL 发生在帧写入中途）
   截断到 `valid_bytes`；CRC 中段错误则置 `error` 要求重置；
3. 有 `INIT` 且无 `COMPLETE` → 用 COMMIT 集合重建进度、计算 BEGIN 无 COMMIT
   的“在飞块”，页面给出恢复信息；`AUTO_RESUME=true`（Compose 默认）时立即
   拉起工作线程：跳过已 COMMIT 块，对在飞块重新读源（幂等）并重写；
   `AUTO_RESUME=false` 时停在 `paused` 等页面“继续”；
4. 有 `COMPLETE` → 直接恢复 done 结果供页面展示。

累计写入字节以 WAL COMMIT 记账为准（`sum(commit.bytes)`），跨重启不丢；
正常完成时恰为 `8192 × 4096 = 33,554,432 B`。

### 2.6 完成判定

全部 8192 块 COMMIT 后，`_verify_and_finish()` 从镜像新起址顺序读满 32 MiB
计算 SHA-256，与 `original-partition.bin` 的 SHA 比较；不一致时定位首个差异
块并置 `error`（不报完成、不写 COMPLETE）。一致才追加 `COMPLETE` 帧并置
`done`，结果含：`new_start_mib/bytes`、新旧区间、`freed_start/end/bytes/mib`、
双 SHA-256、完成时间。页面⑤据此显示新起址与“前面腾出的范围”。

### 2.7 镜像外占用峰值与写入计量

`FootprintSampler` 守护线程每 0.25 s 遍历 `DATA_DIR`，统计除样盘镜像
`sample-disk.img` 及其 `*.tmp` 暂存文件之外的所有文件的表观大小
（`st_size`）与实际分配（`st_blocks*512`），维护当前值与峰值；峰值创新高时
原子写 `footprint.json`，使**强停重启后峰值记录延续**。页面④仪表盘以
36 MiB（`37,748,736 B`）为满量程画 gauge，超 85% 变橙、超限变红，并显示
“未超限 ✓”。另展示搬迁累计写入字节、WAL 大小/帧数与外部文件清单。

预算构成（实测）：副本 32 MiB（33,554,432 B）+ 全量 WAL 979,362 B（0.934 MiB，
16,386 帧 = 1 INIT + 8192×2 + 1 COMPLETE）+ `footprint.json`/`.gitkeep`
（≤4 KiB 分配）。峰值分配口径 **34,549,760 B = 32.949 MiB ≤ 36 MiB**。

### 2.8 Web 与页面

Flask 单进程、`threaded=True`、关闭 reloader/debug（引擎状态与迁移线程在
进程内，禁止多 worker）。页面为无构建步骤的原生 HTML/CSS/JS：

- ① 迁移前/后 64 MiB 分段条形图与 MiB 标尺，右移滑块/数字/快捷 chip 联动，
  实时预览新起址、十六进制地址与腾出区间；
- ② 开始（可填块间 ms、自动暂停块数）、暂停、继续、重置、强停自身；
  进度条/当前块/状态徽标/恢复信息条/操作提示；
- ③ 块号试读：元数据、SHA/CRC、覆盖徽标、256 行 hex dump、原始块下载；
- ④ 占用 gauge 与计量；⑤ 完成核验卡；⑥ 事件流（1 s 轮询 `/api/status`）；
  连接中断时显示“请 `docker compose up -d` 后刷新”横幅。

### 2.9 Docker Compose

`Dockerfile` 基于 `python:3.12-slim`，先拷 `requirements.txt` 装依赖（层缓存），
再拷 `app.py drill.py templates static`，设 `DATA_DIR=/data`、
`AUTO_RESUME=true`、`RESUME_INTERVAL_MS=0`，`EXPOSE 5000`，`VOLUME /data`，
CMD `python app.py`；镜像内 `PYTHONDONTWRITEBYTECODE=1`。
`docker-compose.yml` 构建并命名 `partition-move-drill:latest`，映射
`5000:5000`，挂载 `./data:/data`（即页面计量的“镜像之外持久盘”目录），
`restart: "no"`（强停后显式 `up -d` 演练重启），带 Python urllib 健康检查
（slim 镜像无 curl）与 `start_period: 20s`。

---

## 3. 实测记录

### 3.1 方法

- 语法：`python3 -m py_compile drill.py app.py scripts/e2e_native.py` 通过；
  `node --check static/app.js` 通过；`docker-compose.yml` 经 PyYAML 解析、
  键/端口/卷/健康检查核对通过；`requirements.txt` 钉版 `Flask==3.1.3`
  与本机实测导入版本一致。
- 自动化：`PMD_PYTHONPATH=/tmp/pylibs PMD_SERVER_PYTHON=/usr/bin/python3
  python3 scripts/e2e_native.py`（沙箱无 venv/pip 模块，用 get-pip 引导到
  `/tmp/pip-lib` 并把 Flask 3.1.3 装到 `/tmp/pylibs`；被测应用代码与交付
  完全相同）。脚本在 `127.0.0.1:5000` 自行拉起 `python app.py` 子进程，
  每场景间调 `/api/reset`；场景 C 用 `proc.kill()`（SIGKILL，returncode=-9）
  强停并在同一 `DATA_DIR=/workspace/data` 重启新进程。
- 最后一次干净运行（2026-12-08 21:56:39–21:57:57）：
  **`实测断言：116 通过 / 0 失败`**，退出码 0；逐条结果见
  `docs/evidence/summary.json`，完整日志 `docs/e2e-native-run.log`
  （116 个 `[PASS]`、0 个 `[FAIL]`）。

### 3.2 场景 A：正常迁移（S=3 MiB，全量）

- 重置→`ready`→启动；18.6 s 内到达 `done`（含每块 3 次 fsync 的保守记账）。
- 结果：`new_start_mib=11`、`new_start_bytes=11,534,336`；
  腾出 `[8, 11) MiB = 3,145,728 B（3 MiB）`；`match=true`；
  提交 8192/8192；`write_bytes_total=33,554,432`。
- 主机侧独立校验：从 `sample-disk.img` 偏移 11 MiB 读 32 MiB 的 SHA-256
  与 `original-partition.bin` 一致；`drill.replay_wal()` 回放得 INIT shift=3、
  COMMIT 8192、COMPLETE.match=true、记账 32 MiB。
- 试读核对块 `{0,1,2047,4096,6911,8191,1234,7777}`：API SHA-256、
  `/api/read/raw` 原始字节、`drill.gen_block()` 生成值三者与副本全部一致
  （每块 3 条断言 × 8）。
- 计量：峰值表观 34,532,710 B（32.933 MiB）、分配 34,545,664 B
  （32.945 MiB）；WAL 979,362 B / 16,386 帧；`within_limit=true`。
- 证据：`docs/evidence/A-final-status.json`。

### 3.3 场景 B：暂停读块（S=5 MiB，新搬 1700 块自动暂停）

- 约 4 s 到达 `paused`，`committed=1700`，服务健康检查 `status=paused`。
- 字节级覆盖现场（直接读宿主机镜像，不经过读 API）：
  - `#8191` 旧槽（`8 MiB + 8191×4K`）**已不等于**副本块 8191，而恰好等于
    副本块 `#6911`（=8191−d，d=1280）——与重叠映射 `j=i+d` 完全吻合；
  - `#8000` 旧槽等于副本 `#6720`（=8000−1280）；
  - `#0`、`#6492`（下一块）旧槽仍为原内容。
- 暂停期间试读（核心需求）：`#8191`、`#0`、`#1`、`#1280`、`#6492`、
  `#7772`、`#7999` 的 API SHA 与 raw 字节全部等于搬迁前副本；其中
  `#8191` 的响应标记为 `old_slot_matches_original=false`、
  `new_slot_matches_original=true`、`block_committed_in_wal=true`；
  `#0` 标记为旧槽完好、新址未写、WAL 未提交——页面语义与磁盘实际一致。
  完整响应快照：`docs/evidence/B-read-block-8191-overwritten.json`
  （含全量 hex dump 与 SHA `5cc26036…7de57d4`，即块 8191 的搬迁前内容）。
- 暂停时峰值表观 33,754,105 B（32.190 MiB），未超限。
- 点“继续”后（修复一次性暂停后）约 20 s 跑完：`done`；
  新起址 13 MiB、腾出 `[8,13) MiB` 5 MiB；8192 块、32 MiB 记账；
  主机侧偏移 13 MiB 的 32 MiB SHA 与副本一致。
- 证据：`docs/evidence/B-paused-status.json`、`B-final-status.json`。

### 3.4 场景 C：强停续搬（S=2 MiB，70 ms/块，迁移中 SIGKILL）

- 慢速启动后轮询到 `committed=63`（`write=258,048 B = 63×4096`，
  WAL 7,992 B），记录 `C-before-kill.json`。
- `proc.kill()` 强杀服务：进程 `returncode=-9`；15 s 内端口 5000 关闭；
  `wal.log` 仍在磁盘。
- 用同一 `DATA_DIR` 重启 `python app.py`（`AUTO_RESUME=true`）：
  `/api/health` 恢复；启动回放得到
  `recovery.replayed_committed_blocks=63`、`in_flight_count=0`
  （强停发生在第 63 块提交后的节拍睡眠中）、`wal_write_bytes=258048`、
  `torn_tail=false`（见 `C-recovery-early-status.json`）。
- **恢复期间**以 0.4 s 间隔连续 30 次读 `block=100&shift=2`，
  **30/30 的 SHA-256 等于副本块 100**（`C_read_during_recovery=30/30`）；
  状态轮询观察到 `running`（恢复线程已把 `recovering` 转为 running）。
- 续搬到达 `done`：shift=2 → 新起址 **10 MiB（0x00A00000）**、
  腾出 `[8,10) MiB` 2 MiB、`match=true`、双 SHA 相等；
  `committed=8192`、跨重启 WAL 求和 `write_bytes_total=33,554,432`；
  最终 WAL 同一文件续用（仅 1 条 INIT）、COMMIT=8192、含 COMPLETE；
  主机侧偏移 10 MiB 的 32 MiB SHA 与副本一致；完成后抽读
  `{0,255,1000,4096,8191}` 全部逐字节一致。
- 全程峰值（峰值记录跨重启保留）：表观 34,533,893 B（32.934 MiB）、
  分配 34,549,760 B（**32.949 MiB < 36 MiB**）。
- 证据：`docs/evidence/C-before-kill.json`、`C-final-status.json`、
  `summary.json`。

### 3.5 页面“强停服务”按钮链路手工演练（端口 5001、独立 `/tmp` 数据目录、S=4）

- 全新空目录启动即自动生成样盘与副本（首启自举验证）；
  `GET /`、`/static/app.js`（200，17,948 B）、`/static/style.css`
  （200，14,600 B）均正常。
- 启动 S=4、`auto_pause_after=800` → 暂停时 `committed=800`、
  WAL 1601 帧（1 INIT + 1600 块帧）、峰值 32.092 MiB。
  （说明：S=4 时覆盖旧分区需 K≥1025，K=800 时新址写入尚落在旧分区之后的
  尾部区域，故块 8191 旧槽如实显示“仍为原内容”、新址块 8191 已含原内容——
  页面标记与算法一致；覆盖现场以场景 B 的参数为准。）
- `POST /api/system/force-kill` 返回 `{ok:true}`；约 0.4 s 后服务进程
  （pid 2544）被 SIGKILL，端口 5001 拒绝连接。
- 同目录重启（pid 2648）：回放 `replayed_committed_blocks=800`、
  `wal_bytes=96,267`；自动续搬至 `done`：新起址 12 MiB、腾出 4 MiB、
  `match=true`、SHA 相等、8192 块/32 MiB、峰值分配 32.949 MiB。
- 服务日志：`docs/manual-demo-server.log`。

### 3.6 预算核对表

| 项 | 实测值 | 限额/期望 | 结论 |
| --- | --- | --- | --- |
| 镜像外持久占用峰值（分配口径，场景 C 全程） | 34,549,760 B = 32.949 MiB | ≤ 36 MiB = 37,748,736 B | ✅ 余量 3,198,976 B（3.05 MiB） |
| 全量迁移累计写入（WAL 记账） | 33,554,432 B = 32 MiB | 8192×4096 | ✅ |
| WAL 帧数/大小（全量） | 16,386 帧 / 979,362 B | 元数据型日志 | ✅ 约 0.93 MiB |
| 新址 vs 原分区 | SHA-256 相等（A/B/C 三个 shift） | 逐字节相同才完成 | ✅ |
| 暂停/恢复期试读 | B 暂停 7 块 + C 恢复 30 次 + 完成后抽读 | 恒为搬迁前内容 | ✅ 全部一致 |
| 右移量校验 | 仅 1～8 整 MiB（服务端校验） | 需求范围 | ✅ |

### 3.7 实跑过程中发现并修复的问题（核对改动的价值）

1. **采样器误计样盘暂存文件**：初版排除规则只排除 `sample-disk.img`，
   首启原子建盘期间的 `sample-disk.img.tmp`（64 MiB）被计入“镜像之外”，
   峰值一度虚高到 ~64 MiB。已改为排除镜像名及其 `*.tmp` 前缀，复测峰值
   回到 ≈32.95 MiB。
2. **恢复路径方法名缺失**：`_bootstrap()` 的自动续搬调用了未定义的
   `_spawn_worker()`，强停重启后进入 `error`（首轮 E2E 场景 C 抓到
   `AttributeError`）。已补统一的 `_spawn_worker()` 并在启动/继续/恢复
   三处复用；第二轮起 C 全绿。
3. **自动暂停重复触发**：自动暂停条件是 `newly >= N` 的电平判断，恢复后
   同一线程在第 N+1 块再次命中并重新暂停，导致场景 B 续搬后卡在 paused
   （第二轮 112/114 时抓到，事件流显示“1700 暂停→继续→1701 再暂停”）。
   已改为触发一次后置空 `auto_pause`；第三轮 116/116。
4. **测试脚本自身缺陷**：`host_block()` 漏写 `return`，导致字节比对拿到
   `None` 连锁报错；已修复并增加引导完成等待，避免与首启建盘竞态。
5. 修复了 `drill.py` 一处括号语法错误（py_compile 首轮即拦截）。

---

## 4. 在有 Docker 的环境复现

```bash
cd <项目根目录>
docker compose up --build -d          # 构建并启动；首启自动生成 ./data 样盘
curl -s http://localhost:5000/api/health
# 浏览器打开 http://localhost:5000
```

三类演练（也可用页面操作）：

```bash
# A 正常迁移：页面选 3 MiB → 开始；或
curl -s -X POST localhost:5000/api/migrate/start -H 'Content-Type: application/json' \
  -d '{"shift_mib":3,"interval_ms":0}'
# 轮询直到 state=done：
watch -n1 "curl -s localhost:5000/api/status | python3 -m json.tool | grep -E 'state|new_start_mib|freed_mib|peak_allocated|write_bytes_total'"

# B 暂停读块：shift=5、搬 1700 块自动暂停
curl -s -X POST localhost:5000/api/reset >/dev/null
curl -s -X POST localhost:5000/api/migrate/start -H 'Content-Type: application/json' \
  -d '{"shift_mib":5,"interval_ms":0,"auto_pause_after":1700}'
curl -s 'localhost:5000/api/read?block=8191&shift=5' | python3 -m json.tool   # 仍返回原块
curl -s 'localhost:5000/api/read/raw?block=8191' -o /tmp/b8191.bin
dd if=./data/original-partition.bin bs=4096 skip=8191 count=1 | cmp - /tmp/b8191.bin && echo MATCH
curl -s -X POST localhost:5000/api/migrate/resume

# C 强停续搬
curl -s -X POST localhost:5000/api/reset >/dev/null
curl -s -X POST localhost:5000/api/migrate/start -H 'Content-Type: application/json' \
  -d '{"shift_mib":2,"interval_ms":70}'
sleep 5
docker compose kill                    # 等价页面 POST /api/system/force-kill
docker compose up -d                   # WAL 回放自动续搬；观察 /api/status 的 recovery
```

本机（无 Docker）一键等价实测：`./scripts/run_e2e_native.sh`。

## 5. 未完成项与限制

1. **Docker Compose 未在本沙箱实跑**（环境无 Docker 守护进程/socket、
   无特权且禁用 user namespace）。Compose/Dockerfile 已做静态与依赖核对，
   应用层用同一入口、同一数据布局完成了含真实 SIGKILL 重启的全量实测；
   仍需在具备 Docker 的主机执行一次 `docker compose up --build` 做最终
   容器级确认（预期无差异：代码不依赖 Linux 特有行为，仅用 stdlib + Flask）。
2. **未做真实浏览器自动化**（沙箱无浏览器）。前端通过 `node --check`、
   静态资源 200、API 全链路与 JSON 形状核对；页面交互逻辑经人工审查，
   但未在真实浏览器中点击渲染截图。
3. **WAL 残缺尾帧截断路径**有实现与回放/截断代码，但实测中的 SIGKILL 都
   落在帧间/睡眠窗口（`torn_tail=false`），未人工制造半帧来验证截断分支；
   CRC 中段损坏分支同理未做故障注入。
4. 样盘是**确定性图案 raw 盘**而非含真实文件系统/分区表的镜像；任务焦点是
   块搬迁一致性与演练机制，未实现真实分区表（MBR/GPT）更新与文件系统
   resize——页面给出的“腾出范围”是布局语义，不操作真实分区表。
5. 采用 Flask 内置服务器、单进程单副本（刻意保证引擎内存状态与迁移线程
   一致）；未引入 gunicorn/多 worker，也无认证/多租户，定位为本地教学演练。
6. 强停验证到进程级 SIGKILL（与 `docker compose kill` 等价），未模拟
   主机断电/磁盘写故障；每块数据与 WAL 均 fsync，协议按崩溃恢复设计。
7. 本次未创建 git commit（用户未要求提交）；全部交付物在 `/workspace`
   工作树中，`docs/evidence/` 与 `*.log` 按 `.gitignore` 规则不进 git
   跟踪，但文件均在磁盘上可供查阅。

## 6. 交付前核对

- `python3 -m py_compile`（drill.py / app.py / scripts/e2e_native.py）通过；
  `node --check static/app.js` 通过；`docker-compose.yml` YAML 解析通过。
- 全量 E2E：116/116 PASS（`docs/evidence/summary.json`）；
  手工强停按钮链路通过（`docs/manual-demo-server.log`）。
- 运行期大文件（64 MiB 样盘、32 MiB 副本、WAL）与 `__pycache__` 已从
  `data/` 清理，仅保留 `data/.gitkeep`；首启自举已在空目录实测验证。
- 无残留服务进程，5000/5001 端口已释放。
- 工作树新增交付：`app.py`、`drill.py`、`requirements.txt`、
  `Dockerfile`、`docker-compose.yml`、`.dockerignore`、`.gitignore`、
  `README.md`、`REPORT.md`、`templates/`、`static/`、`scripts/`、
  `data/.gitkeep`、`docs/`（证据与日志）。
