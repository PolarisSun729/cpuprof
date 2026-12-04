# cpuprof 技术方案：Linux 7x24 持续 CPU Profiling

> 这是动手写代码之前，和 AI 在 Claude Doc 里逐条讨论定下的技术方案（导出于 2026-12-04）。实现时有几处调整，原文保留不改，调整列在文末的"实现时的偏差"一节。

## 背景与目标

目标是做一个"CPU 黑匣子"：perf 7x24 常驻采样，出问题后只要给出时间点，就能取出那一段的 CPU 样本并生成火焰图。关键是**事后回溯**，所以必须一直在录，不能等出事再开始。

- **核心场景**：凌晨 3:12 服务 CPU 飙高，早上 9 点值班同学执行 `cpuprof query --at 03:12 --window 2m`，拿到当时的火焰图
- **约束**：30 分钟内用 AI Coding 完成，但要能上生产：开销低、不写爆磁盘、崩溃能自愈
- **交付物**：git 仓库（含提交历史）、README（使用说明 + 设计说明）、可运行的测试及执行结果、AI 对话导出，以及一个可复用的 Skill

**已经定下来的**：用 Python 标准库实现；切片后立即符号化；做核心功能外加 diff 火焰图；在 4 台 VPS 上做真机测试。

## 测试环境现状

4 台 VPS 都已装好 perf，试录 1 秒都能录到样本。但它们都是 KVM 虚拟机，**不支持用硬件 `cycles` 事件采样**，所以工具默认必须用软件事件 `cpu-clock`。

| 机器 | 系统 / 内核 | 配置 | perf 版本 | 试录 1 秒 |
| --- | --- | --- | --- | --- |
| AtmosNode 9950X | Debian 13 / 6.12 | 2 核 · 4G · 剩 35G | 6.12.118 | 38 个样本 |
| 香港EPYC-Lite | Debian 12 / 6.1 | 2 核 · 3.8G · 剩 29G | 6.1.192 | 93 个样本 |
| Cloudnium Chicago | Debian 12 / 6.1 (cloud) | 2 核 · 2G · 剩 18G | 6.1.192 | 30 个样本 |
| ty云-香港20M | Debian 12 / 6.1 | 2 核 · 2G · 剩 73G | 6.1.176 | 120 个样本 |

- 4 台用 `cycles` 试录时都失败，报错 `PMU Hardware doesn't support sampling/overflow-interrupts`
- 4 台的 `perf_event_paranoid` 都是 3（Debian 默认），以 root 运行不受影响
- 4 台都自带 Python 3.11 或 3.13，不需要额外装运行时

## 总体架构

一个由 systemd 托管的 Python daemon 负责启动和看管 perf；每个切片很快变成已符号化的折叠数据，查询时只读这些数据，不再碰 perf.data。

（原文此处是一张架构图：采集 → 符号化 → 存储 → 查询）

核心资产是已经符号化的折叠数据。就算进程早已退出、perf 中途重启过，查询依然可用。

## 采集层

perf 作为 daemon 的子进程常驻，每 60 秒自动切出一个带时间戳的 perf.data 片段：

```bash
perf record -e cpu-clock -F 99 -a -g [-k CLOCK_REALTIME] \
  --switch-output=60s -o /var/lib/cpuprof/raw/perf.data
```

| 参数 | 取值 | 理由 |
| --- | --- | --- |
| 事件 | `cpu-clock` | 软件事件，物理机、虚拟机、容器都能用；VPS 上硬件 `cycles` 不能采样 |
| 频率 | 99 Hz | 避开 100Hz 和定时器节拍同步造成的偏差；开销通常 <1% |
| 范围 | `-a` 全系统 | 黑匣子要录所有进程，事后再按 pid/comm 过滤 |
| 调用栈 | `-g`（fp） | 开销最低；dwarf 每个样本要拷 8KB 栈，不适合常驻 |
| 切片 | `--switch-output=60s` | perf 自带轮转，文件名自带时间戳，不用自己写信号逻辑 |
| 时钟 | 优先 `-k CLOCK_REALTIME` | 样本时间戳直接就是墙上时间；内核不支持时退回到用切片文件名对齐 |

**采样频率与精度**：频率定为 99Hz，不往上调，因为频率翻倍，开销和磁盘写入也跟着翻倍。精度分两层：

- **采样精度**：每核约 10ms 一个样本，2 核每秒约 200 个。火焰图是统计结果：2 分钟窗口约 2.4 万个样本，占 1% CPU 的函数也有约 240 个样本，足够稳定。短于几十毫秒的毛刺可能采不到，这是接受的取舍。
- **时间精度**：样本自带纳秒时间戳，落盘时按秒分桶，所以查询精度是 1 秒。

频率写进 `/etc/cpuprof.conf` 作为可配项，默认 99；特殊排查时可以临时调高，常驻不建议改。

**时间对齐的兜底方案**：如果 `-k` 不可用，样本时间戳是开机以来的单调时钟。daemon 启动时记录一次（墙上时间 − 单调时钟）的偏移量，事后用它把样本时间换算成墙上时间，误差在毫秒级。

启动前先自检：检查 perf 是否存在、`-k` 是否可用、`cpu-clock` 能否打开，结果写进 `status`，用户就知道当前跑的是哪种模式。

## 处理层：切片后立即符号化

每个切片一落盘，就马上转成按秒分桶的折叠栈，然后删掉 raw 文件，只保留最近 N 片。这是整个方案里最关键的决定：事后再去解析 perf.data，进程早已退出、二进制可能已经升级、容器也没了，符号会变成一堆 `[unknown]`。

1. 用 inotify 或者每 2 秒轮询一次 `raw/`，发现 `perf.data.<时间戳>`。只处理已经切换完成的文件，正在写的那个跳过。
2. 用低优先级（`nice 19` + `ionice -c3`）运行 `perf script -F comm,pid,tid,time,ip,sym,dso -i <切片>`。
3. 流式解析输出：每个样本得到 `(秒级时间戳, comm, pid, 调用栈)`，栈从根到叶用 `;` 连接，叶子帧可选带上 dso。
4. 按秒聚合，每行写成 `<epoch秒> <pid> <comm>;<frame1>;...;<frameN> <count>`，gzip 后存成 `data/YYYYMMDD/HHMMSS.folded.gz`。
5. 往 `index.jsonl` 追加一行：起止时间、样本数、文件大小。写的时候先写临时文件再 rename，保证崩溃时文件不会写一半。
6. 转换成功就删掉 raw；失败就把 raw 移到 `failed/`，由 GC 统一回收，绝不阻塞后面的切片。

**为什么带 pid 和 comm**：查询时可以按进程过滤，火焰图的根节点也用 comm，一眼就能看出是哪个进程在烧 CPU。

**体积估算**：2 核机器 99Hz 时，每分钟约 1.2 万个样本。折叠加 gzip 后大约几十 KB 到几百 KB，比 raw 小 1 到 2 个数量级。

**idle 样本丢弃但计数**：`cpu-clock -a` 在空闲 CPU 上也会采样，落在 swapper（pid 0）上。这些样本解析时直接丢弃，只按秒、按 CPU 记下 idle 样本数写进 index。这样火焰图不会被 idle 占满，磁盘省下大部分空间，CPU 利用率照样能算。

**CPU steal 记录**：虚拟机的 vCPU 被宿主机抢走时，虚拟机内的定时器不触发，这段时间不产生样本。火焰图的相对占比仍然可信，但用样本数算的 CPU 利用率会偏低，而且 steal 引起的变慢在火焰图上看不出来。所以 daemon 每秒读一次 `/proc/stat` 的 steal 列，和样本数一起写进 index：

- `query` 输出该时段的 steal%，超过阈值（默认 10%，可配）时醒目提示"该时段 steal 偏高，变慢可能来自宿主机"；
- `status` 显示最近的 steal%；
- 计算 CPU 利用率时扣除 steal 时间，避免低估。

## 存储与保留

数据按天分目录存放，GC 有三道限制，哪道先触发就先删最老的数据。硬性原则是：**黑匣子永远不能把业务盘写满**。

```
/var/lib/cpuprof/
├── raw/                       # perf 正在写的切片 + 最近 N 片原始数据
├── data/20261204/
│   ├── 031100.folded.gz      # 每片 60s，按秒分桶
│   └── 031200.folded.gz
├── failed/                   # 转换失败的切片，留着排查
├── index.jsonl               # 每片一行：起止时间/样本数/大小
└── state.json                # daemon 状态：模式/心跳/最近错误
```

| 限制 | 默认值 | 超限时怎么做 |
| --- | --- | --- |
| 保留时长 | 72 小时 | 删掉超时的切片 |
| 总容量 | 2 GB | 从最老的开始删，直到低于上限 |
| 磁盘剩余 | 低于 10% | 先 GC；还不够就暂停 perf，恢复到 15% 后自动继续（双阈值防抖动） |
| raw 保留 | 最近 30 分钟，且不超过 500 MB | 留给 `perf report` 深挖；两个上限哪个先到就先删最老的，并计入 2 GB 总上限 |

- GC 每 60 秒跑一次，也可以手动执行 `cpuprof gc`
- 所有阈值都在 `/etc/cpuprof.conf` 里配置（INI 格式，标准库 configparser 就能读）

## 查询与火焰图

一条命令就能从"时间点"得到"火焰图"。查询先用 `index.jsonl` 选出和时间窗有重叠的切片，再按每行的秒级时间戳精确过滤，所以查询精度是 1 秒，和 60 秒的切片长度无关。

| 命令 | 作用 |
| --- | --- |
| `cpuprof daemon` | 前台常驻，由 systemd 拉起 |
| `cpuprof query --at "2026-12-04 03:12" --window 2m -o out.svg` | 取以时间点为中心 ±1 分钟的数据，生成火焰图 |
| `cpuprof query --from 03:10 --to 03:15 --pid 1234 --comm java` | 指定起止时间，并按进程过滤 |
| `cpuprof query ... --format folded` | 输出折叠栈，可以交给 speedscope 或 flamegraph.pl |
| `cpuprof query ... --top 20` | 在终端直接打印最热的函数，没有浏览器时也能看 |
| `cpuprof diff --at 03:12 --baseline 02:50 --window 2m -o diff.svg` | 出事时和正常时对比的差分火焰图 |
| `cpuprof status` / `list` / `gc` | 查看健康状态、可用时间范围，手动触发 GC |

**时间格式**：支持 `2026-12-04 03:12:30`、`03:12`（表示今天）、`-10m`（表示 10 分钟前）和 epoch 秒。默认按本机时区解析，也可以用 `--tz` 指定。

**火焰图渲染**：用 Python 自己写一个大约 200 行的 SVG 渲染器，生成的是自包含的 SVG，内嵌 JS，支持点击缩放、搜索高亮、悬停显示样本数和占比。差分图的配色是：红色表示出事时变热，蓝色表示变冷，先把两个时间段各自按总样本归一化再对比。不用 flamegraph.pl 的原因：它依赖 perl，而且有 CDDL 许可证的问题；另外自己渲染可以对生成的 SVG 做断言测试。

## 生产化考量

"经得起生产考验"落到实处，就是下面 9 个风险都有对策，而且每条对策都能在真机上验证。

| 风险 | 对策 | 怎么验证 |
| --- | --- | --- |
| perf 崩溃或被 kill | daemon 看门狗按指数退避重启（最长 60s）；daemon 自己挂了由 systemd `Restart=always` 拉起 | `kill -9` perf 和 daemon，然后观察是否自动恢复 |
| perf 卡死、不再切片 | 超过 2 倍切片周期没有新文件，就先 SIGTERM 再 SIGKILL，然后重启 | 单元测试用假 perf 模拟 |
| 影响业务性能 | 99Hz + fp；systemd 里设 `CPUQuota=20%`、`Nice=10`、`MemoryMax=512M`；符号化用 nice 19 + ionice idle | 真机上用 pidstat 测 daemon 和 perf 的 CPU 占用 |
| 磁盘写满 | 三道 GC 限制 + 低水位暂停 | 把容量上限调小，观察是否删旧数据 |
| perf 丢样本 | 把 perf 输出里的 `LOST` 统计写进 index，`status` 里显示 | 查看 status 输出 |
| 权限 | 以 root 运行，或者用 `CAP_PERFMON` + `CAP_SYS_ADMIN`；启动时自检，给出可操作的报错 | 用非 root 用户启动，看报错信息 |
| JIT 语言没有符号 | perf 会自动读 `/tmp/perf-<pid>.map`；README 和 Skill 里说明 Java 用 `-XX:+PreserveFramePointer` 加 perf-map-agent，Node 用 `--perf-basic-prof` | 文档说明 |
| 系统时间跳变（NTP） | 用 `-k CLOCK_REALTIME` 时不受影响；用偏移量换算时，每片重新计算一次偏移 | 单元测试 |
| 虚拟机 CPU steal | 每秒采集 /proc/stat 的 steal 写进 index；query 和 status 显示 steal%，超阈值告警；利用率计算扣除 steal | 真机上用 stress-ng 在同宿主机制造争抢较难，改为单元测试用伪造的 /proc/stat 验证计算和告警 |

安装方式：用 `install.sh` 把单文件 `cpuprof` 拷到 `/usr/local/bin`，写入 systemd unit 和默认配置，然后 `systemctl enable --now`。卸载时保留数据目录。

## 测试方案与交付物

测试分三层，第三层在 4 台 VPS 上跑，执行结果提交进仓库作为交付证据。

| 层级 | 覆盖内容 | 运行环境 |
| --- | --- | --- |
| 单元测试（unittest，标准库） | perf script 解析、折叠、时间解析、时间窗选择、GC 策略、SVG 渲染和 diff 归一化 | 本地 Windows 和 VPS 都能跑，不依赖 perf |
| 组件测试 | 用假 perf 脚本模拟切片、崩溃和卡死，验证看门狗和处理流水线 | VPS |
| 真机端到端测试 | 安装 → 跑一个烧 CPU 的程序（C 编译，带可识别的函数名 `hot_spin_loop`）→ 等 3 片 → 按当时的时间点 query → 断言火焰图里有这个函数且占比最高 → diff 验证它变红 → kill perf 验证自愈 → 测量开销 | 4 台 VPS 并行跑 |

**仓库结构**

```
cpuprof/
├── cpuprof                       # 单文件 CLI（Python 标准库）
├── systemd/cpuprof.service
├── cpuprof.conf.example
├── install.sh / uninstall.sh
├── tests/                        # 单元 + 组件测试 + e2e 脚本
├── test-results/                 # 各 VPS 的执行日志和火焰图
├── .claude/skills/cpu-profiling/SKILL.md
├── docs/main_conversation_with_claude.md  # AI 对话导出
└── README.md                     # 使用说明 + 设计说明
```

**Skill**：告诉 AI 什么时候用这个工具（CPU 飙高、延迟抖动、"昨晚几点慢了"）、怎么安装、怎么按时间查询、怎么读火焰图和 diff、常见坑（虚拟机的 PMU、JIT 符号、帧指针），以及用 `--top` 在纯终端里定位热点的流程。

**提交历史**：按功能小步提交（骨架 → 解析 → 采集 → 存储/GC → 查询 → 火焰图 → diff → 测试 → 文档），每步提交前单元测试都要通过。

## 待讨论决策点

下面 7 个问题需要我们一起拍板，每条都写了我的建议。全部定下来后再开始写代码。

| # | 问题 | 可选方案 | 我的建议 | 决定 |
| --- | --- | --- | --- | --- |
| 1 | 进程怎么组织 | A. 单个 daemon 托管 perf 子进程 · B. 两个 systemd unit（perf 一个 + timer 一个） | A：状态集中，看门狗好做，只有一个 unit | 采纳建议 |
| 2 | 切片长度 | 10s / 30s / 60s | 60s：只影响数据延迟多久能查到，查询精度仍是 1 秒 | 采纳建议 |
| 3 | 默认保留策略 | 72h + 2GB + 剩余 10% 暂停 / 7 天 + 5GB | 72h + 2GB：小 VPS 也安全，配置里可改 | 采纳建议 |
| 4 | 调用栈方式 | fp / dwarf / lbr | 默认 fp，可配置；dwarf 开销大一个数量级 | 采纳建议 |
| 5 | idle（swapper）样本怎么处理 | 保留 / 丢弃但计数 | 丢弃但计数：`cpu-clock -a` 在空闲 CPU 上也会采样，丢掉能省大部分空间，计数留着算 CPU 利用率 | 采纳建议 |
| 6 | 是否保留 raw perf.data | 不保留 / 保留最近 N 片 | 保留最近 30 分钟（30 片）且总量不超过 500 MB，计入 2 GB 总上限，留给 `perf report` 深挖 | 采纳建议 |
| 7 | 最低 Python 版本 | 3.6 / 3.8 / 3.11 | 3.6：兼容 CentOS 7 这类老生产机，只是不用新语法 | 采纳建议 |

## 实现时的偏差

- **Skill 的位置**：方案里写的是 `.claude/skills/cpu-profiling/`，实际放在仓库的 `skill/cpu-profiling/`，并且带上可部署的 `scripts/` 副本，做成自包含的 Skill
- **主程序文件名**：仓库里是 `cpuprof.py`，安装时拷成 `/usr/local/bin/cpuprof`
- **raw 目录**：每次启动 perf 用一个独立的 `raw/<run>/` 子目录，处理完的切片改名为 `.done` 保留在原处，不再另存
- **steal**：单独存成 `steal/YYYYMMDD.tsv`，没有写进 index
- **卡死判定**：用当前 run 目录里最新切片文件的 mtime，阈值是 `stall_factor × slice + stall_grace_seconds`（默认 2 × 60s + 30s），避免处理慢被误判为 perf 卡死
- **参数名**：`--baseline` 实际叫 `--baseline-at`（另有 `--baseline-from/--baseline-to/--baseline-window`）；`--top N` 配合 `--format top` 使用；没有做 `--tz`，时区用环境变量 `TZ`
