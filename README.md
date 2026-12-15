# MD_detector

通过 SSH 持续监视远程 MD（分子动力学）任务的命令行工具。

```
┌──────────────────────────────────────────────────────────────────────────┐
│ debian  224核  load 204.17 214.06 208.33  8×GeForce RTX 5090  477ms      │
│ 主机 CPU █████████████░ 95%                                              │
│ ╭──────────────────────────────────────────────────────────────────────╮ │
│ │ #1 PID 2057846 R gmx mdrun -deffnm production-10ns -cpi ...          │ │
│ │ GPU0 92% 16/32G GeForce RTX 5090   CPU 188%/224核   已运行 02:14:47  │ │
│ │ 目录 /build/validate/ala3/.../opesmultit-10ns-start-20261209         │ │
│ │ 模拟 ██░░░░░░░░░░░░░░░░░░  11.18%   1.118 ns / 10.000 ns             │ │
│ │ 剩余 8.882 ns  预计还需 7天01:07:00  ≈1.26 ns/day  step 2,236,000     │ │
│ ╰──────────────────────────────────────────────────────────────────────╯ │
└──────────────────────────────────────────────────────────────────────────┘
```

## 它做了什么

1. 读取 `~/.ssh/config`，把所有 `Host` 视为候选服务器（同一目标地址的多个别名自动去重）。
2. 用系统自带的 `ssh` 建立**常驻连接**（不加 `ControlMaster`，用 stdin 喂命令 +
   帧协议），每轮每台机器只需 1~2 次往返，因此刷新频率可以做到 1~2 秒。
3. 找出**当前用户**的进程，本地再用更严格的规则判定哪个是真正的
   MD 引擎（`gmx`/`gmx_mpi`/`mdrun`/`pmemd`/`namd2`/`lmp`/`openmp`/`cp2k`…），
   并剔除 `gmx --version`、`grep` 之类的探测命令与重复的父子包装进程。
   同时用**两条并行的容器识别逻辑**，覆盖"任务跑在容器里、宿主上看不到"的情况：
   - **cgroup scope**：读 `/proc/<pid>/cgroup` 里的 `docker-<id>`，把宿主进程
     对到容器（适用于容器内 UID 直接映射到宿主的节点，如 210）。
   - **容器归属 + 挂载路径**：一次 `docker inspect` 批量取全部运行中容器的挂载，
     凡挂载源属于当前用户（`$HOME` 之下，或路径中含用户名段且可写）就认为该容器
     是"自己的"，再 `docker top` / `docker exec` 进去找 MD 引擎、工作目录和日志。
     这是 104 这类节点的唯一可行方式——那边 mdrun 属主是 `root`，且
     `fs.protected_*` 让非 root 读不到别人的 `/proc/<pid>/cwd`。
   两条路的进程会打上容器名，面板标题显示为 `PID 1 容器 codh-ld-r01-…`。
4. 用 `nvidia-smi` 的 compute-apps 段把 PID 映射到具体显卡，并读取每张卡的
   利用率与显存占用；`top -b -n1` 给出整机 CPU/内存水位。
   （容器任务的 pid 用宿主 pid 参与这段映射，因此 GPU 归属照样准确。）
5. 进入该进程的工作目录（**自动处理容器 / chroot**：如果路径在登录 shell 里不可见，
   改走 `/proc/<pid>/root/...`），列出目录内容。
6. 抓取日志：进程的 stdout/stderr 重定向目标、工作目录下命中关键字的
   `*.log` / `*.out` / `*.stdout`、以及 GROMACS 的 `mdinfo`（最实时）。
   默认关键字 `md|step7|production`，可用 `--pattern` 改。
7. 解析日志得到**模拟时长 + 百分比**：
   - GROMACS：`Step/Time` 行 + `dt`/`nsteps`/`tinit`
   - AMBER：`NSTEP =` / `TIME(PS) =` + `NSTLIM`/`DT`
   - NAMD / LAMMPS：尽力而为（只给时长）
   同时用两轮之间的差值估算速度（ns/day）与剩余时间。
8. `rich` 全屏渲染，固定节奏刷新（不会因某台机器慢而卡住），支持键盘控制。

## 安装

只依赖 Python 3.9+ 和 `rich`：

```bash
pip install rich
```

无需安装，直接运行：

```bash
python3 mdwatch.py                # 或 ./mdwatch.py
```

想做成全局命令：

```bash
pip install -e .                  # 见 pyproject.toml，安装后可用 `mdwatch`
```

## 用法

```bash
mdwatch                          # 监控 ~/.ssh/config 里所有主机，5 秒刷新
mdwatch -H 210 -H 117            # 只监控指定主机（别名或 IP 片段）
mdwatch 210 117                  # 同上，位置参数写法
mdwatch -i 2                     # 2 秒刷新
mdwatch --once                   # 采一次就退出
mdwatch --json                   # 单次采集，输出 JSON（便于接脚本/告警）
mdwatch -q                       # 紧凑的一行一台任务，适合 grep / 二次处理
mdwatch --pattern "md|step7|prod|equil"   # 自定义日志文件名关键字
mdwatch --depth 3                # 工作目录往下扫 3 层找日志
mdwatch --list-hosts             # 看看解析出来的主机与密钥
mdwatch --ls 210:/path/to/md     # 列远程目录（容器路径自动解析）
mdwatch --kill 210:12345         # 给远程进程发 SIGTERM
```

运行中的快捷键：

| 键 | 作用 |
|----|------|
| `q` / `Ctrl-C` | 退出 |
| `r` | 立即刷新 |
| `+` / `-` | 刷新间隔 ×1.5 / ÷1.5 |
| `↑` / `↓` | 上下滚动一行 |
| `PgUp` / `PgDn` | 上下翻一页 |
| `Home` / `End` | 跳到顶部 / 底部 |
| `c` | 切换紧凑 / 详细布局 |
| `h` | 显示/隐藏帮助 |

## 内容超出一屏怎么办

`rich` 的整屏刷新模式不会产生 scrollback，内容比终端高时就会被裁掉。mdwatch 的处理：

1. **自动紧凑**：常规布局装不下时，自动换成紧凑布局（去掉边框、次要信息，长命令与
   路径单行截断）。状态栏会标 `[自动紧凑]`，通常这样就能一屏看完。
2. **滚动**：紧凑后仍超出时，用 `↑↓ / PgUp / PgDn / Home / End` 移动视口。底部状态栏
   始终显示 `↑上方 N 行 ↓下方 N 行` 与 `第 x-y / n 行`，不会出现「看不见还有内容」。
3. **手动切换**：`c` 键在紧凑 / 详细之间切换；状态栏显示 `[手动紧凑]` 或 `[详细]`。

## 参数

| 参数 | 默认 | 说明 |
|------|------|------|
| `-H/--host` | 全部 | 只监控指定主机，可重复 |
| `-i/--interval` | `5` | 刷新间隔（秒），运行时可调 |
| `--once` | – | 单次采集 |
| `--json` | – | 输出 JSON（隐含单次） |
| `-q/--quiet` | – | 紧凑输出 |
| `-p/--pattern` | `md\|step7\|production` | 日志文件名关键字（`\|` 分隔） |
| `--depth` | `2` | 日志扫描深度 |
| `--channels` | `2` | 每台主机保持的连接数（GPU 慢节点建议 ≥2） |
| `--connect-timeout` | `8` | SSH 连接超时 |
| `--timeout` | `30` | 单次采集命令超时 |
| `--no-probe` | – | 跳过 TCP 端口探活，直接 SSH |
| `--config` | `~/.ssh/config` | 指定 ssh 配置文件 |

环境变量 `MDWATCH_REMOTE_USER` 可在 config 未写 `User` 时覆盖远端用户名。

## 进度与速度是怎么算的

- **模拟时长 + 百分比**：从日志里取出最后一个 `Step/Time` 行（GROMACS）或
  `NSTEP/TIME(PS)`（AMBER），配 `nsteps × dt` 得到总时长。两者**同时**显示，
  例如 `1.125 ns / 10.000 ns  11.25%`。有 `mdinfo` 时优先用它（写得更频繁）。
- **速度 / 剩余时间**：优先用日志里 `Writing checkpoint, step N at <时间戳>` 的
  **绝对时间**推算 —— 时间跨度长，一次采集就能给出结果，不用等两轮刷新。没有
  checkpoint 行时，退化为两轮采样实测：先把采样压成「数值第一次出现」的序列，
  丢掉**第一条**（它可能在开始监控之前就写好了，拿它当基准会把速度算快几倍），
  再对最近几跳的速率取中位数。
- **日志停滞提醒**：冷却阈值不是常数。取最近几次写日志间隔的中位数 × 2.5
  （下限 120s）作为判据 —— 210 上约 1 分钟写一行，属正常；超过这个量级才提示
  `日志 XX 未更新`。

210 上的实测（2026-12-14，`production-10ns`）：约 40 分钟写一行日志、每次前进
0.5 ps，即 `≈0.32 ns/day`，剩余时间约 27 天。checkpoint 时间戳与逐轮采样两个
独立来源给出的数字一致 —— 这是速度算法可信的判据。

## 实测环境说明

本工具在下列机器上验证过（`~/.ssh/config` 里的别名）：

| 别名 | 系统 | GPU | 状态 |
|------|------|-----|------|
| `210` | Debian, 224 核 | 8×RTX 5090 | 有 MD 任务（容器内），单次采集约 0.5s |
| `104` | 96 核 | 8×RTX 4090 | 可连，当前用户无 MD 任务，单次采集约 0.6s |

> 另有一台 `117`（4×RTX 3090）连通性正常，但它的 `nvidia-smi` 单次要 15~30s。
> 因此 GPU 状态是**独立连接 + 异步缓存**采集的：主采集永远不等它，界面先用上一次
> 的 GPU 数据，`--once/--json` 时才同步等待。日常只想看任务进度时，用
> `-H 210 -H 104` 限制主机最快。

只用 `210` 和 `104` 时：

```bash
./mdwatch.py -H 210 -H 104
```

## 设计要点 / 坑

- **不依赖 paramiko**：直接用系统 `ssh`，`BatchMode=yes` 保证不会卡在密码提示上，
  密钥不可用时立刻报错而不是挂死。
- **协议**：远端跑一个 `while read id; read b64; do eval $(echo $b64|base64 -d); done`
  循环，命令用 base64 传输（多行脚本也不会破坏协议），输出用 `\x1e\x1eMDWATCH\x1e`
  帧头 + `\x1e\x1eMDWATCH_END\x1e` 帧尾包裹。
- **容器里的路径**：很多 MD 任务跑在 docker/singularity 里，它的 cwd 在登录 shell
  的挂载命名空间中不存在。工具统一用 `/proc/<pid>/root` 前缀访问，展示时再把前缀
  去掉。
- **容器任务识别**：两条逻辑并行，互不依赖。
  `cgroup` 只看宿主进程的 cgroup scope，便宜且不需要 docker 权限；
  `mount` 需要 `docker ps`/`docker inspect`/`docker top`/`docker exec` 可用，
  一次 inspect 批量取全部容器，再对"属于自己"的容器逐个 exec。
  归属判定**不能只看 `$HOME`**：104 上数据在 `/data2/zyt/`、`/data/zyt/`，
  而 `$HOME` 是 `/home/zyt`。
- **慢 GPU 节点**：个别机器 `nvidia-smi` 单次要 15~30 秒。GPU 采集因此拆成独立
  查询并异步刷新/缓存，主采集和界面不被拖慢；`--once/--json` 时改为同步以保证
  输出完整。
- **进程判定**：远端用宽松正则筛候选（省流量），本地 `procclass` 再严格定性，
  支持 `bash -c "gmx mdrun ..."`、`mpirun gmx_mpi mdrun ...`、`srun ...`、
  `docker run ... gmx mdrun ...` 等包装形式，并把父子重复卡片合并成一个。
- 远端只需要 `bash`、`coreutils`、`awk`、`grep`；没有 Python、没有第三方依赖。

## 代码结构

```
mdwatch/
  ssh.py          ~/.ssh/config 解析、常驻连接池、帧协议
  remote.py       远端采集脚本生成（进程/GPU/top/日志摘要）+ 输出解析
  snapshot.py     把一次采集结果组装成 HostSnapshot / TaskView
  procclass.py    进程角色判定（engine / wrapper / other）与去重规则
  logprogress.py  GROMACS / AMBER 等日志的进度解析、日志优先级打分
  monitor.py      并行采集、GPU 异步缓存、速度估算、目录/终止等交互
  render.py       rich 渲染
  watch.py        主循环（后台采集 + 固定节奏重绘 + 键盘）
  cli.py          命令行入口
tests/
  run_tests.py    无 pytest 也能跑的测试脚本
  test_parsing.py 解析层单测
```

跑测试：

```bash
python3 tests/run_tests.py     # 或 pytest tests/
```
