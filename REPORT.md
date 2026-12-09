# 实现与实测报告：虚拟盘分区右移 Flask 迁移演练（主/备 GPT 版）

> 任务：64 MiB raw 样盘带**主/备两份 GPT**；网页把 32 MiB 分区右移 1～8 MiB；
> **新址字节校验通过前，两份 GPT 都须保留原起址**；**两份表都能被分区工具独立
> 识别、且都指向新址，页面才报完成**；演练可暂停在“只有一份表已更新”时，此时
> 强停并用原卷重启，应补齐两份表且**分区正文新增写入量为零**；目标分区沿用原
> 编号、标识和长度，其他表项保留原值；镜像之外持久空间峰值 ≤ 36 MiB；
> Docker Compose 启动；交付前核对改动并实跑场景。

**结论**：应用与编排交付物已完成；自动化端到端实测 **217 项断言全部通过**，覆盖
正常迁移、暂停读块（含原址被覆盖的字节级证据与“校验前双表仍指旧址”）、SIGKILL
强停后 WAL 重启续搬、以及新增的**“仅主表已更新”暂停 → 强停 → 重启补齐双表且正文
零新增写入**场景。GPT 识别用三条独立途径交叉验证：脚本自带解析器（第二实现）、
util-linux `partx`（主表直读 + 清零主表后仅凭备份表回退识别）、`blkid`
（PTTYPE=gpt / PTUUID=盘 GUID）。镜像外持久占用峰值实测 **≈32.95 MiB**
（上限 36 MiB），全量迁移累计正文写入 **33,554,432 B（32 MiB）**。

**环境限制（如实说明）**：本次工作所在的智能体沙箱是无特权容器，没有
`docker`/`docker compose` 二进制、没有 `/var/run/docker.sock`，且 `unshare -U`
被禁止，因此 **`docker compose build/up` 未能在该沙箱内实际执行**。作为等价验证，
用与 Compose 完全相同的启动方式（`python app.py`、`DATA_DIR` 指向项目 `data/`、
`AUTO_RESUME=true`）在本机 Python 3.11 + Flask 3.1.3 下实跑了全部场景，强停采用
真实 `SIGKILL`（与 `docker compose kill` 等价）并重启同一数据目录。Dockerfile/
compose 已通过 YAML 解析、依赖版本与路径核对；在有 Docker 的主机上执行
`docker compose up --build -d` 即可按 README 复现。

---

## 1. 交付物

| 文件 | 作用 |
| --- | --- |
| `drill.py` | 纯标准库核心：样盘（含主/备 GPT）确定性生成、GPT 构建/严格解析/保持性校验、WAL 帧日志与回放、四阶段迁移状态机、占用采样器、试读 |
| `app.py` | Flask 路由、页面与 JSON API、`/api/system/force-kill` 自毁端点、进程入口 |
| `templates/index.html` | 中文演练页（布局图、参数、控制、试读、**主/备 GPT 实时解析面板**、计量、结果、事件流） |
| `static/style.css`、`static/app.js` | 样式与原生 JS（1 s 轮询、无外部 CDN 依赖） |
| `Dockerfile` | `python:3.12-slim` + `Flask==3.1.3`，`DATA_DIR=/data`，单进程启动 |
| `docker-compose.yml` | 服务 `partition-move-drill`：`5000:5000`、`./data:/data`、健康检查、`AUTO_RESUME=true` |
| `requirements.txt` | `Flask==3.1.3`（与本机实测版本一致） |
| `scripts/e2e_native.py` | 四场景端到端实测（标准库；自动拉起/强杀/重启服务；**自带独立 GPT 解析器**并调用 partx/blkid 交叉识别；217 条断言；证据落盘） |
| `scripts/run_e2e_native.sh` | 本机实测入口（缺 Flask 时尝试 pip 安装） |
| `README.md` | 运行与操作手册、API、设计说明、限制 |
| `docs/evidence/summary.json` 等 | 最后一次全绿运行的逐条断言与状态快照 |
| `docs/e2e-native-run.log`、`docs/e2e-server*.log` | 实测控制台与服务日志 |
| `data/.gitkeep` | 运行期状态目录占位；样盘/副本/WAL 首启自动生成（已清理本次实测产物） |

## 2. 实现说明

### 2.1 样盘布局与 GPT

- 样盘 `sample-disk.img`：`64 MiB = 67,108,864 B = 131,072 扇区（512 B）`。
- GPT 结构：LBA 0 保护性 MBR（0xEE / 0x55AA）；LBA 1 主 GPT 头、LBA 2..33 主表项
  （128 项 × 128 B）；LBA 131039..131070 备份表项、LBA 131071 备份 GPT 头；
  可用区间 LBA 34..131038。
- 三个分区表项（类型均为 Linux filesystem data `0fc63daf-…`）：

  | 编号 | 名称 | 起止 LBA | 说明 |
  | --- | --- | --- | --- |
  | #1 | `front-expand` | 34..16383 | 前部待扩容分区（≈8 MiB） |
  | #2 | `payload32` | 16384..81919 | **待迁分区**（8..40 MiB，32 MiB，65536 扇区） |
  | #3 | `tail-anchor` | 122880..126975 | 尾部锚定分区（60..62 MiB），检验“其他表项保留原值” |

- 盘 GUID 与三个分区唯一 GUID 由标签经 SHA-256 确定性生成（UUIDv5 风格位），
  整套样盘逐字节可复现；`partx`/`blkid` 实测可识别（见 §3.6）。
- 右移 S MiB ⇒ 分区 #2 新起址 LBA `16384 + 2048·S`（如 S=3 → 22528 = 11 MiB），
  新尾址 ≤ 48 MiB，与分区 #3（60 MiB 起）永不重叠；腾出 `[8, 8+S) MiB` 给 #1 扩容。

### 2.2 四阶段迁移（核心改动）

工作线程按以下阶段推进，每阶段边界都可暂停、都可从 WAL 断点续搬：

1. **copy（正文降序拷贝）**：块号 8191→0。右移重叠场景下新址块 `i` 覆盖旧槽
   `i+256·S`；降序保证源块在被覆盖前已读取，且每块读出后与不可变副本
   `original-partition.bin` 逐字节核对，不一致即 `error` 中止。每块：
   `BLOCK_BEGIN`（fsync）→ `pwrite` 4096 B + `fsync` → `BLOCK_COMMIT`（fsync）。
2. **verify（新址字节校验）**：顺序读新址 32 MiB 算 SHA-256，与副本一致才记
   `VERIFY` 帧。**在 VERIFY 落盘之前，主/备 GPT 一个字节都不会被改**——
   两份表始终指向原起址（E2E 场景 B/C 在拷贝中途用独立解析器断言）。
3. **tables（逐张更新 GPT，主 → 备）**：每张表重写“表项数组 + 头部”：
   目标分区槽位/类型/唯一 GUID/属性/名称/长度全部保留，仅起/止 LBA 平移；
   写序为表项 → fsync → 头部 → fsync → WAL `GPT` 帧。崩溃时该表 CRC 不符、
   被分区工具忽略，而**另一张表始终完整可识别**；恢复时按 WAL 重写（内容
   确定性，幂等）。可选 `pause_after_first_table`：主表落盘后记 GPT 帧并暂停，
   此时备表仍指旧址——即“只有一份表已更新”的演练现场。
4. **validate（双表核验，完成判据）**：对两份表各自独立严格解析（签名、修订号、
   头 CRC32、表项 CRC32、my_lba/alternate_lba 交叉引用、表项规格、表项越界
   检查），要求：两份都有效、交叉一致、**分区 #2 起址都等于新址**，且
   `preservation_report` 逐字节核验“编号/唯一 GUID/长度保持、其余 127 项不变”
   全部通过——才追加 `COMPLETE` 帧并置 `done`，页面方报完成。

### 2.3 WAL 与强停续搬

`wal.log` 帧格式：`u32 frame_len | u32 type | u32 payload_len | JSON payload |
u32 crc32`，逐帧 append+flush+fsync。帧类型：`INIT`（含 `disk_format:"gpt-v1"`、
shift、布局、盘 GUID、副本 SHA）、`BLOCK_BEGIN`、`BLOCK_COMMIT`、`VERIFY`、
`GPT`（which=primary/backup + 新 LBA + 双 CRC）、`COMPLETE`（含 GPT 核验摘要）。

启动引导 `_bootstrap()`：

1. 回放 WAL：CRC 逐帧校验，尾部残缺帧截断；旧格式（无 `disk_format`）的 WAL
   直接丢弃并重建带 GPT 的样盘（升级路径明确）；
2. 样盘缺失、或**主/备 GPT 均不可识别**（旧格式/损坏）时重建样盘；
3. 有 `INIT` 无 `COMPLETE` → 恢复进度：已 COMMIT 块集合、在飞块、VERIFY 是否
   已过、GPT 已更新哪几份；`AUTO_RESUME=true` 时立即续搬——**跳过已提交正文块
   （新增正文写入为零）、跳过已完成的校验，只补未写的 GPT 表**，最后过双表核验；
4. 有 `COMPLETE` → 直接恢复 done 结果。

### 2.4 表项保持性校验

`preservation_report(表项字节, 新起址)` 对照确定性初始表项逐字节核验 128 个表项：
目标槽位（编号 2）的类型 GUID + 唯一 GUID（前 32 B）、属性 + 名称（48..128 B）
必须原样；起/止 LBA 必须等于新址且长度仍为 65535 扇区跨度；其余 127 项必须
逐字节等于初始值。该校验是完成判据的一部分，E2E 再用第二实现与 partx 复核。

### 2.5 试读一致性（沿用）

`GET /api/read` 与 `/api/read/raw` 一律从 `original-partition.bin` 读取搬迁前字节，
无论镜像处于“未开始/部分覆盖/暂停/恢复中/单表已更新/已完成”；响应附带旧槽/
新址实时比对标记与 WAL COMMIT 标记。

### 2.6 镜像外占用峰值与写入计量

`FootprintSampler` 每 0.25 s 统计 `DATA_DIR` 内除样盘镜像（含 `.tmp` 暂存）外的
表观/分配占用，峰值原子写 `footprint.json` 跨重启保留。预算构成（实测）：
副本 32 MiB + 全量 WAL 980,566 B（0.935 MiB，16,389 帧 = 1 INIT + 8192×2 块帧
+ 1 VERIFY + 2 GPT + 1 COMPLETE）+ `footprint.json`/`.gitkeep`。
峰值分配口径 **34,549,760 B = 32.949 MiB ≤ 36 MiB**。

### 2.7 Web 与页面

Flask 单进程、`threaded=True`。页面新增/调整：

- ① 布局图改为 GPT 视角：#1 front-expand、#2 旧位/新位、空闲区、#3 tail-anchor，
  并标注主/备 GPT 的 LBA 位置；
- ② 控制卡新增复选框“首份 GPT（主表）更新后自动暂停”；进度明细显示当前阶段
  （① 拷贝正文 → ② 字节校验 → ③ 更新 GPT → ④ 双表核验）、本次新增正文写入
  （恢复场景下恒为 0 B 的证据）；
- ④ 新增“GPT 分区表”卡：主/备两个面板每秒从盘上重新解析（识别状态、分区 #2
  起址 LBA 与指向徽标、头/表项 CRC、盘 GUID），下方列出表项明细（高亮 #2）与
  完成判据行（“两份表都被识别且指向新址后才报完成”）；
- ⑥ 完成卡新增 GPT 核验：双表识别 ✓、双表指新址 ✓、编号/唯一 GUID/长度/其他
  表项保持 ✓、双表头 CRC。

### 2.8 Docker Compose

与上一版一致：`python:3.12-slim` + `Flask==3.1.3`，`DATA_DIR=/data`，
`AUTO_RESUME=true`，`5000:5000`，`./data:/data`，`restart: "no"`，urllib 健康检查。
GPT 全部在样盘镜像内部，不引入任何新依赖、新文件或新的镜像外占用类别。

---

## 3. 实测记录

### 3.1 方法

- 语法：`python3 -m py_compile drill.py app.py scripts/e2e_native.py` 通过；
  `node --check static/app.js` 通过；`docker-compose.yml` 经 PyYAML 解析核对；
  `requirements.txt` 钉版 `Flask==3.1.3` 与本机实测导入版本一致。
- GPT 单元冒烟：临时目录建盘 → 双表解析有效、#2 在 LBA 16384；`moved_partitions`
  后保持性校验通过；篡改 GUID/其他表项的负例均被拒；`partx`/`blkid` 识别通过，
  且清零主表（保留保护性 MBR）后 `partx` 仅凭备份表回退识别成功。
- 自动化：`PMD_PYTHONPATH=/tmp/pylibs PMD_SERVER_PYTHON=/usr/bin/python3
  python3 scripts/e2e_native.py`（沙箱无 pip/ensurepip，用 get-pip 引导并把
  Flask 3.1.3 装到 `/tmp/pylibs`；被测应用代码与交付完全相同）。脚本在
  `127.0.0.1:5000` 自行拉起 `python app.py`，每场景间 `/api/reset`；场景 C/D
  用 `proc.kill()`（SIGKILL，returncode=-9）强停并在同一 `DATA_DIR` 重启。
- 最后一次干净运行（2026-12-09 09:12–09:15）：**`实测断言：217 通过 / 0 失败`**，
  退出码 0；逐条结果见 `docs/evidence/summary.json`，完整日志
  `docs/e2e-native-run.log`（217 个 `[PASS]`、0 个 `[FAIL]`）。

### 3.2 场景 A：正常迁移（S=3 MiB，全量）

- 迁移前：状态接口与独立解析器均确认双表有效、分区 #2 在 LBA 16384
  （证据 `A-gpt-before.json`）。
- 18.2 s 到达 `done`：`new_start_mib=11`、腾出 `[8,11) MiB`、8192 块、
  写入记账 32 MiB、`phase=done`、`tables_updated=[backup,primary]`。
- 完成判据：`result.gpt.both_recognized/both_point_to_new=true`，
  `preserved={number,guid,length,others}` 全 true；分区 #2 新起址 LBA 22528、
  唯一 GUID `c3a117fd-f116-5f8f-b87c-2d884f3f3683` 不变。
- 三途径宿主机核验：自带解析器双表有效且 #2=22528；`partx` 主表直读 #2 起址
  22528、UUID 保持、#1/#3 不变；清零主表后 `partx` 仅凭备份表识别同样为 22528；
  `blkid` 报 `PTTYPE=gpt`、`PTUUID=2b5602a0-…`（盘 GUID）。
- 计量：峰值表观 34,535,096 B、分配 34,549,760 B（32.949 MiB）；WAL 980,566 B /
  16,389 帧（含 VERIFY=1、GPT=2、COMPLETE=1）。
- 证据：`A-final-status.json`。

### 3.3 场景 B：暂停读块（S=5 MiB，新搬 1700 块自动暂停）

- 暂停时 `committed=1700`；**两份 GPT 仍都指向旧址**（状态接口 + 独立解析器双重
  断言，WAL 中尚无 VERIFY/GPT/COMPLETE 帧；证据 `B-gpt-paused-old-start.json`）——
  即“新址字节校验通过前两份表都保留原起址”。
- 字节级覆盖现场：`#8191` 旧槽等于副本 `#6911`（j=i+d，d=1280）、`#8000` 等于
  `#6720`、`#0`/`#6492` 仍完好；暂停期间 7 个块试读全部返回搬迁前内容。
- 继续后到达 `done`：新起址 13 MiB（LBA 26624）、腾出 5 MiB；双表核验与三途径
  识别全部通过。
- 证据：`B-paused-status.json`、`B-final-status.json`。

### 3.4 场景 C：强停续搬（S=2 MiB，70 ms/块，拷贝中 SIGKILL）

- 拷贝到 `committed=60` 时强停（此时双表仍指旧址）；`returncode=-9`、端口关闭、
  WAL 在盘。
- 同目录重启：回放得 `replayed_committed_blocks=60`、`verify_done=false`、
  `gpt_tables_updated=[]`；恢复期间 30/30 次试读返回搬迁前内容。
- 续搬至 `done`：新起址 10 MiB（LBA 20480）；WAL 同一文件续用（1 条 INIT）、
  COMMIT=8192、VERIFY=1、GPT=2、COMPLETE=1；三途径 GPT 核验通过；
  全程峰值分配 34,549,760 B（32.949 MiB < 36 MiB，峰值跨重启保留）。
- 证据：`C-before-kill.json`、`C-recovery-early-status.json`、`C-final-status.json`。

### 3.5 场景 D：单表更新暂停 → 强停 → 重启补齐双表（S=4 MiB，核心新需求）

- 以 `pause_after_first_table=true` 启动；正文 8192 块全量提交、VERIFY 落盘、
  主 GPT 更新后自动暂停：`phase=tables`、`tables_updated=["primary"]`，
  **页面不报完成**（状态 `paused`）。
- 暂停现场：状态接口与独立解析器均确认**主表 #2=LBA 24576（新址）、
  备表 #2=LBA 16384（旧址），两份表各自有效**（证据
  `D-gpt-one-table-updated.json`）；WAL 帧计数 `{INIT:1, BEGIN:8192,
  COMMIT:8192, VERIFY:1, GPT:1}`、979,422 B（证据 `D-before-kill.json`）。
- SIGKILL 强停（`returncode=-9`）后用同一 `DATA_DIR` 重启：
  回放得 `replayed_committed_blocks=8192`、`verify_done=true`、
  `gpt_tables_updated=["primary"]`；续搬仅补写备份 GPT 与 COMPLETE 即 `done`。
- **分区正文新增写入量为零**：恢复后 `newly_copied=0`、
  `body_write_bytes_this_run=0 B`；WAL 帧计数前后对比
  `BEGIN/COMMIT 仍各 8192（未新增），GPT 1→2，COMPLETE 0→1`；
  正文写入记账仍为 32 MiB。
- 完成后：双表均可独立识别且指向 LBA 24576；`result.gpt.preserved` 全 true；
  partx（主表/仅备表）与 blkid 三途径复核通过；峰值 34,533,952 B 未超限。
- 证据：`D-paused-status.json`、`D-final-status.json`。

### 3.6 分区工具识别实录（冒烟 + E2E 内嵌）

```
$ partx --show --noheadings --output NR,START,SECTORS,UUID,NAME data/sample-disk.img
 1     34   16350 bb167ae5-f683-59c5-9d95-5116032803f2 front-expand
 2  16384   65536 c3a117fd-f116-5f8f-b87c-2d884f3f3683 payload32
 3 122880    4096 a52b85b2-4e72-5f2d-90bc-55599d9f96da tail-anchor
$ blkid -p -o export data/sample-disk.img
PTUUID=2b5602a0-606e-586b-8de0-c65f01848d54
PTTYPE=gpt
```

清零主 GPT（保留保护性 MBR）后，`partx`/`blkid` 回退到备份 GPT 仍给出同样
结果——E2E 的 `assert_gpt_state` 对每个场景完成态都执行这组三途径核验。

### 3.7 预算核对表

| 项 | 实测值 | 限额/期望 | 结论 |
| --- | --- | --- | --- |
| 镜像外持久占用峰值（分配口径，全场景） | 34,549,760 B = 32.949 MiB | ≤ 36 MiB = 37,748,736 B | ✅ 余量 ≈3.05 MiB |
| 全量迁移累计正文写入（WAL 记账） | 33,554,432 B = 32 MiB | 8192×4096 | ✅ |
| 场景 D 恢复新增正文写入 | 0 B（BEGIN/COMMIT 帧数重启前后不变） | 为零 | ✅ |
| WAL 帧数/大小（全量） | 16,389 帧 / 980,566 B | 元数据型日志 | ✅ ≈0.94 MiB |
| 新址 vs 原分区 | SHA-256 相等（A/B/C/D 四个 shift） | 逐字节相同才完成 | ✅ |
| 校验前双表保留原起址 | B（拷贝中暂停）、C（强停前）双断言 | 两表均指旧址 | ✅ |
| 双表独立识别且指新址才报完成 | 四场景完成态 + D 暂停时不报完成 | 完成判据 | ✅ |
| 编号/标识/长度/其他表项保持 | `preservation_report` + partx UUID | 保持原值 | ✅ |
| 暂停/恢复期试读 | B 暂停 7 块 + C 恢复 30 次 + 完成后抽读 | 恒为搬迁前内容 | ✅ |

### 3.8 实跑过程中发现并确认的问题

1. **partx/blkid 的备份表回退依赖保护性 MBR**：清零 LBA 0..33 后两者都拒绝
   识别；只清零 LBA 1..33（保留 MBR）才会回退到备份 GPT。E2E 的“仅凭备份表
   识别”用例据此构造（保留 MBR、清零主表头与主表项）。
2. **`partx --raw` 与 `--show` 互斥**（util-linux 2.38）：改用
   `--show --noheadings --output NR,START,SECTORS,UUID,NAME` 解析。
3. **旧布局数据目录的升级路径**：旧版样盘无 GPT、旧 WAL 无 `disk_format` 标记；
   引擎启动时“WAL 非 gpt-v1 → 丢弃；主/备 GPT 均不可识别 → 重建样盘”，
   避免在旧布局上错误续搬（冒烟验证，E2E 每场景 reset 后等价覆盖）。
4. 本轮功能在单元冒烟（GPT 构建/解析/保持性/负例、partx/blkid 识别）通过后，
   四场景 E2E 首轮即 217/217 全绿，未引入回归。

---

## 4. 在有 Docker 的环境复现

```bash
cd <项目根目录>
docker compose up --build -d          # 构建并启动；首启自动生成 ./data 带 GPT 样盘
curl -s http://localhost:5000/api/health
# 浏览器打开 http://localhost:5000（④ 卡实时显示主/备 GPT 解析结果）
```

四类演练（也可用页面操作）：

```bash
# A 正常迁移：页面选 3 MiB → 开始；或
curl -s -X POST localhost:5000/api/migrate/start -H 'Content-Type: application/json' \
  -d '{"shift_mib":3,"interval_ms":0}'
# 轮询直到 state=done；status 的 gpt 段即两份表的实时解析
watch -n1 "curl -s localhost:5000/api/status | python3 -m json.tool | grep -E 'state|phase|target_points_to|new_start_mib|peak_allocated'"

# B 暂停读块：shift=5、搬 1700 块自动暂停（暂停时两份 GPT 仍指旧址）
curl -s -X POST localhost:5000/api/reset >/dev/null
curl -s -X POST localhost:5000/api/migrate/start -H 'Content-Type: application/json' \
  -d '{"shift_mib":5,"interval_ms":0,"auto_pause_after":1700}'
curl -s 'localhost:5000/api/read?block=8191&shift=5' | python3 -m json.tool
curl -s -X POST localhost:5000/api/migrate/resume

# C 强停续搬
curl -s -X POST localhost:5000/api/reset >/dev/null
curl -s -X POST localhost:5000/api/migrate/start -H 'Content-Type: application/json' \
  -d '{"shift_mib":2,"interval_ms":70}'
sleep 5
docker compose kill                    # 等价页面 POST /api/system/force-kill
docker compose up -d                   # WAL 回放自动续搬

# D 单表更新暂停 → 强停 → 补齐（正文零新增写入）
curl -s -X POST localhost:5000/api/reset >/dev/null
curl -s -X POST localhost:5000/api/migrate/start -H 'Content-Type: application/json' \
  -d '{"shift_mib":4,"interval_ms":0,"pause_after_first_table":true}'
# 等 state=paused：主表指新址、备表仍指旧址
docker compose kill && docker compose up -d
# 恢复后 run.newly_copied=0、body_write_bytes_this_run=0，双表均指新址

# 宿主机独立识别（可选）
partx --show ./data/sample-disk.img
blkid -p ./data/sample-disk.img
```

本机（无 Docker）一键等价实测：`./scripts/run_e2e_native.sh`。

## 5. 未完成项与限制

1. **Docker Compose 未在本沙箱实跑**（环境无 Docker 守护进程/socket、无特权且
   禁用 user namespace）。Compose/Dockerfile 已做静态与依赖核对，应用层用同一
   入口、同一数据布局完成了含真实 SIGKILL 重启的全量实测；仍需在具备 Docker
   的主机执行一次 `docker compose up --build` 做最终容器级确认（预期无差异：
   代码不依赖 Linux 特有行为，仅用 stdlib + Flask）。
2. **未做真实浏览器自动化**（沙箱无浏览器）。前端通过 `node --check`、静态资源
   200、API 全链路与 JSON 形状核对；页面交互逻辑经人工审查，未在真实浏览器中
   点击渲染截图。
3. **WAL 残缺尾帧截断路径**有实现与回放/截断代码，但实测中的 SIGKILL 都落在
   帧间/等待窗口（`torn_tail=false`），未人工制造半帧验证截断分支；CRC 中段
   损坏分支同理未做故障注入。
4. 样盘是**确定性图案 raw 盘 + 真实 GPT**，分区正文不是真实文件系统；任务焦点
   是块搬迁一致性、GPT 表更新与演练机制，未实现文件系统 resize——页面给出的
   “腾出范围”供前方分区扩容语义演示。
5. “分区工具识别”的服务端判据是内置严格 GPT 解析器（按 UEFI 规范逐项校验）；
   partx/blkid 交叉验证在宿主机 E2E 中执行。容器镜像（python:3.12-slim）不含
   util-linux 工具，如需在容器内用外部工具复核需自行安装（非必需）。
6. 采用 Flask 内置服务器、单进程单副本；未引入 gunicorn/多 worker，也无认证/
   多租户，定位为本地教学演练。
7. 强停验证到进程级 SIGKILL（与 `docker compose kill` 等价），未模拟主机断电/
   磁盘写故障；每块数据、每帧 WAL、每张 GPT 表均 fsync，协议按崩溃恢复设计。
8. 本次未创建 git commit（用户未要求提交）；全部交付物在 `/workspace` 工作树中，
   `docs/evidence/` 与 `*.log` 按 `.gitignore` 规则不进 git 跟踪，但文件均在
   磁盘上可供查阅。

## 6. 交付前核对

- `python3 -m py_compile`（drill.py / app.py / scripts/e2e_native.py）通过；
  `node --check static/app.js` 通过；`docker-compose.yml` YAML 解析通过。
- GPT 单元冒烟（建盘/解析/保持性/负例/partx/blkid/备份表回退）通过。
- 全量 E2E：217/217 PASS（`docs/evidence/summary.json`）。
- 运行期大文件（64 MiB 样盘、32 MiB 副本、WAL）与 `__pycache__` 已从 `data/`
  清理，仅保留 `data/.gitkeep`；首启自举已在空目录实测验证。
- 无残留服务进程，5000 端口已释放。
- 工作树交付：`app.py`、`drill.py`、`requirements.txt`、`Dockerfile`、
  `docker-compose.yml`、`.dockerignore`、`.gitignore`、`README.md`、`REPORT.md`、
  `templates/`、`static/`、`scripts/`、`data/.gitkeep`、`docs/`（证据与日志）。
