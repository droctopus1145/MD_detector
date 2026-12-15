"""远程采集脚本：每轮每台主机执行一次，结果以换行分帧、制表符分隔返回。

远端输出格式（每行一条记录）：  KEY \t 字段1 \t 字段2 ...

设计要点
--------
* 纯 bash + coreutils + awk/grep/sed，不依赖远端 Python。
* 进程信息优先读 /proc（Linux），ps 兜底。
* 容器/chroot 情况：进程的 cwd 在登录 shell 的命名空间里可能不可见，
  因此统一用 ``/proc/<pid>/root`` 前缀访问同一路径。
* 日志发现：① 运行中进程的 stdout/stderr 重定向目标；② 工作目录浅层扫描
  命中的 *.log / *.out / *.stdout / mdinfo；③ 上一轮已发现的文件。
  发现结果在同一轮内直接摘要（head + 最近 Step 行 + tail），流量可控。
"""

from __future__ import annotations


def q(s: str) -> str:
    """单引号安全引用。"""
    return "'" + s.replace("'", "'\\''") + "'"


# compute-apps 与 GPU 信息分别采集。
# 注意 1：部分节点驱动慢，nvidia-smi 单次可能耗时 15s 以上，超时给得较宽。
# 注意 2：nvidia-smi 会 fork，输出顺序不保证；因此两段各自放进独立的
#         命令替换里捕获，并给每行加前缀（A/T），本地按前缀归类，不依赖顺序。
NV_APPS_CMD = (
    "timeout 25 nvidia-smi --query-compute-apps=pid,gpu_uuid,used_memory "
    "--format=csv,noheader,nounits 2>/dev/null"
)
NV_GPU_CMD = (
    "timeout 35 nvidia-smi --query-gpu=index,uuid,name,utilization.gpu,memory.used,memory.total "
    "--format=csv,noheader,nounits 2>/dev/null"
)

MD_PROC_AWK = r"""awk '{
  cmd=substr($0, index($0, $7))
  low=tolower(cmd)
  if (low ~ /(gmx|gmx_mpi|mdrun|pmemd|sander|namd2|cpmd|lmp|openmm|cp2k|amber|melting|plumed|automm)/) print $1
}'"""

# 单个文件摘要（{F} 为引用后的路径，{PID}/{DISP} 为归属进程与展示路径）
_FILE_SNIPPET = r"""
  if [ -f {F} ]; then
    mark FILE {PID} {F} {DISP}
    mark HDR {F} "$(wc -l < {F} 2>/dev/null)" "$(stat -c %s {F} 2>/dev/null)"
    mark HEAD {F} "$(head -n @@HEADN@@ {F} 2>/dev/null | tr '\n' '\001')"
    mark STEP {F} "$(grep -a -E '^[^A-Za-z0-9]{0,8}Step[[:space:]]+Time| NSTEP = ' {F} 2>/dev/null | tail -n 1)"
    mark CHK {F} "$(grep -a -E 'Writing checkpoint, step [0-9]+ at' {F} 2>/dev/null | tail -n 3 | tr '\n' '\001')"
    mark TAIL {F} "$(tail -n @@TAILN@@ {F} 2>/dev/null | tr '\n' '\001')"
  fi
"""

_BODY = r"""
set +e
export LC_ALL=C
CU=$(id -un)
mark() { local k="$1"; shift; local a; printf '%s' "$k"; for a in "$@"; do printf '\t%s' "$a"; done; printf '\n'; }

SEEN=$(mktemp 2>/dev/null || echo "/tmp/.mdwatch.$$")
: > "$SEEN"

# ---------- 1. 当前用户进程 ----------
# -ww 是关键：非 tty 下 ps 默认会截断 args 列
PSOUT=$(ps -ww -u "$CU" -o pid=,ppid=,pcpu=,pmem=,etime=,stat=,args= 2>/dev/null)
printf '%s\n' "$PSOUT" | while IFS= read -r line; do
  [ -z "$line" ] && continue
  pid=$(printf '%s' "$line" | awk '{print $1}')
  case "$pid" in ''|*[!0-9]*) continue ;; esac
  [ "$pid" = "$$" ] && continue
  mark P "$line"
done

# ---------- 1b. 主机 CPU / 内存汇总（top 单次快照） ----------
TOPSNAP=$(timeout 5 top -b -n1 -d0.2 2>/dev/null)
mark TOP "$(printf '%s\n' "$TOPSNAP" | awk '/^%Cpu|^Cpu\(s\)/ {print; exit}')"
# 不同发行版 top 的内存行单位不同（KiB Mem / MiB Mem / Mem:），全部兼容
mark MEM "$(printf '%s\n' "$TOPSNAP" | awk '/^(KiB|MiB|GiB) Mem|^Mem:/ {print; exit}')"

# ---------- 2. GPU ----------
@@GPU_BLOCK@@

# ---------- 2b. 容器归属 ----------
# 两种识别逻辑并行，都基于一次批量 docker inspect：
#   A. cgroup scope：进程 /proc/<pid>/cgroup 里含 docker-<id>，且属主是当前用户。
#      适用于容器未加 --user、容器内 UID 直接映射到宿主的节点（如 210）。
#   B. 容器归属 + 挂载路径：容器挂载源落在当前用户家目录下。
#      适用于容器内以 --user 运行、宿主上只能看到 root 进程的节点（如 104，
#      且 fs.protected_* 让非 root 读不到别人的 /proc/<pid>/cwd）。
# 两条路统一输出 C 记录，本地归并。
if command -v docker >/dev/null 2>&1; then
  CUHOME=$(cd ~ 2>/dev/null && pwd)
  CUNAME=$(id -un)
  # 归属判定不能只看 $HOME：104 上数据在 /data2/zyt、/data/zyt，HOME 却是 /home/zyt。
  # 规则：挂载源是 $HOME 之下，或路径中含当前用户名段且可写。
  # 宿主进程 -> 容器：先建 pid->scope 映射，避免每容器扫一遍全部进程
  PIDS=$(printf '%s\n' "$PSOUT" | awk '{print $1}' | tr '\n' ' ')
  for pid in $PIDS; do
    sc=$(grep -o 'docker-[a-f0-9]\{12\}' "/proc/$pid/cgroup" 2>/dev/null | head -n 1)
    [ -n "$sc" ] && mark PSC "$pid" "${sc#docker-}"
  done
  DIM=$(mktemp 2>/dev/null || echo "/tmp/.mdwatch.dim.$$")
  CINF=$(mktemp 2>/dev/null || echo "/tmp/.mdwatch.cinf.$$")
  timeout 15 docker inspect \
      --format '{{.Id}}|{{.Name}}|{{.State.Status}}|{{range .Mounts}}{{.Source}}=>{{.Destination}};{{end}}' \
      $(timeout 10 docker ps -q 2>/dev/null) > "$DIM" 2>/dev/null
  # 只保留 running 的容器
  grep -a '|running|' "$DIM" 2>/dev/null | while IFS='|' read -r cid cname cstat cmounts; do
    [ -n "$cid" ] || continue
    cname=${cname#/}
    short=${cid:0:12}
    mark CINFO "$short" "$cname" "$cid" "$cmounts"
    printf '%s|%s|%s\n' "$short" "$cname" "$cmounts" >> "$CINF"
  done
  rm -f "$DIM" 2>/dev/null
  CINFO_LIST="$CINF"
fi

# ---------- 2c. 容器内探测（路径 B：容器归属 + 挂载路径） ----------
# 只探「挂载源落在当前用户家目录下」的容器：docker exec 进去找 MD 引擎进程与工作目录。
# 这是 104 这类节点的唯一可行方式——宿主上那些进程属主是 root，cwd 也读不到。
if command -v docker >/dev/null 2>&1 && [ -s "$CINFO_LIST" ]; then
  CSTORED=$(mktemp 2>/dev/null || echo "/tmp/.mdwatch.cst.$$")
  while IFS='|' read -r short cname cmounts; do
    # 归属判定：任一挂载源属于当前用户（路径含用户名段 且 可写，或是 $HOME 之下）
    owned=0
    printf '%s' "$cmounts" | tr ';' '\n' | while IFS= read -r m; do
      src=${m%%=>*}
      [ "$src" = "$m" ] && continue
      case "$src" in
        "$CUHOME"|"$CUHOME"/*) echo 1; break ;;
      esac
      # 路径中含用户名作为独立一段，且可写
      case "/$src/" in
        */"$CUNAME"/*) [ -w "$src" ] && { echo 1; break; } ;;
      esac
    done > "$CSTORED"
    owned=$(head -n 1 "$CSTORED" 2>/dev/null)
    [ "$owned" = "1" ] || continue
    # 容器内找 MD 引擎进程：docker top 直接给宿主 pid（并能关联 nvidia-smi），
    # 拿不到时退化为 docker exec pgrep。
    CTOP=$(timeout 10 docker top "$short" -eo pid,pcpu,args 2>/dev/null | tail -n +2)
    if [ -n "$CTOP" ]; then
      printf '%s\n' "$CTOP" | grep -a -E 'gmx|mdrun|pmemd|sander|namd2|cpmd|lmp|openmm|cp2k' \
        | grep -a -v -E 'OCI runtime|docker top' | head -n @@MAXCPROC@@ | while IFS= read -r cline; do
        hpid=$(printf '%s' "$cline" | awk '{print $1}')
        case "$hpid" in ''|*[!0-9]*) continue ;; esac
        mark CT "$short" "$cname" "$hpid" "$cline"
      done
    fi
    # 容器内 pid（用于展示与日志定位）：docker exec pgrep
    CIN=$(timeout 10 docker exec "$short" sh -lc \
        'pgrep -af "gmx|mdrun|pmemd|sander|namd2|cpmd|lmp|openmm|cp2k" 2>/dev/null || ps -eo pid=,args= 2>/dev/null' \
        2>/dev/null | grep -a -v -E 'pgrep|ps -eo|sh -lc|OCI runtime' | head -n @@MAXCPROC@@)
    [ -n "$CIN" ] || continue
    printf '%s\n' "$CIN" | while IFS= read -r cline; do
      cpid=$(printf '%s' "$cline" | awk '{print $1}')
      case "$cpid" in ''|*[!0-9]*) continue ;; esac
      mark CP "$short" "$cname" "$cpid" "$cline" mount
    done
    # 工作目录：容器首进程的 cwd（容器内 /proc/1/cwd 常不可读，退化为挂载到 /root 或 /work 的目录）
    CWDIN=$(timeout 10 docker exec "$short" sh -lc \
        'p=$(pgrep -f "gmx|mdrun|pmemd|sander" 2>/dev/null | head -n 1); \
         [ -n "$p" ] && readlink /proc/$p/cwd 2>/dev/null || true' 2>/dev/null | head -n 1)
    [ -n "$CWDIN" ] || CWDIN=""
    if [ -z "$CWDIN" ]; then
      case "$cmounts" in
        *"=>/root"*) CWDIN=/root ;;
        *"=>/workdir"*) CWDIN=/workdir ;;
        *"=>/work"*) CWDIN=/work ;;
      esac
    fi
    [ -n "$CWDIN" ] || continue
    case "$CWDIN" in *"OCI runtime"*) continue ;; esac
    mark CCWD "$short" "$cname" "$CWDIN" "$cmounts"
    # 目录清单
    mark CDIR "$short" "$cname" "$CWDIN" "$(timeout 10 docker exec "$short" sh -lc \
        "ls -1t $CWDIN 2>/dev/null | head -n @@MAXLS@@ | tr '\n' '|'" 2>/dev/null)"
    # 容器内日志候选 + 摘要：*.log / *.out / *.stdout / mdinfo（浅层）
    # 每个文件一次 docker exec 太慢（104 上单次约 0.3s），改为一次 exec 输出所有文件摘要。
    timeout 20 docker exec "$short" sh -lc '
      cd '"$CWDIN"' 2>/dev/null || exit 0
      for f in $(find . -maxdepth @@DEPTH@@ -type f \( -name "*.log" -o -name "*.out" -o -name "*.stdout" -o -name "mdinfo" \) 2>/dev/null | head -n @@MAXFILES@@); do
        p=$f
        case $p in ./*) p=${p#./} ;; esac
        printf "CFILE\t%s\t%s\n" "'"$short"'" "$p"
        printf "CHDR\t%s\t%s\t%s\t%s\n" "'"$short"'" "$p" "$(wc -l < "$f" 2>/dev/null)" "$(stat -c %s "$f" 2>/dev/null)"
        printf "CSTEP\t%s\t%s\t%s\n" "'"$short"'" "$p" "$(grep -a -E "^[^A-Za-z0-9]{0,8}Step[[:space:]]+Time| NSTEP = " "$f" 2>/dev/null | tail -n 1)"
        printf "CTALL\t%s\t%s\t%s\n" "'"$short"'" "$p" "$(tail -n @@TAILN@@ "$f" 2>/dev/null | tr "\n" "\001")"
        printf "CHEAD\t%s\t%s\t%s\n" "'"$short"'" "$p" "$(head -n @@HEADN@@ "$f" 2>/dev/null | tr "\n" "\001")"
      done' 2>/dev/null
  done < "$CINFO_LIST"
  rm -f "$CINFO_LIST" "$CSTORED" 2>/dev/null
fi

# ---------- 3. MD 类任务：工作目录 / 目录清单 / 输出重定向 ----------
printf '%s\n' "$PSOUT" | @@MD_AWK@@ | while read -r pid; do
  cwd=$(readlink "/proc/$pid/cwd" 2>/dev/null)
  [ -n "$cwd" ] || continue
  mark CWD "$pid" "$cwd"
  # 进程可能运行在容器 / chroot 中：优先走 /proc/$pid/root
  rroot="/proc/$pid/root"
  [ -d "$rroot$cwd" ] || rroot=""
  mark ROOT "$pid" "$rroot"
  if [ -d "$rroot$cwd" ]; then
    mark DIRLIST "$pid" "$cwd" "$(ls -1t "$rroot$cwd" 2>/dev/null \
        | head -n @@MAXLS@@ | tr '\n' '|')"
  fi
  add() { printf '%s\t%s\t%s\n' "$pid" "$1" "$2" >> "$SEEN"; }
  for fd in 1 2; do
    tgt=$(readlink "/proc/$pid/fd/$fd" 2>/dev/null)
    case "$tgt" in
      *.log|*.out|*.stdout) [ -f "$rroot$tgt" ] && add proc "$rroot$tgt" ;;
    esac
  done
  [ -d "$rroot$cwd" ] && find "$rroot$cwd" -maxdepth @@DEPTH@@ -type f \
      \( -name '*.log' -o -name '*.out' -o -name '*.stdout' \) \
      -mmin -@@RECENTMIN@@ 2>/dev/null \
      | head -n @@MAXFILES@@ | while read -r f; do
        printf '%s\t%s\t%s\n' "$pid" scan "$f" >> "$SEEN"
      done
  # GROMACS 的 mdinfo 每次能量输出都刷新，是最实时的进度来源
  for extra in mdinfo mdout; do
    [ -f "$rroot$cwd/$extra" ] && add scan "$rroot$cwd/$extra"
  done
done

# ---------- 4. 待摘要文件：本轮发现 + 上轮遗留 ----------
@@EXTRA_SEEN@@

# 关键字优先、去掉备份目录里的重复文件，最多摘要 @@MAXSNAP@@ 个
sort -u "$SEEN" 2>/dev/null | awk -F'\t' '
  $3 ~ /(^|\/)restart-backup/ { next }
  { print }
' | head -n @@MAXSNAP@@ | while IFS=$'\t' read -r pid src f; do
  [ -n "$f" ] || continue
  disp=${f#/proc/$pid/root}
  mark FOUND "$src" "$pid" "$disp"
@@FILES_SNIPPET@@
done
rm -f "$SEEN" 2>/dev/null
"""


def build_script(known_files: list[tuple[str, str]], *,
                 head_n: int = 400, tail_n: int = 100,
                 depth: int = 2, recent_min: int = 10080,
                 max_files: int = 40, max_ls: int = 25,
                 max_snapshot: int = 24, include_gpu: bool = False) -> str:
    """生成远端脚本（主采集：进程 / 目录 / 日志）。

    known_files: [(pid, path)]，上一轮看到的文件；本轮即使没被重新发现也会继续摘要
    （进程刚刚退出、日志还留着的情况）。
    include_gpu: 是否把 nvidia-smi 也塞进来。慢节点上 nvidia-smi 可能耗时数十秒，
    默认关闭，由 build_gpu_script() 单独采集。
    """
    # 把上轮文件写进 SEEN，作为本轮的候选
    extra = []
    for pid, path in known_files:
        extra.append(f"printf '%s\\t%s\\t%s\\n' {q(pid or '')} known {q(path)} >> \"$SEEN\"")
    snippet_tpl = (_FILE_SNIPPET
                   .replace("{F}", '"$f"')
                   .replace("{PID}", '"$pid"')
                   .replace("{DISP}", '"$disp"')
                   .replace("@@HEADN@@", str(head_n))
                   .replace("@@TAILN@@", str(tail_n)))

    body = _BODY
    gpu_block = ("# ---------- 2. GPU ----------\n"
                 "NVAPPS=$(@@NV_APPS_CMD@@)\n"
                 "NVGPU=$(@@NV_GPU_CMD@@)\n"
                 "printf '%s\\n' \"$NVAPPS\" | while IFS= read -r line; do\n"
                 "  [ -n \"$line\" ] && mark NV \"GV-img:$line\"\n"
                 "done\n"
                 "printf '%s\\n' \"$NVGPU\" | while IFS= read -r line; do\n"
                 "  [ -n \"$line\" ] && mark NV \"GV-gpu:$line\"\n"
                 "done\n")
    if include_gpu:
        gpu_block = (gpu_block.replace("@@NV_APPS_CMD@@", NV_APPS_CMD)
                     .replace("@@NV_GPU_CMD@@", NV_GPU_CMD))
        body = body.replace("@@GPU_BLOCK@@", gpu_block)
    else:
        body = body.replace("@@GPU_BLOCK@@", "")
    body = body.replace("@@MD_AWK@@", MD_PROC_AWK)
    body = body.replace("@@MAXLS@@", str(max_ls))
    body = body.replace("@@MAXCPROC@@", "8")
    body = body.replace("@@HEADN@@", str(head_n))
    body = body.replace("@@TAILN@@", str(tail_n))
    body = body.replace("@@DEPTH@@", str(depth))
    body = body.replace("@@RECENTMIN@@", str(recent_min))
    body = body.replace("@@MAXFILES@@", str(max_files))
    body = body.replace("@@MAXSNAP@@", str(max_snapshot))
    body = body.replace("@@EXTRA_SEEN@@", "\n".join(extra) if extra else ":")
    body = body.replace("@@FILES_SNIPPET@@", snippet_tpl)
    return "export MDWATCH_KV=1\n" + body


def build_gpu_script() -> str:
    """单独采集 GPU 状态（慢节点上耗时可长达 30s，因此独立成一次查询）。

    两段输出分别加 ``GV-img:`` / ``GV-gpu:`` 前缀，避免 nvidia-smi 的
    输出顺序不确定导致解析错乱。
    """
    return (
        "export LC_ALL=C\n"
        # 两次 nvidia-smi 并行跑：慢节点上单次就要十几秒，串行会翻倍
        "_t1=$(mktemp 2>/dev/null || echo /tmp/.mdw.gpu.$$.1)\n"
        "_t2=$(mktemp 2>/dev/null || echo /tmp/.mdw.gpu.$$.2)\n"
        f"( {NV_APPS_CMD} > \"$_t1\" 2>/dev/null ) &\n"
        f"( {NV_GPU_CMD} > \"$_t2\" 2>/dev/null ) &\n"
        "wait\n"
        "while IFS= read -r line; do "
        "printf 'NV\\tGV-img:%s\\n' \"$line\"; done < \"$_t1\"\n"
        "while IFS= read -r line; do "
        "printf 'NV\\tGV-gpu:%s\\n' \"$line\"; done < \"$_t2\"\n"
        "rm -f \"$_t1\" \"$_t2\" 2>/dev/null\n"
    )


def build_quick_probe() -> str:
    """快速探活：只取主机名 / 负载 / 核数。

    刻意**不**在探活里调 nvidia-smi —— 部分节点驱动慢，nvidia-smi 单次要 15s，
    会把探活拖到十几秒。GPU 由 build_gpu_script() 异步单独采集。
    """
    return (
        "printf 'HOST\\t%s\\n' \"$(hostname 2>/dev/null)\"\n"
        "printf 'LOAD\\t%s\\n' \"$(cut -d' ' -f1-3 /proc/loadavg 2>/dev/null)\"\n"
        "printf 'NCORES\\t%s\\n' \"$(nproc 2>/dev/null || getconf _NPROCESSORS_ONLN 2>/dev/null)\"\n"
        "printf 'NCORES2\\t%s\\n' \"$(grep -c ^processor /proc/cpuinfo 2>/dev/null)\"\n"
        "printf 'WHOAMI\\t%s\\n' \"$(id -un)\"\n"
    )


def build_kill_cmd(pid: str, sig: str = "TERM") -> str:
    sig = "".join(ch for ch in sig.upper() if ch.isalnum()) or "TERM"
    pid = "".join(ch for ch in pid if ch.isdigit())
    return f"kill -{sig} -- {pid} 2>/dev/null; echo \"KILLRC=$?\""


def build_listdir_cmd(path: str) -> str:
    """列出目录；若路径只在容器命名空间里可见，自动改走 /proc/<pid>/root。"""
    p = q(path)
    return (
        "export LC_ALL=C; "
        f"if [ -d {p} ]; then ls -lAh --time-style=long-iso {p} 2>&1 | head -n 300; else "
        f" found=''; "
        f" for pid in $(ps -ww -u \"$(id -un)\" -o pid= 2>/dev/null); do "
        f"   if [ -d \"/proc/$pid/root{path}\" ]; then "
        f"     found=\"/proc/$pid/root{path}\"; break; fi; done; "
        f" if [ -n \"$found\" ]; then "
        f"   echo \"[容器路径 → $found]\"; "
        f"   ls -lAh --time-style=long-iso \"$found\" 2>&1 | head -n 300; "
        f" else echo '目录不存在（登录 shell 与容器命名空间中都未找到）'; fi; fi"
    )


def parse_kv(text: str) -> dict[str, list[list[str]]]:
    """把远端输出按 KEY 分组（顺序保留）。

    记录以换行分隔；HEAD/TAIL 内容里的换行已被远端替换为 \\x01，故按行切分安全。
    """
    out: dict[str, list[list[str]]] = {}
    for line in text.replace("\r", "").splitlines():
        if not line:
            continue
        parts = line.split("\t")
        out.setdefault(parts[0], []).append(parts[1:])
    return out