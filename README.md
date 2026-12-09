# 虚拟盘分区右移 · Flask 迁移演练页

给“虚拟盘前面的分区扩容”做的迁移演练：把后面的 32 MiB 分区在 64 MiB raw 样盘上
向右移动 1～8 MiB，用 Flask 网页控制迁移、按 4 KiB 块号试读、暂停观察覆盖现场、
SIGKILL 强停后用写前日志（WAL）从原卷重启续搬，并以逐字节校验通过作为完成判据。

## 需求与实现对照

| 需求 | 实现 |
| --- | --- |
| 样盘 64 MiB raw；待迁分区从 8 MiB 起、长 32 MiB | 首启自动生成 `data/sample-disk.img`（64 MiB，确定性内容，块头带区域/块号标识） |
| 网页填右移量 1～8 MiB、按整 MiB | 滑块+数字框+快捷 chip，服务端二次校验整数与范围 |
| 按分区内 4 KiB 块号试读 | `GET /api/read?block=0..8191`（hex/哈希/覆盖标记）与 `GET /api/read/raw?block=`（原始 4096 B 下载） |
| 搬迁和恢复期间试读必须返回搬迁前内容 | 首启提取 32 MiB 不可变副本 `original-partition.bin`，试读恒取自该副本；E2E 中暂停态与重启恢复期均逐块比对 |
| 可在“原址一部分已被目标内容覆盖、未搬完”时暂停 | 降序拷贝 + 可设“新搬 N 块后自动暂停”或手动暂停；页面标出旧槽是否已被覆盖、新址是否已写该块 |
| 暂停时仍可读、也可强停服务 | 暂停不影响读接口；页面有“强停服务（SIGKILL 自身）”按钮，也可 `docker compose kill` |
| 用写前日志从原卷重启续搬 | `wal.log` 帧日志（INIT / BLOCK_BEGIN / BLOCK_COMMIT / COMPLETE，CRC32 校验、逐帧 fsync）；启动回放，跳过 COMMIT 块、重放在飞块，`AUTO_RESUME=true` 自动续搬 |
| 新址与原分区逐字节相同才报完成，显示新起址与前面腾出范围 | 完成前对新址 32 MiB 做 SHA-256 与副本比对，失败即 `error`；成功后页面显示新起址（如 11 MiB / `0x00B00000`）与腾出区间 `[8 MiB, 新起址)` |
| 镜像之外持久盘占用峰值 ≤ 36 MiB，页面报告峰值与累计写入字节 | 后台采样器统计 `data/` 内除样盘镜像外的占用（含跨重启峰值持久化）；页面仪表盘与 `write_bytes_total`（WAL 提交记账，8192×4096=32 MiB） |
| Docker Compose 启动 | `Dockerfile`（python:3.12-slim + Flask 3.1.3）+ `docker-compose.yml`（端口 5000、`./data:/data`、健康检查） |
| 交付前核对改动并实跑三类场景 | `scripts/e2e_native.py` 自动跑 A 正常迁移 / B 暂停读块 / C 强停续搬，断言与证据在 `docs/evidence/`；实测记录见 `REPORT.md` |

## 目录结构

```
app.py                  Flask 路由与进程入口（单进程 + 迁移线程）
drill.py                纯标准库核心：样盘生成、WAL、回放、迁移状态机、占用采样
templates/index.html    演练页（中文控制台）
static/style.css        样式
static/app.js           轮询/控制/试读/图表渲染（无外部依赖）
Dockerfile              容器镜像
docker-compose.yml      Compose 编排（5000 端口，./data 卷）
requirements.txt        Flask==3.1.3
scripts/e2e_native.py   三场景端到端实测（标准库，自带 SIGKILL/重启）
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

- `sample-disk.img` —— 64 MiB 样盘镜像（**不计入**“镜像之外占用”）；
- `original-partition.bin` —— 32 MiB 原分区逐字节副本（试读基准 / 完成校验基准）；
- `wal.log` —— 写前日志（全量约 0.96 MiB，16386 帧）；
- `footprint.json` —— 跨重启保留的外部占用峰值。

实测峰值约 **32.95 MiB（分配口径）**，低于 36 MiB 上限。

### 手动演练三条主线

1. **正常迁移**：选右移量（如 3 MiB）→ 点“开始迁移”（节奏填 0 最快）→ 进度到 100% 后
   ⑤ 卡片显示新起址 `11 MiB`、腾出 `[8 MiB, 11 MiB)` 3 MiB 与双 SHA-256。
2. **暂停读块**：右移 5 MiB，“搬完 N 块后自动暂停”填 `1700` → 开始；暂停后在③试读
   `8191`（其原址槽已被块 `6911` 的内容覆盖，但试读仍返回块 8191 的搬迁前内容），
   再试读 `0`（原址完好）；页面徽标会如实显示旧槽/新址状态。点“继续”跑完并校验。
3. **强停续搬**：右移 2 MiB、块间节奏填 `70` ms 开始；搬几十块后执行
   `docker compose kill`（或页面“☠ 强停服务”）；再 `docker compose up -d`。
   容器启动回放 WAL，页面出现“写前日志恢复信息”，迁移自动续搬至完成；
   恢复期内试读同样返回搬迁前内容。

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
| GET | `/api/status` | 全量状态：布局常量、引擎状态/进度、结果、WAL、占用峰值、事件 |
| POST | `/api/reset` | 删状态并重建样盘 |
| POST | `/api/migrate/start` | `{shift_mib:1..8, interval_ms?, auto_pause_after?}` |
| POST | `/api/migrate/pause` | 块边界暂停 |
| POST | `/api/migrate/resume` | 继续 / 重启后手动续搬 |
| GET | `/api/read?block=0..8191[&shift=S]` | 搬迁前块内容（hex、sha256、crc32、覆盖标记） |
| GET | `/api/read/raw?block=` | 原始 4096 字节（响应头带 `X-Block-Sha256`） |
| POST | `/api/system/force-kill` | 0.4 s 后对本进程发 SIGKILL（演练强停） |

## 关键设计说明

- **为什么降序拷贝**：右移后新址与旧址重叠，偏移恰为 `256*S` 个块；升序拷贝会让
  新写入提前覆盖尚未读取的源块。降序（块 8191→0）保证每个源块在被任何新址写入
  覆盖前已读取；工作线程还会把读到的源块与不可变副本逐块核对，不一致即中止。
- **试读一致性**：读路径不依赖镜像当前状态，永远读 `original-partition.bin`；
  同时返回旧槽/新址的实时比对标记，让“原址已被覆盖但试读仍旧”在页面上可见、可验。
- **WAL 协议**：每块先追加 `BLOCK_BEGIN`（块号 + 源 CRC + 偏移，fsync），数据
  `pwrite` + `fsync` 后追加 `BLOCK_COMMIT`（fsync）；完成校验通过才追加
  `COMPLETE`。回放按帧 CRC 校验，尾部残缺帧截断；重启后已 COMMIT 块跳过、
  BEGIN 无 COMMIT 的在飞块重放（拷贝源是不可变副本核对过的原卷槽位，重放幂等）。
- **占用预算**：32 MiB 副本 + ≈0.96 MiB WAL + 少量 JSON，峰值实测 ≈32.95 MiB；
  采样器排除样盘镜像及其 `.tmp` 暂存文件，峰值写入 `footprint.json` 跨重启保留。
- **单进程约束**：迁移状态与线程在 Flask 进程内，Compose 用单副本、`restart: "no"`
  （强停后由人工/编排重新 `up` 以显式演练重启续搬；`AUTO_RESUME=true` 保证重启即续）。

## 已知限制 / 未完成项

见 `REPORT.md` 的“未完成项与限制”。主要一条：本交付所在的智能体沙箱没有 Docker
守护进程与 socket、且禁止用户命名空间，因此 `docker compose build/up` 未能在该沙箱
内实跑；已用同一 `app.py`、同一 `DATA_DIR` 布局完成原生进程级三场景实测（含真实
SIGKILL 与重启），Compose 文件与 Dockerfile 经 YAML/语法与依赖一致性核对，需在有
Docker 的环境执行一次 `docker compose up --build` 做最终确认。
