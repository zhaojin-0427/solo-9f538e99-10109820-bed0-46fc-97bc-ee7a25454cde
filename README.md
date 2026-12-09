# 虚拟盘分区右移 · Flask 迁移演练页

给“虚拟盘前面的分区扩容”做的迁移演练：64 MiB raw 样盘带**主/备两份 GPT**
（保护性 MBR + 主 GPT + 备份 GPT，partx/blkid 等分区工具可直接识别），把
32 MiB 的分区 #2 向右移动 1～8 MiB。Flask 网页控制迁移、按 4 KiB 块号试读、
暂停观察覆盖现场、SIGKILL 强停后用写前日志（WAL）从原卷重启续搬；
**新址字节校验通过前两份 GPT 都保持原起址，校验通过后依次更新主表、备份表，
两份表都能被分区工具独立识别且都指向新址，页面才报完成**。

## 需求与实现对照

| 需求 | 实现 |
| --- | --- |
| 样盘 64 MiB raw，带主/备 GPT | 首启自动生成 `data/sample-disk.img`：保护性 MBR + 主 GPT（头 LBA 1，表项 LBA 2–33）+ 备份 GPT（表项 LBA 131039–131070，头 LBA 131071）；3 个分区表项（#1 `front-expand`、#2 `payload32` 待迁、#3 `tail-anchor`），GUID 确定性生成 |
| 网页把 32 MiB 分区右移 1～8 MiB | 滑块+数字框+快捷 chip，服务端二次校验整数与范围；新起址 8+S MiB（LBA 16384+2048·S） |
| 新址字节校验通过前，两份表都保留原起址 | 迁移分四阶段：① 正文降序拷贝 → ② 新址 32 MiB 逐字节校验（SHA-256，记 VERIFY 帧）→ ③ 依次更新主/备 GPT → ④ 双表核验；GPT 在 ③ 之前不被触碰（E2E 场景 B/C 在拷贝中途断言双表仍指旧址） |
| 两份表都能被分区工具独立识别且都指向新址，页面才报完成 | 阶段 ④ 对两份表各自做严格解析（签名/头 CRC/表项 CRC/my_lba 交叉引用/表项越界检查），均有效且分区 #2 起址都等于新址才记 COMPLETE 报 `done`；E2E 另用**独立解析器 + partx（主表直读 + 清零主表后仅凭备表回退识别）+ blkid** 三途径交叉验证 |
| 可暂停在“只有一份表已更新”时 | 启动参数 `pause_after_first_table`（页面复选框）：主 GPT 更新落盘后记 WAL GPT 帧并暂停，备份表仍指旧址 |
| 此时强停并用原卷重启，补齐两份表，分区正文新增写入量为零 | 重启回放 WAL：8192 块正文已全部 COMMIT（跳过，新增正文写入 0 块/0 B）、VERIFY 已过（跳过）、仅补写备份 GPT + COMPLETE；E2E 场景 D 断言 WAL 的 BEGIN/COMMIT 帧数重启前后不变 |
| 目标分区沿用原编号、标识和长度，其他表项保留原值 | 表项槽位（编号 2）、类型 GUID、唯一 GUID、属性、名称、扇区长度全部不变，仅平移起/止 LBA；`preservation_report` 逐字节比对 128 个表项，完成校验与 E2E 双重断言 |
| 镜像之外持久空间峰值 ≤ 36 MiB | 后台采样器统计 `data/` 内除样盘镜像外的占用（含跨重启峰值持久化）；实测峰值 ≈32.95 MiB |
| Docker Compose 启动 | `Dockerfile`（python:3.12-slim + Flask 3.1.3）+ `docker-compose.yml`（端口 5000、`./data:/data`、健康检查） |
| 交付前核对改动并实跑场景 | `scripts/e2e_native.py` 自动跑 A 正常迁移 / B 暂停读块 / C 强停续搬 / D 单表更新暂停后强停补齐，217 条断言与证据在 `docs/evidence/`；实测记录见 `REPORT.md` |

## 样盘布局（GPT）

```
LBA 0                保护性 MBR（0xEE，0x55AA）
LBA 1                主 GPT 头；LBA 2..33      主表项（128 项 × 128 B）
LBA 34..16383        分区 #1 front-expand（前部待扩容，≈8 MiB）
LBA 16384..81919     分区 #2 payload32（待迁，8 MiB..40 MiB，32 MiB）
LBA 81920..122879    空闲（右移 1..8 MiB 的目标空间）
LBA 122880..126975   分区 #3 tail-anchor（60..62 MiB，检验“其他表项保留原值”）
LBA 126976..131038   空闲
LBA 131039..131070   备份表项；LBA 131071      备份 GPT 头
```

盘 GUID 与三个分区的唯一 GUID 均由标签确定性生成（UUIDv5 风格），整套样盘
逐字节可复现；迁移只改分区 #2 的起/止 LBA。

## 目录结构

```
app.py                  Flask 路由与进程入口（单进程 + 迁移线程）
drill.py                纯标准库核心：样盘/GPT 生成、GPT 解析与保持性校验、WAL、迁移状态机、占用采样
templates/index.html    演练页（中文控制台，含主/备 GPT 实时解析面板）
static/style.css        样式
static/app.js           轮询/控制/试读/GPT 面板渲染（无外部依赖）
Dockerfile              容器镜像
docker-compose.yml      Compose 编排（5000 端口，./data 卷）
requirements.txt        Flask==3.1.3
scripts/e2e_native.py   四场景端到端实测（标准库，自带 SIGKILL/重启 + 独立 GPT 解析器）
scripts/run_e2e_native.sh  本机实测入口（自动准备 Flask）
REPORT.md               实现说明、实测记录、未完成项
data/                   运行期状态（.gitkeep；样盘/副本/WAL 自动生成，已 gitignore）
docs/evidence/          E2E 断言摘要与响应快照（运行后生成）
```

## 用 Docker Compose 启动（推荐）

```bash
# 在项目根目录（含 docker-compose.yml）
docker compose up --build -d
# 看日志 / 状态
docker compose logs -f
docker compose ps
# 打开页面
#   http://localhost:5000
```

首次启动容器会在宿主机 `./data/` 生成：

- `sample-disk.img` —— 64 MiB 样盘镜像（含主/备 GPT，**不计入**“镜像之外占用”）；
- `original-partition.bin` —— 32 MiB 原分区逐字节副本（试读基准 / 完成校验基准）；
- `wal.log` —— 写前日志（全量约 0.94 MiB，16,389 帧）；
- `footprint.json` —— 跨重启保留的外部占用峰值。

实测峰值约 **32.95 MiB（分配口径）**，低于 36 MiB 上限。

### 手动演练四条主线

1. **正常迁移**：选右移量（如 3 MiB）→ 点“开始迁移”（节奏填 0 最快）→ ④ GPT
   面板可看到两份表依次从“指向旧址”变为“指向新址”；完成后 ⑥ 卡片显示新起址
   `11 MiB`（LBA 22528）、腾出 `[8 MiB, 11 MiB)` 3 MiB、双 SHA-256 与 GPT 核验结果。
2. **暂停读块**：右移 5 MiB，“搬完 N 块后自动暂停”填 `1700` → 开始；暂停后在③试读
   `8191`（其原址槽已被块 `6911` 的内容覆盖，但试读仍返回块 8191 的搬迁前内容），
   再试读 `0`（原址完好）；④ 面板可见**两份 GPT 仍都指向旧址**（字节校验尚未开始）。
   点“继续”跑完并校验。
3. **强停续搬**：右移 2 MiB、块间节奏填 `70` ms 开始；搬几十块后执行
   `docker compose kill`（或页面“☠ 强停服务”）；再 `docker compose up -d`。
   容器启动回放 WAL，页面出现“写前日志恢复信息”，迁移自动续搬至完成。
4. **单表更新暂停**：勾选“首份 GPT（主表）更新后自动暂停”，右移 4 MiB 开始；
   暂停时④面板显示**主表指新址、备表仍指旧址**（页面不报完成）。此时
   `docker compose kill` 强停，再 `docker compose up -d`：WAL 回放发现正文
   8192 块已全部提交（**新增正文写入为零**），仅补写备份 GPT 后即完成，
   两份表都指向新址。

重置：页面“↺ 重置样盘环境”或删除 `./data` 后重启，即可重新开始。

## 本机直接运行（无 Docker 时）

```bash
python3 -m venv .venv
. .venv/bin/activate
pip install -r requirements.txt
python app.py            # 默认 DATA_DIR=./data，http://127.0.0.1:5000
```

端到端实测（会自己拉起/强杀/重启 `app.py` 子进程，占用 5000 端口）：

```bash
./scripts/run_e2e_native.sh
# 或指定独立 Flask target：
PMD_PYTHONPATH=/path/to/pylibs PMD_SERVER_PYTHON=/usr/bin/python3 \
    python3 scripts/e2e_native.py
```

结果：`docs/evidence/summary.json`（逐条 PASS/FAIL 与计量）、
`docs/e2e-native-run.log`（完整控制台输出）、`docs/e2e-server*.log`（服务日志）。

## HTTP API 速览

| 方法 | 路径 | 说明 |
| --- | --- | --- |
| GET | `/` | 演练页 |
| GET | `/api/health` | 存活/状态 |
| GET | `/api/status` | 全量状态：布局常量、引擎状态/进度/阶段、**主/备 GPT 实时解析**、结果、WAL、占用峰值、事件 |
| POST | `/api/reset` | 删状态并重建样盘（含 GPT） |
| POST | `/api/migrate/start` | `{shift_mib:1..8, interval_ms?, auto_pause_after?, pause_after_first_table?}` |
| POST | `/api/migrate/pause` | 块/阶段边界暂停 |
| POST | `/api/migrate/resume` | 继续 / 重启后手动续搬 |
| GET | `/api/read?block=0..8191[&shift=S]` | 搬迁前块内容（hex、sha256、crc32、覆盖标记） |
| GET | `/api/read/raw?block=` | 原始 4096 字节（响应头带 `X-Block-Sha256`） |
| POST | `/api/system/force-kill` | 0.4 s 后对本进程发 SIGKILL（演练强停） |

## 关键设计说明

- **四阶段迁移**：① 正文降序拷贝（新址与旧址重叠，偏移恰为 `256·S` 个块，
  降序保证每个源块在被覆盖前已读取，且每块与不可变副本逐字节核对）→
  ② 新址 32 MiB SHA-256 校验（记 VERIFY 帧；**此前两份 GPT 始终保持原起址**）→
  ③ 依次更新主 GPT、备份 GPT（每张表“先写表项 fsync、再写头部 fsync”，
  落盘后记 WAL GPT 帧；任一时刻崩溃，盘上至少还有一张完整可识别的表）→
  ④ 双表独立严格解析 + 表项保持性校验，全过才记 COMPLETE 报完成。
- **GPT 表更新只平移 LBA**：分区 #2 的槽位（编号）、类型 GUID、唯一 GUID、
  属性、名称、长度（65536 扇区）全部保留；其余 127 个表项逐字节不变。
  `preservation_report` 对照确定性初始表项逐字节核验，是完成判据的一部分。
- **试读一致性**：读路径不依赖镜像当前状态，永远读 `original-partition.bin`；
  同时返回旧槽/新址的实时比对标记，让“原址已被覆盖但试读仍旧”可见、可验。
- **WAL 协议**：帧格式 `u32 len | u32 type | u32 plen | JSON | u32 crc32`，
  类型 `INIT / BLOCK_BEGIN / BLOCK_COMMIT / VERIFY / GPT / COMPLETE`，
  逐帧 append+flush+fsync；回放按 CRC 校验、截断残缺尾帧。重启后：已 COMMIT
  块跳过、在飞块重放；VERIFY 已过则跳过重复校验；GPT 帧缺哪份补哪份——
  因此“单表已更新时强停”恢复后**正文新增写入为零**。
- **占用预算**：32 MiB 副本 + ≈0.94 MiB WAL + 少量 JSON，峰值实测 ≈32.95 MiB；
  采样器排除样盘镜像及其 `.tmp` 暂存文件，峰值写入 `footprint.json` 跨重启保留。
- **单进程约束**：迁移状态与线程在 Flask 进程内，Compose 用单副本、`restart: "no"`
  （强停后由人工/编排重新 `up` 以显式演练重启续搬；`AUTO_RESUME=true` 保证重启即续）。

## 已知限制 / 未完成项

见 `REPORT.md` 的“未完成项与限制”。主要一条：本交付所在的智能体沙箱没有 Docker
守护进程与 socket、且禁止用户命名空间，因此 `docker compose build/up` 未能在该沙箱
内实跑；已用同一 `app.py`、同一 `DATA_DIR` 布局完成原生进程级四场景实测（含真实
SIGKILL 与重启），Compose 文件与 Dockerfile 经 YAML/语法与依赖一致性核对，需在有
Docker 的环境执行一次 `docker compose up --build` 做最终确认。
