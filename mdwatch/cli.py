"""命令行入口。"""

from __future__ import annotations

import argparse
import json
import sys
from typing import Optional

from . import __version__
from .monitor import Monitor
from .ssh import ChannelPool, SshConfig
from .watch import snapshot_json, watch

VERSION = __version__

EPILOG = """\
示例:
  mdwatch                          # 监控 ~/.ssh/config 里所有主机，5 秒刷新
  mdwatch -H 210 -H 117            # 只监控指定主机
  mdwatch -i 2                     # 2 秒刷新
  mdwatch --once                   # 采一次就退出（适合 cron / 管道）
  mdwatch --json                   # 单次采集并输出 JSON
  mdwatch --ls 210:/path/to/md     # 列远程目录
  mdwatch --kill 210:12345         # 给远程进程发 SIGTERM

运行中快捷键: q 退出 / r 立即刷新 / + - 调整间隔 / h 帮助
"""


def _split_alias_host(value: str) -> tuple[str, str]:
    if ":" in value:
        a, b = value.split(":", 1)
        return a.strip(), b.strip()
    return value, ""


def build_parser() -> argparse.ArgumentParser:
    p = argparse.ArgumentParser(
        prog="mdwatch",
        description="通过 SSH 持续监视远程 MD 任务的运行状态与模拟进度",
        epilog=EPILOG,
        formatter_class=argparse.RawDescriptionHelpFormatter,
    )
    p.add_argument("hosts_positional", nargs="*", metavar="HOST",
                   help="主机别名（可不写 -H）")
    p.add_argument("-H", "--host", action="append", default=[], metavar="ALIAS",
                   help="只监控指定主机（可重复）；留空表示全部")
    p.add_argument("-i", "--interval", type=float, default=5.0, metavar="SEC",
                   help="刷新间隔秒数（默认 5，可运行时用 + - 调整）")
    p.add_argument("--once", action="store_true", help="只采集一次并打印")
    p.add_argument("--json", action="store_true", help="输出 JSON（隐含 --once）")
    p.add_argument("--list-hosts", action="store_true", help="列出 ~/.ssh/config 中的主机")
    p.add_argument("-p", "--pattern", default="md|step7|production", metavar="PAT",
                   help="日志文件名关键字，用 | 分隔（默认 md|step7|production）")
    p.add_argument("--depth", type=int, default=2, metavar="N",
                   help="在工作目录下扫描日志的深度（默认 2）")
    p.add_argument("--connect-timeout", type=float, default=8.0, metavar="SEC",
                   help="SSH 连接超时（默认 8）")
    p.add_argument("--timeout", type=float, default=30.0, metavar="SEC",
                   help="单次采集命令超时（默认 30）")
    p.add_argument("--channels", type=int, default=2, metavar="N",
                   help="每台主机保持的连接数（默认 2）")
    p.add_argument("--config", metavar="FILE",
                   help="ssh config 路径（默认 ~/.ssh/config）")
    p.add_argument("--ls", metavar="ALIAS:PATH", help="列出远程目录后退出")
    p.add_argument("--kill", metavar="ALIAS:PID", help="终止远程进程后退出")
    p.add_argument("--signal", default="TERM", help="配合 --kill 的信号（默认 TERM）")
    p.add_argument("--no-probe", action="store_true",
                   help="跳过 TCP 端口探活，直接 SSH（端口不通时会白等一次超时）")
    p.add_argument("-q", "--quiet", action="store_true", help="只输出任务行，不画框")
    p.add_argument("-V", "--version", action="version", version=f"mdwatch {VERSION}")
    return p


def main(argv: Optional[list[str]] = None) -> int:
    args = build_parser().parse_args(argv)

    cfg = SshConfig(args.config)
    hosts = cfg.resolve()
    if not hosts:
        print(f"在 {cfg.path} 中没有找到任何 Host 配置", file=sys.stderr)
        return 2

    if args.list_hosts:
        for h in hosts:
            print(f"{h.alias:<16} {h.dest:<28} "
                  f"{'key: ' + ','.join(_short(i) for i in h.identity_files[:1]) if h.identity_files else 'no key'}")
        return 0

    wanted = args.host or args.hosts_positional
    if wanted:
        by_alias = {h.alias: h for h in hosts}
        picked = []
        for w in wanted:
            if w in by_alias:
                picked.append(by_alias[w])
            else:
                # 允许用 IP / 主机名模糊匹配
                match = [h for h in hosts
                         if w in (h.hostname or "") or w in h.alias]
                if match:
                    picked.append(match[0])
                else:
                    print(f"警告: 未在 ssh config 中找到主机 '{w}'，已忽略", file=sys.stderr)
        hosts = picked or hosts

    pool = ChannelPool(hosts, per_host=max(1, args.channels),
                       connect_timeout=args.connect_timeout,
                       extra_opts=[])
    mon = Monitor(pool, keyword_pattern=args.pattern, timeout=args.timeout,
                  depth=args.depth)
    order = [h.alias for h in hosts]

    try:
        if args.ls:
            alias, path = _split_alias_host(args.ls)
            print(mon.list_dir(alias, path or "."))
            return 0
        if args.kill:
            alias, pid = _split_alias_host(args.kill)
            print(mon.kill(alias, pid, args.signal))
            return 0

        dead: set[str] = set()
        if not args.no_probe:
            reachable = mon.port_probe_all(order, timeout=1.2)
            dead = {a for a, ok in reachable.items() if not ok}
            if dead:
                print(f"提示: {', '.join(sorted(dead))} 端口不可达，本轮跳过 SSH",
                      file=sys.stderr)
        mon.probe_all(order, skip=dead)

        interactive = not args.once and sys.stdout.isatty()
        # 单次 / JSON / 紧凑输出下同步采集 GPU；持续模式下异步，界面不阻塞
        mon.block_on_gpu = args.once or not sys.stdout.isatty()
        if args.json:
            mon.fetch_all(order)
            print(json.dumps(snapshot_json(mon, order), indent=2, ensure_ascii=False))
            return 0
        if args.quiet:
            return _quiet_once(mon, order)

        watch(mon, interval=args.interval, once=args.once, order=order,
              interactive=interactive)
        return 0
    except KeyboardInterrupt:
        return 130
    finally:
        mon.close()


def _short(path: str) -> str:
    import os
    return os.path.basename(path)


def _quiet_once(mon: Monitor, order: list[str]) -> int:
    """一行一个任务的紧凑输出，便于 grep / watch 命令叠加使用。"""
    mon.block_on_gpu = False
    mon.fetch_all(order)
    rc = 0
    for alias in order:
        snap = mon.states[alias].last
        if snap is None:
            continue
        if not snap.ok:
            print(f"{alias}\tERROR\t{snap.error}")
            rc = 1
            continue
        md = [t for t in snap.tasks if t.logs or t.proc.is_md]
        if not md:
            print(f"{alias}\tidle\t{len(snap.procs)} procs")
            continue
        for t in md:
            pr = t.progress
            pct = f"{pr.percent:.2f}%" if pr and pr.percent is not None else "-"
            dur = f"{pr.time_human()}/{pr.total_human()}" if pr and pr.ok else "-"
            gpu = ",".join(t.proc.gpus) or "-"
            pid = t.proc.display_pid
            name = t.proc.container or ""
            tail = t.best_log.display if t.best_log else "-"
            if name:
                tail = f"{name}:{tail}"
            print(f"{alias}\t{pid}\t{gpu}\t{t.proc.cpu:.0f}%\t"
                  f"{pct}\t{dur}\t{tail}")
    return rc


if __name__ == "__main__":
    sys.exit(main())