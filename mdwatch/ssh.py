"""读取 ~/.ssh/config 并管理到各服务器的常驻 SSH 连接。

设计要点
--------
* 完全不依赖 paramiko，直接调用系统自带的 ``ssh``（已知最稳的认证方式）。
* 每个 (主机, batch 序号) 组合一条常驻连接。由于 OpenSSH 的
  ``ControlMaster`` 在 Windows / 部分受限环境下不稳定，这里用
  「多条独立连接 + 长驻 stdin 喂命令」的方式实现并发：
  每连接执行 ``bash -s`` 并从 stdin 逐行(以 \\x00 结束)喂入命令，
  结果以固定分隔符输出，因此可以在同一连接上并发取得不同批次的结果。
* 使用 ``-o BatchMode=yes``：不会卡在密码 / yes 确认上，密钥不可用时
  直接报错，方便主循环把错误渲染出来而不是挂死。
"""

from __future__ import annotations

import os
import re
import base64
import shlex
import shutil
import socket
import subprocess
import threading
import time
from dataclasses import dataclass, field
from pathlib import Path
from typing import Optional

# ---------------------------------------------------------------------------
# ~/.ssh/config 解析
# ---------------------------------------------------------------------------

# ssh_config 中常见的“列表型”关键字：同一 Host 块里出现多次需要累积
_LIST_KEYWORDS = {
    "identityfile", "certificatefile", "localforward", "remoteforward",
    "dynamicforward", "sendenv", "setenv",
}


@dataclass
class HostEntry:
    alias: str
    hostname: str = ""
    user: str = ""
    port: int = 22
    identity_files: list[str] = field(default_factory=list)
    proxy_jump: str = ""
    proxy_command: str = ""
    # 原始配置文本（含 Host * 等通配块）
    extra_options: dict[str, str] = field(default_factory=dict)
    # 这份 Host 来自哪个 ssh_config；非 ~/.ssh/config 时需用 ssh -F 显式指定
    source_config: str = ""

    @property
    def target(self) -> str:
        return f"{self.user}@{self.alias}" if self.user else self.alias

    @property
    def dest(self) -> str:
        """展示用：user@hostname:port"""
        host = self.hostname or self.alias
        s = f"{self.user}@{host}" if self.user else host
        if self.port and self.port != 22:
            s += f":{self.port}"
        return s


def _expand(path: str) -> str:
    return os.path.expanduser(os.path.expandvars(path))


def _strip_comment(line: str) -> str:
    # ssh_config 的注释只在行首或以空白分隔的 '#' 之后；这里简单处理即可
    m = re.search(r"(^|\s)#", line)
    if m:
        line = line[: m.start()]
    return line.strip()


def _split_kv(line: str) -> tuple[str, str]:
    # ssh_config 支持 "Key value" 与 "Key=value" 两种写法
    m = re.match(r"^([A-Za-z][A-Za-z0-9]*)\s*(?:=|\s)\s*(.*)$", line)
    if not m:
        return "", ""
    return m.group(1).lower(), m.group(2).strip()


class SshConfig:
    """极简 ssh_config 解析器（只取我们关心的字段）。"""

    def __init__(self, path: Optional[str] = None):
        self.path = Path(_expand(path or "~/.ssh/config"))
        self.hosts: list[HostEntry] = []
        self.defaults: dict[str, str] = {}  # 来自 Host * 的全局默认
        self.local_user = os.environ.get("USER") or os.environ.get("LOGNAME") or ""
        if self.path.exists():
            self._parse(self.path.read_text(encoding="utf-8", errors="replace"))

    # -- 解析 ---------------------------------------------------------------
    def _parse(self, text: str) -> None:
        current: list[HostEntry] = []
        pending_global = False
        for raw in text.splitlines():
            line = _strip_comment(raw)
            if not line:
                continue
            key, value = _split_kv(line)
            if not key:
                continue
            if key == "host":
                current = []
                pending_global = False
                for pat in value.split():
                    if pat in ("*", "?"):
                        pending_global = True
                        continue
                    if "*" in pat or "?" in pat or pat.startswith("!"):
                        continue  # 其余通配/否定模式忽略
                    current.append(HostEntry(alias=pat, hostname=pat))
                for e in current:
                    e.source_config = str(self.path)
                    self.hosts.append(e)
                continue
            if key == "match":
                current = []
                pending_global = False
                continue
            if pending_global:
                self.defaults[key] = value
                continue
            for e in current:
                self._apply(e, key, value)

    @staticmethod
    def _apply(e: HostEntry, key: str, value: str) -> None:
        if key == "hostname":
            e.hostname = value
        elif key == "user":
            e.user = value
        elif key == "port":
            try:
                e.port = int(value)
            except ValueError:
                pass
        elif key == "identityfile":
            e.identity_files.append(_expand(value))
        elif key == "proxyjump":
            e.proxy_jump = value
        elif key == "proxycommand":
            e.proxy_command = value
        elif key not in ("forwardx11", "forwardx11trusted", "forwardagent",
                         "identitiesonly", "serveraliveinterval",
                         "serveralivecountmax", "addkeystoagent",
                         "compression", "stricthostkeychecking"):
            e.extra_options[key] = value

    # -- 查询 ---------------------------------------------------------------
    def get(self, alias: str) -> Optional[HostEntry]:
        for e in self.hosts:
            if e.alias == alias:
                return e
        return None

    def resolve(self) -> list[HostEntry]:
        """补齐 user / port / 密钥后返回全部 Host；同一目标地址只保留一个别名。"""
        seen: dict[tuple, HostEntry] = {}
        alias_seen: set[str] = set()
        out: list[HostEntry] = []
        for e in self.hosts:
            if e.alias in alias_seen:
                continue
            if not e.user:
                e.user = os.environ.get("MDWATCH_REMOTE_USER") or self.local_user
            if not e.port:
                e.port = 22
            if not e.identity_files:
                for key in ("~/.ssh/id_ed25519", "~/.ssh/id_rsa", "~/.ssh/id_ecdsa"):
                    p = os.path.expanduser(key)
                    if os.path.exists(p):
                        e.identity_files.append(p)
                        break
            sig = (e.user, e.hostname or e.alias, e.port)
            if sig in seen:
                # 同一目标（例如 210 与 server210 指向同一台机器）只取首次出现的别名
                alias_seen.add(e.alias)
                continue
            seen[sig] = e
            alias_seen.add(e.alias)
            out.append(e)
        return out


# ---------------------------------------------------------------------------
# 常驻连接
# ---------------------------------------------------------------------------

_CTRL_TOKEN = "\x1e\x1eMDWATCH\x1e"

# 远端循环：脚本由 ssh 命令行参数传入（argv），stdin 专门用来喂命令。
#   stdin 协议：一行请求 id，紧跟一行 base64 编码的 bash 命令；
#   输出以帧头/帧尾包裹。用 base64 是为了让多行脚本不会污染协议。
_LOOP_SCRIPT = r'''
exec 2>&1
while IFS= read -r id && IFS= read -r b64; do
  printf '\036\036MDWATCH\036%s\036\036\n' "$id"
  eval "$(printf '%s' "$b64" | base64 -d 2>/dev/null)"
  printf '\n\036\036MDWATCH_END\036\036\n'
done
'''


@dataclass
class ChanResult:
    ok: bool
    out: str
    err: str = ""
    started: float = 0.0
    elapsed: float = 0.0


class Channel:
    """一条到某主机的常驻 bash -s 连接。"""

    def __init__(self, host: HostEntry, ssh_bin: str, connect_timeout: float,
                 connect_wait: float, extra_opts: list[str], tag: str = ""):
        self.host = host
        self.tag = tag or host.alias
        self.ssh_bin = ssh_bin
        self.connect_timeout = connect_timeout
        self.connect_wait = connect_wait
        self.extra_opts = extra_opts
        self.lock = threading.RLock()
        self._runlock = threading.Lock()
        self.proc: Optional[subprocess.Popen] = None
        self.error: str = ""
        self.connected_at: float = 0.0
        self._busy = False
        self._rbuf = b""     # 跨调用保留的接收缓冲（不丢弃任何字节）

    # -- 生命周期 -----------------------------------------------------------
    def _argv(self) -> list[str]:
        h = self.host
        argv = [
            self.ssh_bin,
            "-T", "-o", "BatchMode=yes",
            "-o", f"ConnectTimeout={int(self.connect_timeout)}",
            "-o", "ServerAliveInterval=15",
            "-o", "ServerAliveCountMax=4",
            "-o", "LogLevel=ERROR",
        ]
        if h.source_config and h.source_config != os.path.expanduser("~/.ssh/config"):
            argv += ["-F", h.source_config]
        if h.port:
            argv += ["-p", str(h.port)]
        for ident in h.identity_files[:3]:
            if os.path.exists(ident) and not re.match(r"^[A-Za-z]:[\\/]", ident):
                argv += ["-i", ident]
        argv += self.extra_opts
        # 循环脚本作为远端命令参数传入（不能用 bash -s：那样 stdin 会被当成脚本）
        argv += [h.alias, _LOOP_SCRIPT]
        return argv

    def start(self) -> bool:
        with self.lock:
            if self.proc and self.proc.poll() is None:
                return True
            self.error = ""
            try:
                self.proc = subprocess.Popen(
                    self._argv(),
                    stdin=subprocess.PIPE,
                    stdout=subprocess.PIPE,
                    stderr=subprocess.STDOUT,
                    bufsize=0,
                )
            except OSError as exc:
                self.error = str(exc)
                self.proc = None
                return False
            self.connected_at = time.monotonic()
            # 握手：让远端 echo 一个 ok，确认远端 shell 已就绪并读到控制权。
            try:
                self.proc.stdin.write(b"0\n" + base64.b64encode(b"echo __MDWATCH_READY__") + b"\n")
                self.proc.stdin.flush()
                self._drain_handshake(deadline=self.connected_at + self.connect_wait)
            except (BrokenPipeError, OSError) as exc:
                self.error = str(exc)
                self.stop()
                return False
            return True

    def _read_until(self, header: bytes, end: bytes, deadline: float,
                    timeout_msg: str) -> Optional[bytes]:
        """在自己的接收缓冲上扫描帧；超时/断开返回 None 并通过 self.error 说明。"""
        assert self.proc is not None and self.proc.stdout is not None
        fd = self.proc.stdout.fileno()
        import select
        while True:
            # 先看缓冲里是否已有完整帧
            hpos = self._rbuf.find(header)
            if hpos >= 0:
                body_start = hpos + len(header)
                epos = self._rbuf.find(end, body_start)
                if epos >= 0:
                    body = self._rbuf[body_start:epos]
                    self._rbuf = self._rbuf[epos + len(end):]
                    return body
            remained = deadline - time.monotonic()
            if remained <= 0:
                self.error = timeout_msg
                return None
            r, _, _ = select.select([fd], [], [], min(remained, 0.5))
            if not r:
                if self.proc.poll() is not None:
                    self.error = "ssh 连接已关闭"
                    return None
                continue
            try:
                chunk = os.read(fd, 65536)
            except OSError as exc:
                self.error = f"读取失败: {exc}"
                return None
            if not chunk:
                self.error = "ssh 连接已关闭"
                return None
            self._rbuf += chunk
            if len(self._rbuf) > 8_000_000:      # 防御：异常大的垃圾数据
                self._rbuf = self._rbuf[-8192:]

    def _drain_handshake(self, deadline: float) -> bool:
        """读取握手帧（id=0），丢弃内容；失败返回 False。"""
        header = f"{_CTRL_TOKEN}0\x1e\x1e".encode()
        end = b"\n\x1e\x1eMDWATCH_END\x1e\x1e\n"
        return self._read_until(header, end, deadline, "握手超时（远端可能未就绪）") is not None

    def alive(self) -> bool:
        return bool(self.proc and self.proc.poll() is None)

    def _claim(self) -> bool:
        with self._runlock:
            if self._busy:
                return False
            self._busy = True
            return True

    def release(self) -> None:
        self._busy = False

    def stop(self) -> None:
        with self.lock:
            p, self.proc = self.proc, None
        if p and p.poll() is None:
            try:
                p.stdin.close()  # type: ignore[union-attr]
            except Exception:
                pass
            try:
                p.terminate()
            except Exception:
                pass
            try:
                p.wait(timeout=2)
            except Exception:
                try:
                    p.kill()
                except Exception:
                    pass

    # -- 执行 ---------------------------------------------------------------
    def run(self, cmd: str, timeout: float, req_id: int | str) -> ChanResult:
        with self._runlock:
            return self._run(cmd, timeout, req_id)

    def _run(self, cmd: str, timeout: float, req_id: int | str) -> ChanResult:
        t0 = time.monotonic()
        if not self.alive() and not self.start():
            return ChanResult(False, "", self.error or "ssh 启动失败", t0, 0.0)
        assert self.proc is not None and self.proc.stdin and self.proc.stdout
        rid = str(req_id)
        try:
            self.proc.stdin.write(str(rid).encode() + b"\n"
                                 + base64.b64encode(cmd.encode()) + b"\n")
            self.proc.stdin.flush()
        except (BrokenPipeError, OSError) as exc:
            self.stop()
            return ChanResult(False, "", f"连接已断开: {exc}", t0, 0.0)

        header = f"{_CTRL_TOKEN}{rid}\x1e\x1e".encode()
        end = b"\n\x1e\x1eMDWATCH_END\x1e\x1e\n"
        body = self._read_until(header, end, t0 + timeout,
                                f"命令超时 (>{timeout:.0f}s)")
        elapsed = time.monotonic() - t0
        if body is None:
            err = self.error
            self.stop()      # 超时/断连后连接已不可信，下一轮重建
            return ChanResult(False, "", err, t0, elapsed)

        text = body.decode("utf-8", errors="replace")
        if self.proc is not None and self.proc.poll() is not None:
            code = self.proc.returncode
            self.stop()
            msg = "\n".join(text.strip().splitlines()[-6:]) or f"ssh 退出 (code={code})"
            return ChanResult(False, text, "退出: " + msg, t0, elapsed)
        return ChanResult(True, text, "", t0, elapsed)


class ChannelPool:
    """为每台主机维护 N 条连接的池子；查询时挑空闲的一条。"""

    def __init__(self, hosts: list[HostEntry], per_host: int = 2,
                 connect_timeout: float = 8.0, connect_wait: float = 10.0,
                 extra_opts: Optional[list[str]] = None):
        ssh_bin = shutil.which("ssh")
        if not ssh_bin:
            raise RuntimeError("未找到 ssh 可执行文件，请先安装 OpenSSH 客户端")
        self.ssh_bin = ssh_bin
        self.extra_opts = extra_opts or []
        self.connect_timeout = connect_timeout
        self.connect_wait = connect_wait
        self.channels: dict[str, list[Channel]] = {
            h.alias: [Channel(h, ssh_bin, connect_timeout, connect_wait,
                              self.extra_opts, tag=f"{h.alias}#{i}")
                      for i in range(max(1, per_host))]
            for h in hosts
        }
        self.hosts = hosts
        self._rr: dict[str, int] = {}

    def pick(self, alias: str) -> Optional[Channel]:
        """取一条连接并**原子地**标记为忙，用完必须 release()。

        先全部忙时退回轮转选中的那条（Channel.run 内部有锁，会排队）。
        """
        return self._pick(alias, force=True)

    def pick_idle(self, alias: str) -> Optional[Channel]:
        """只取空闲连接；全忙返回 None（给不该抢主采集通道的后台任务用）。"""
        return self._pick(alias, force=False)

    def _pick(self, alias: str, force: bool) -> Optional[Channel]:
        chans = self.channels.get(alias)
        if not chans:
            return None
        n = len(chans)
        start = self._rr.get(alias, 0)
        self._rr[alias] = start + 1
        for i in range(n):
            c = chans[(start + i) % n]
            if c._claim():
                return c
        if not force:
            return None
        c = chans[start % n]
        c._busy = True
        return c

    def start_all(self, aliases: Optional[list[str]] = None) -> None:
        for alias, chans in self.channels.items():
            if aliases and alias not in aliases:
                continue
            for c in chans:
                c.start()

    def close(self) -> None:
        for chans in self.channels.values():
            for c in chans:
                c.stop()


# ---------------------------------------------------------------------------
# 连通性快检（端口探活，避免主循环被不可达主机拖慢）
# ---------------------------------------------------------------------------

def tcp_probe(host: HostEntry, timeout: float = 1.5) -> bool:
    target = host.hostname or host.alias
    try:
        with socket.create_connection((target, host.port or 22), timeout=timeout):
            return True
    except OSError:
        return False


def shell_quote(s: str) -> str:
    return shlex.quote(s)
