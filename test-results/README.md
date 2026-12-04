# 测试与执行结果

本目录是 4 台真实 VPS 上执行 `tests/e2e.sh` 的完整产物：日志、火焰图、差分火焰图、开销测量。全部是原始输出，没有手工修改。

## 怎么运行

```bash
# 1. 单元测试 + 组件测试：不需要 root，也不需要 perf；组件测试只在 Linux 上运行（Windows 上自动跳过）
python3 -m unittest discover -s tests -v

# 2. 真机端到端测试：需要 root 和一台 Linux 机器，约 4 分钟
#    会把 cpuprof 安装成 systemd 服务，测试结束后恢复默认配置并保持运行
sudo bash tests/e2e.sh /root/cpuprof-e2e
```

## 测试分层

| 层级 | 文件 | 测什么 | 环境 |
|---|---|---|---|
| 单元测试 | `tests/test_cpuprof.py` | 用真机抓的 `perf script` 输出（`tests/fixtures/perf_script_real.txt`）测解析与折叠；时间解析（绝对时间、`HH:MM`、`-10m`、epoch）；按秒查询与 pid/comm 过滤；steal 计算与告警；GC 的保留时长、总容量、raw 窗口、failed 清理；索引容错与重建；SVG 合法性、差分配色；配置加载 | 任意平台 |
| 组件测试 | `tests/test_daemon.py` + `tests/fake_perf.py` | 真实 daemon 对接假 perf：完整流水线、`kill -9` perf 后自愈、perf 卡死检测、单调时钟兜底、SIGTERM 优雅退出（最后一片也要处理完）、perf 不存在时快速失败 | Linux |
| Skill 测试 | `tests/test_skill.py` | SKILL.md 的 frontmatter；`scripts/` 里的副本与主代码逐字节一致；文档里引用的文件、命令、参数都真实存在 | 任意平台 |
| 真机 e2e | `tests/e2e.sh` | 见下表 14 步 | 4 台 VPS |

### e2e 的 14 步

| 步骤 | 做什么 | 断言 |
|---|---|---|
| 1 | 跑单元 + 组件测试 | 全部通过 |
| 2 | `install.sh` 安装成 systemd 服务（测试时切片改为 20s） | 预检全部 OK，daemon 运行，时钟为 realtime |
| 3 | 安静 45 秒，作为基线 | — |
| 4 | 运行 `tests/hot.c`，在 `hot_spin_loop` 里烧 45 秒 CPU | — |
| 5 | 等待覆盖事故时段的切片完成符号化 | 事故结束后 90 秒内能查到 |
| 6 | **事后**按事故中点的时间查询 top | 最热的函数是 `hot_spin_loop` |
| 7 | 用墙上时间字符串生成火焰图 | SVG 合法，调用链 `hot → main → handle_request → hot_spin_loop` 完整 |
| 8 | `--comm` 和 `--pid` 过滤 | 只剩 hot 进程 |
| 9 | 差分火焰图：事故时段对比基线 | `hot_spin_loop` 是红色（变热） |
| 10 | 安静 60 秒，测黑匣子自身开销 | perf + daemon < 单核 5% |
| 11 | `kill -9` perf，再 `kill -9` daemon | 看门狗重启 perf，systemd 重启 daemon，最终只有 1 个 perf（没有孤儿进程） |
| 12 | 把真实数据拷一份，总容量上限设为数据量的一半，执行 GC | 大小降到上限以内，最老的被删，最新的保留 |
| 13 | 把低水位阈值设成 99.9% 启动 daemon | 自动进入 `paused_low_disk` |
| 14 | `cpuprof status` | 退出码 0，health OK |

## 执行结果（2026-12-04）

| 机器 | 系统 / 内核 | 结果 | 事故后多久可查 | 最热函数 | 空闲开销（单核占比） | perf 自愈 | daemon 自愈 |
|---|---|---|---|---|---|---|---|
| [AtmosNode 9950X](atmosnode-9950x/) | Debian 13 / 6.12.117 | **16/16 通过** | 15s | hot_spin_loop 90.5% | 1.08% | ~3s | ~9s |
| [香港 EPYC-Lite](hk-epyc-lite/) | Debian 12 / 6.1.0-53 | **16/16 通过** | 15s | hot_spin_loop 87.2% | 2.32% | ~3s | ~10s |
| [Cloudnium Chicago](cloudnium-chicago/) | Debian 12 / 6.1.0-52-cloud | 15/16（见下文） | 18s | hot_spin_loop 88.8% | 3.63% | ~3s | ~11s |
| [ty云 香港 20M](ty-hk-20m/) | Debian 12 / 6.1.0-10 | **16/16 通过** | 18s | hot_spin_loop 87.3% | 4.43% | ~3s | ~11s |

4 台都是 2 核 KVM 虚拟机，都用 `cpu-clock` 软件事件、`CLOCK_REALTIME` 时间戳。

**开销拆分**（`overhead.txt`，安静 60 秒期间用 `/proc/<pid>/stat` 测的 CPU 时间）：

| 机器 | perf record | daemon + perf script | 合计（单核） | 合计（整机 2 核） |
|---|---|---|---|---|
| AtmosNode 9950X | 0.18% | 0.90% | 1.08% | 0.54% |
| 香港 EPYC-Lite | 0.47% | 1.85% | 2.32% | 1.16% |
| Cloudnium Chicago | 0.55% | 3.08% | 3.63% | 1.82% |
| ty云 香港 20M | 0.58% | 3.85% | 4.43% | 2.22% |

大头是每个切片跑一次的 `perf script`（符号化），差异主要来自 CPU 性能。e2e 为了测得快，把切片改成了 20 秒，perf script 的运行次数是默认配置（60 秒）的 3 倍，所以默认配置下的开销应该更低（这是推算，没有单独测）。

## 已知问题与说明

- **Chicago 第 12 步（GC 容量上限）失败，是测试脚本测量方法的问题，不是 GC 的问题。** 日志显示 GC 正常删掉了最老的 3 个分段（`gc removed: ... "segments": 3`），但脚本用 `du -sb` 统计大小，而 `cpuprof gc` 会创建空的 `raw/`、`failed/`、`steal/` 目录；在 ext4 上每个目录本身占 4096 字节，于是"删完反而更大"。其他 3 台的文件系统上目录大小很小，所以碰巧通过。脚本已改成只统计文件字节数（与 GC 自己的算法一致），这次修改提交后还没在真机上重跑。
- 香港 EPYC-Lite 和 ty云 的 `e2e.log` 停在最后一步"恢复默认配置"，没有写出 `RESULT` 汇总行；在那之前的 16 项检查全部是 PASS。
- 最终这一轮之前还跑过几轮，发现并修复了这些问题（详见 git 提交历史）：
  - 看门狗把"处理慢"误判为"perf 卡死"，改为用切片文件的 mtime 判断；
  - 退出时最后一片没有处理，原因是 1 秒防抖门槛，改为 perf 退出后不设门槛；
  - gcc 12 下叶子函数的调用者丢失，测试程序改用 `-O0` 编译；
  - 有台机器缺 libc 头文件，脚本自动安装；
  - bash 5.1 的 `wait` 会等待 tee 进程替换导致卡死，改为只等指定 pid。

## 每台机器目录里的文件

| 文件 | 内容 |
|---|---|
| `e2e.log` | 完整执行日志，每一步的 PASS/FAIL |
| `unittest.log` | 单元 + 组件测试输出（30 个测试） |
| `install.log` | 安装与预检输出 |
| `top.summary` / `top.txt` | 事故时段的查询摘要（覆盖率、利用率、steal）与 Top 函数 |
| `flame.svg` | 事故时段火焰图，浏览器打开可以点击缩放、Ctrl+F 搜索 |
| `hot.folded` | `--comm hot` 过滤后的折叠栈 |
| `diff.svg` / `diff_top.txt` / `diff.summary` | 事故时段对比基线的差分火焰图与差分 Top |
| `overhead.txt` | 空闲开销测量 |
| `list.txt` | 已存数据的分段列表 |
| `status.txt` | 最终的 `cpuprof status` 输出 |
| `lowdisk.log` | 低磁盘保护测试的 daemon 日志 |
