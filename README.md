# cpuprof：Linux 7x24 持续 CPU Profiling 黑匣子

让 `perf` 像飞机黑匣子一样常驻后台采样。出了问题，只要给出时间点，就能调出当时的 CPU 采样数据，生成火焰图定位根因。

```bash
cpuprof query --at "2026-12-04 03:12" --window 2m -o flame.svg              # 当时的火焰图
cpuprof query --at 03:12 --window 2m --format top                           # 终端里直接看最热的函数
cpuprof diff  --at 03:12 --baseline-at 02:45 --window 2m -o diff.svg        # 出事时 vs 正常时
```

- **单文件、零依赖**：`cpuprof.py` 只用 Python 标准库，支持 Python 3.6 及以上，加上 systemd unit 就能部署
- **事后回溯**：查询精度 1 秒，默认保留 72 小时 / 2 GB
- **生产可用**：空闲开销为单核的 1% 到 4.4%（2 核真机实测，测试用 20 秒切片），写不爆磁盘，perf 或 daemon 崩溃后自动恢复
- **可复用 Skill**：[`skill/cpu-profiling/`](skill/cpu-profiling/SKILL.md) 让 AI 编程助手按标准流程完成"部署、回溯、出火焰图、给出根因"

## 目录

| 路径 | 内容 |
|---|---|
| `cpuprof.py` | 全部实现：daemon、符号化流水线、存储与 GC、查询、火焰图和差分火焰图渲染 |
| `systemd/cpuprof.service`、`install.sh`、`uninstall.sh`、`cpuprof.conf.example` | 部署 |
| `skill/cpu-profiling/` | **Skill**：`SKILL.md` + `scripts/`（自包含的可部署副本）+ `references/` |
| `tests/` | 单元测试、组件测试（假 perf）、真机端到端测试 `e2e.sh` |
| `test-results/` | 4 台真机的执行结果：日志、火焰图、差分图、开销 |
| `docs/` | `design.md` 技术方案文档；`design-comments_with_claude.md` 方案文档评论区的讨论原文；`perf-cpu-clock-discussion_with_chatgpt.md` 关于 cpu-clock 精度与容器兼容性的讨论；`main_conversation_with_claude.md` AI 完整对话记录（由 `tools/export_conversation.py` 生成） |

---

# 使用说明

## 安装

需要 root。安装脚本会自动安装 perf（apt、dnf 或 yum），执行预检，然后启动服务：

```bash
git clone https://github.com/PolarisSun729/cpuprof.git && cd cpuprof
sudo ./install.sh
cpuprof status
```

```
daemon : running (pid 120394, heartbeat 0s ago)
perf   : pid 120404, clock=realtime, restarts=0
slices : 0 processed since start, last one 18s ago
steal  : 0.0% (last minute)
data   : 2026-12-04 09:20:37 ~ 2026-12-04 09:23:17, 8 segments, 4665 busy samples
disk   : 6.1 MB used of 2048 MB cap, 91.8% free on the filesystem
health : OK
```

`status` 的退出码是 0 表示健康、1 表示降级，可以直接接入监控。卸载用 `sudo ./uninstall.sh`，默认保留数据，加 `--purge` 全部删除。

## 查询

时间格式：`"2026-12-04 03:12:30"`、`03:12`（今天；如果这个时间还没到，就是昨天）、`-15m`（相对现在）、epoch 秒。按本机时区解析，可以用环境变量 `TZ` 修改。

| 需求 | 命令 |
|---|---|
| 某个时间点前后 2 分钟的火焰图 | `cpuprof query --at "03:12" --window 2m -o flame.svg` |
| 指定起止时间 | `cpuprof query --from "03:10" --to "03:15" -o flame.svg` |
| 终端里看 Top 函数 | `cpuprof query --at 03:12 --format top --top 30` |
| 只看某个进程 | `--comm 'java\|nginx'`（正则）或 `--pid 1234,5678`；加 `--per-pid` 按 pid 拆分 |
| 导出给 speedscope 或 flamegraph.pl | `cpuprof query --at 03:12 --format folded > x.folded` |
| 差分火焰图 | `cpuprof diff --at 03:12 --baseline-at 02:45 --window 2m -o diff.svg` |
| 差分 Top（按自身耗时的变化排序） | `cpuprof diff --at 03:12 --baseline-at 02:45 --format top` |
| 查看已有数据和缺口 | `cpuprof list` |
| 预检 | `cpuprof check` |

每次查询都会先在 stderr 输出一段摘要，**看结论之前先看这段**：

```
window : 2026-12-04 16:01:19 ~ 2026-12-04 16:01:49 (31s), 3 segment(s), coverage 100%
samples: 3263 busy, 2875 idle, 3263 selected for the graph
cpu    : 53.2% utilization of non-stolen CPU time (busy / (busy + idle))
steal  : avg 0.2%, max 0.5%
WARNING: steal 23.0% > 10% in this window: the slowdown may come from the hypervisor/host ...
```

- **coverage < 100%**：时间窗内有一部分没有数据（daemon 重启、磁盘不足暂停、数据已过期），会给出告警
- **steal 告警**：虚拟机的 CPU 被宿主机抢走了。火焰图看不出这种变慢，问题可能不在代码
- **cpu 利用率低**：CPU 不是瓶颈，应该去查 I/O、锁或下游服务

火焰图 SVG 是自包含的：点击放大，Ctrl+F 正则搜索（显示匹配占比），悬停查看样本数和占比。差分图的宽度取自出事窗口：红色表示占比比基线高，蓝色表示比基线低，两边各自按总样本归一化后再比较。

## 配置

配置文件是 `/etc/cpuprof.conf`（INI 格式），完整注释见 [`cpuprof.conf.example`](cpuprof.conf.example)。常用项：

| 键 | 默认 | 说明 |
|---|---|---|
| `event` | `cpu-clock` | 软件事件，物理机、虚拟机、容器都能用；物理机可以改成 `cycles` |
| `frequency` | `99` | 采样频率（Hz） |
| `call_graph` | `fp` | `fp` / `dwarf` / `lbr` |
| `slice_seconds` | `60` | perf 切片周期；只影响数据多久能查到，不影响查询精度 |
| `retention_hours` / `max_total_mb` | `72` / `2048` | 保留时长和总容量上限，哪个先到就先删最老的 |
| `raw_keep_minutes` / `raw_max_mb` | `30` / `500` | 保留最近的原始 perf.data，留给 `perf report` 深挖；计入总容量 |
| `min_free_pct` / `resume_free_pct` | `10` / `15` | 剩余空间低于 10% 时暂停 perf，恢复到 15% 后继续 |
| `steal_warn_pct` | `10` | steal 告警阈值 |

## 作为 Skill 使用

`skill/cpu-profiling/` 是一个自包含的 Agent Skill，格式符合 Claude Code 的约定：

```bash
cp -r skill/cpu-profiling ~/.claude/skills/        # 全局可用；放在项目的 .claude/skills/ 下则只对该项目生效
```

用户问"昨晚 3 点 API 很慢，是什么在烧 CPU？"时，AI 会按 `SKILL.md` 的流程处理：确认黑匣子在运行（没有就安装）、把时间换算成主机时区、先看 top 再出火焰图、和基线做 diff、读告警，最后给出带数据支撑的根因结论。`references/` 里放了火焰图模式与根因的对照表，以及排障手册。`scripts/` 是可直接部署的副本，`tools/sync_skill.sh` 负责同步，`tests/test_skill.py` 保证副本和主代码一致、文档里提到的命令和参数都真实存在。

---

# 设计说明

完整的技术方案讨论稿见 [`docs/design.md`](docs/design.md)，下面是要点。

## 架构

```
 systemd (cpuprof.service: Restart=always, CPUQuota=20%, MemoryMax=512M, Nice=10)
   └─ cpuprof daemon (Python)
        ├─ perf record -e cpu-clock -F 99 -a -g -k CLOCK_REALTIME --switch-output=60s   (子进程, PDEATHSIG)
        ├─ 处理线程: 新切片 → nice/ionice perf script → 解析 → 按秒聚合 → data/YYYYMMDD/*.folded.gz + index.jsonl
        ├─ 主循环(1s): 看门狗 / steal 采样 / GC / 磁盘水位 / state.json 心跳
        └─ 退出: SIGINT 给 perf 让它写出最后一片 → 处理完 → 状态 stopped

 cpuprof query/diff → 读 index 选出重叠分段 → 按秒过滤 → 火焰图 SVG / top / folded
```

## 关键决策

| 决策 | 选择 | 理由 |
|---|---|---|
| 采集方式 | 7x24 连续采集，按 60s 切片 | 需求是**事后**回溯，必须一直在录，不能等出事再开始；切片由 perf 自带的 `--switch-output` 完成 |
| 何时符号化 | **每片落盘后立即符号化** | 事后再解析 perf.data 时，进程已经退出、二进制可能升级、容器已经销毁，符号会变成 `[unknown]`。立即符号化还能让体积缩小一到两个数量级，查询也不用再跑 perf |
| 存储格式 | 按秒分桶的折叠栈（`秒 pid comm 栈 计数`），gzip | 查询精度 1 秒，与切片长度无关；可以按 pid 或 comm 过滤；可以导出成标准 folded 格式 |
| 事件 | `cpu-clock`（软件事件） | 在 4 台 KVM 真机上实测，硬件 `cycles` 都报 `PMU Hardware doesn't support sampling`；软件事件到处都能用 |
| 时间对齐 | `-k CLOCK_REALTIME`，不支持时退回单调时钟 + 偏移量 | 样本时间戳直接是墙上时间；兜底方案的误差在毫秒级 |
| idle 样本 | 丢弃，但按秒、按 CPU 计数 | `cpu-clock -a` 在空闲 CPU 上也会采样；丢掉这些样本省下大部分空间，计数保留下来用于计算利用率 |
| 虚拟机 steal | 每秒读一次 `/proc/stat`，单独存储 | 被宿主机抢走的时间里不会产生样本，火焰图看不出来，所以单独记录并告警 |
| 调用栈 | 默认 fp | 开销最低；dwarf 每个样本要拷 8KB 栈，不适合常驻 |
| 进程模型 | 单个 daemon 托管 perf 子进程 | 状态集中，看门狗容易做，只有一个 systemd unit |
| 火焰图 | 自研 SVG 渲染器（约 200 行） | 不依赖 perl 和 flamegraph.pl，没有许可证问题，可以对生成的 SVG 做断言测试 |

## 生产可靠性

| 风险 | 对策 | 验证 |
|---|---|---|
| perf 崩溃或被 kill | 看门狗按指数退避重启（1s 到 60s，稳定运行 5 分钟后重置） | e2e 中 `kill -9 perf`，约 3 秒后自动恢复 |
| perf 卡住、不再切片 | 以最新切片文件的 mtime 判断，超过 `2 × slice + 30s` 就重启 | 组件测试用假 perf 模拟卡死 |
| daemon 自身崩溃 | systemd `Restart=always`；perf 设置了 `PR_SET_PDEATHSIG`，不会变成孤儿进程 | e2e 中 `kill -9` daemon，约 10 秒后恢复，并且只剩一个 perf |
| 影响业务性能 | 99Hz + fp；`CPUQuota=20%`、`Nice=10`、IO idle；符号化用 nice 19 + ionice idle | 真机实测开销见下文 |
| 磁盘被写满 | 三道 GC 限制（保留时长、总容量、raw 窗口）+ 低水位暂停（双阈值防抖动） | e2e：容量上限生效；低水位时进入 `paused_low_disk` |
| 崩溃导致数据损坏 | 所有文件先写临时文件再 rename；容忍 index 最后一行写坏；启动时重建索引 | 单元测试 |
| 单片处理失败 | 移到 `failed/`，不阻塞后面的切片 | 代码路径 + GC 清理 |
| 丢样本 | 解析 `perf script` 输出的 lost chunks，记录进 index，查询时告警 | 摘要输出 |

## 已知限制

- 叶子函数的直接调用者在 fp 回溯里可能丢失（GCC 在 -O1 及以上不给叶子函数建栈帧，gcc 12 实测会忽略 `-mno-omit-leaf-frame-pointer`），叶子函数本身和它的 self% 不受影响；没开帧指针的库，调用栈只有 1 到 2 层
- 解释型语言（Python、Ruby）在火焰图里是解释器的 C 栈；JIT 语言需要 perf map（见 Skill 的排障手册）
- 只采集 on-CPU 时间。等锁、等 I/O 这类 off-CPU 时间不在火焰图里，摘要里的低利用率会提示这种情况

---

# 测试

```bash
python3 -m unittest discover -s tests -v       # 单元测试 + 组件测试（Linux 上运行组件测试，不需要 root 和 perf）
sudo tests/e2e.sh /tmp/cpuprof-e2e             # 真机端到端（需要 root；会把服务安装好并保持运行）
```

- **单元测试**：解析真实的 `perf script` 输出、聚合、时间解析、按秒查询和过滤、steal 计算和告警、GC 的各项策略、索引重建、SVG 合法性和差分配色、配置
- **组件测试**：用真实的 daemon 加 `tests/fake_perf.py` 测试完整流水线、kill 后自愈、卡死检测、单调时钟兜底、优雅退出、perf 缺失时快速失败
- **Skill 测试**：frontmatter、打包副本与主代码一致、文档里引用的文件、命令和参数都真实存在
- **真机 e2e**（`tests/e2e.sh`）：安装为 systemd 服务，先记录 45 秒安静基线，再运行 `hot` 在 `hot_spin_loop` 里烧 45 秒 CPU，**事后**按时间点查询，断言最热的函数和调用链正确；然后验证差分图里它是红色、过滤器、开销、kill -9 自愈、GC 上限、低磁盘暂停、status

## 真机执行结果

2026-12-04 在 4 台 2 核 KVM VPS 上执行，完整日志、火焰图、差分图和开销数据在 [`test-results/`](test-results/README.md)（中文说明见该目录的 README）。

| 机器 | 系统 / 内核 | 结果 | 事故后多久可查 | 最热函数 | 空闲开销（单核占比） | perf / daemon 自愈 |
|---|---|---|---|---|---|---|
| AtmosNode 9950X | Debian 13 / 6.12 | **16/16 通过** | 15s | hot_spin_loop 90.5% | 1.08% | ~3s / ~9s |
| 香港 EPYC-Lite | Debian 12 / 6.1 | **16/16 通过** | 15s | hot_spin_loop 87.2% | 2.32% | ~3s / ~10s |
| Cloudnium Chicago | Debian 12 / 6.1 cloud | 15/16 | 18s | hot_spin_loop 88.8% | 3.63% | ~3s / ~11s |
| ty云 香港 20M | Debian 12 / 6.1 | **16/16 通过** | 18s | hot_spin_loop 87.3% | 4.43% | ~3s / ~11s |

- Chicago 唯一的失败在 GC 容量检查：GC 实际正常删除了最老的分段，是测试脚本用 `du` 计入了 GC 新建的空目录（ext4 上每个 4KB）。脚本已改为只统计文件字节，修改后还没在真机上重跑。
- 开销的大头是每个切片跑一次的 `perf script`。e2e 用的是 20 秒切片，默认 60 秒切片下 perf script 次数只有三分之一。
- 本地（Windows）：`python -m unittest discover -s tests` 共 30 个测试，26 个通过，4 个需要 Linux 的组件测试自动跳过；在 4 台 VPS 上 30 个全部通过（见各机器的 `unittest.log`）。
