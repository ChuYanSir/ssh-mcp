"""SSH 连接池与命令执行。

设计约束：
- 工具调用参数里**永远**不出现 host / user / password / key，凭据只在服务端解析；
- paramiko 是同步库，所有网络动作都丢到 worker 线程里跑，避免堵住 MCP 事件循环；
- 一个别名一条长连接，自动重连，带 keepalive 与串行/限并发保护。
"""

from __future__ import annotations

import hashlib
import io
import posixpath
import re
import shlex
import socket
import threading
import time
import uuid
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, Callable

import anyio
import paramiko

from .config import Host, ServerConfig


@dataclass
class ExecResult:
    alias: str
    command: str
    exit_code: int
    stdout: str
    stderr: str
    duration_ms: int
    truncated: bool = False
    timed_out: bool = False
    host: str = ""
    cwd: str | None = None
    sudo: bool = False

    def to_dict(self) -> dict[str, Any]:
        d = {
            "alias": self.alias,
            "host": self.host,
            "command": self.command,
            "cwd": self.cwd,
            "sudo": self.sudo,
            "exit_code": self.exit_code,
            "ok": self.exit_code == 0 and not self.timed_out,
            "timed_out": self.timed_out,
            "truncated": self.truncated,
            "duration_ms": self.duration_ms,
            "stdout": self.stdout,
            "stderr": self.stderr,
        }
        return d


class SSHExecError(RuntimeError):
    """连接 / 通道层面的错误（不是远端命令非零退出）。"""


class ShellError(RuntimeError):
    """交互式 shell 会话层面的错误。"""


class RetryableError(SSHExecError):
    """连接层面的失败（断了 / 半开 / 拿不到退出码）：重连一次通常就好了。"""


_ANSI_RE = re.compile(
    r"\x1b\[[0-9;?]*[ -/]*[@-~]"      # CSI
    r"|\x1b\][^\x07\x1b]*(?:\x07|\x1b\\)"  # OSC
    r"|\x1b[()][0-9A-Za-z]"           # 字符集切换 ESC ( B
    r"|\x1b[@-Z\\-_]"                 # 其它单字符转义
)
_CTRL_RE = re.compile(r"[\x00-\x08\x0b\x0c\x0e-\x1f]")


def strip_ansi(text: str) -> str:
    """去掉 ANSI 转义，只留可读文本（给不支持颜色的调用方 / 桌面端界面用）。"""
    cleaned = _ANSI_RE.sub("", text)
    cleaned = cleaned.replace("\r\n", "\n").replace("\r", "\n")
    return _CTRL_RE.sub("", cleaned)


def load_inline_key(pem: str, passphrase: str | None = None, alias: str = "?") -> paramiko.PKey:
    """把配置里贴的私钥正文解析成 paramiko 的 PKey。

    paramiko 5.1 的 `PKey.from_private_key` 实际是坏的（内部 `cls(file_obj=...)` 会
    直接 TypeError），所以这里按 `paramiko.key_classes` 逐个试：RSA / Ed25519 / ECDSA。
    """
    last: Exception | None = None
    for cls in getattr(paramiko, "key_classes", (paramiko.RSAKey, paramiko.Ed25519Key, paramiko.ECDSAKey)):
        try:
            return cls.from_private_key(io.StringIO(pem), password=passphrase or None)
        except paramiko.PasswordRequiredException as exc:
            # 加密私钥没给口令 / 口令错：不用再试别的算法了
            last = exc
        except Exception as exc:  # noqa: BLE001 - 换下一个算法继续试
            last = exc
    raise SSHExecError(
        f"hosts.{alias}.auth.key_content 解析失败（{type(last).__name__}: {last}）；"
        "确认贴的是完整 PEM，且 key_passphrase 与私钥匹配"
    )


def _log_heal(message: str) -> None:
    """自愈动作落一行日志（失败也不影响业务）。"""
    try:
        path = Path.home() / ".ssh-mcp" / "logs" / "heal.log"
        path.parent.mkdir(parents=True, exist_ok=True)
        with path.open("a", encoding="utf-8") as fh:
            fh.write(f"[{time.strftime('%Y-%m-%d %H:%M:%S')}] {message}\n")
    except OSError:
        pass


def auth_failure_message(host: Host, pkey: paramiko.PKey | None = None) -> str:
    """认证被拒时给出能直接照做的提示，而不是干巴巴一句 Authentication failed。"""
    head = f"连接 {host.alias} ({host.host}:{host.port}) 认证失败"
    method = host.auth.method
    if method == "key":
        if pkey is not None:
            detail = (
                f"\n  这把私钥对应的公钥指纹：{pkey.fingerprint}"
                f"\n  公钥内容：{pkey.get_name()} {pkey.get_base64()}"
                f"\n  把它追加到 {host.user}@{host.host} 的 ~/.ssh/authorized_keys，"
                "并确认该文件 600、~/.ssh 700"
            )
        else:
            detail = (
                f"\n  确认 {host.user}@{host.host} 的 ~/.ssh/authorized_keys 里有这把私钥对应的公钥"
                "（用 ssh-keygen -lf 对照指纹）"
            )
        hints = (
            detail
            + "\n  其它常见原因：用户名不对（key 属于别的账号）、sshd 的 PermitRootLogin no 或 "
            "AllowUsers 限制、私钥有口令但没配 key_passphrase"
            + f"\n  对照验证：ssh -i <私钥文件> {host.user}@{host.host}"
        )
    elif method == "password":
        hints = (
            f"\n  密码被拒：确认 hosts.{host.alias}.auth 的密码来源（*_env / *_file）指向正确口令"
            "\n  若 sshd 只允许公钥登录，password 方式本身就会被拒"
        )
    else:
        hints = "\n  agent 方式被拒：确认 ssh-agent 已启动且 ssh-add 过这把 key（ssh-add -l 能列出来）"
    return head + hints


PROBE_COMMANDS = {
    "posix": "uname -a 2>/dev/null || uname; id; hostname",
    "cmd": "ver & whoami & hostname",
    "powershell": "Write-Output ('PowerShell ' + $PSVersionTable.PSVersion.ToString()); whoami; hostname",
}


def probe_host(
    host: Host,
    *,
    timeout: float = 20.0,
    check_sudo: bool = True,
) -> dict[str, Any]:
    """**不经过连接池**地试一次：能不能登录、是什么系统、sudo 密码对不对。

    桌面端「新增/编辑主机 → 测试连接」用它：可以用表单里尚未保存的凭据，
    测完就断开，既不污染连接池，也不写任何配置。
    """
    started = time.perf_counter()
    result: dict[str, Any] = {
        "alias": host.alias,
        "target": f"{host.host}:{host.port}",
        "user": host.user,
        "auth": host.auth.method,
        "ok": False,
        "stage": "connect",
        "uname": "",
        "sudo_ok": None,
        "sudo_error": None,
        "error": None,
        "elapsed_ms": 0,
    }

    pool = SSHPool(_probe_config(host))
    client = None
    pkey = None
    try:
        # 先解析凭据：密码/私钥有问题时给出的错误比 paramiko 的更有用
        if host.auth.method == "password":
            host.auth.resolve_password()
        elif host.auth.method == "key":
            pem = host.auth.resolve_key_content()
            if pem:
                pkey = load_inline_key(pem, host.auth.resolve_passphrase(), host.alias)
            elif not host.auth.key_file:
                raise SSHExecError(
                    f"hosts.{host.alias}.auth 使用 key 方式，但 key_file / key_content 都没配"
                )
            elif not Path(host.auth.key_file).expanduser().is_file():
                raise SSHExecError(f"私钥文件不存在：{host.auth.key_file}")

        client, _jump = pool._connect_sync(host)
        result["stage"] = "auth_ok"

        cmd = PROBE_COMMANDS.get(host.shell_kind, PROBE_COMMANDS["posix"])
        code, out, err, _trunc, _to = pool._exec_sync(
            _Chan(client=client, host=host),
            cmd,
            timeout=timeout,
            max_bytes=65536,
            sudo_password=None,
            encoding=host.encoding,
        )
        text = (out or err).decode(host.encoding, errors="replace").strip()
        result["uname"] = text
        result["ok"] = True
        result["stage"] = "ready"
        result["exit_code"] = code

        if check_sudo and host.sudo is not None:
            result["stage"] = "sudo"
            try:
                pw = host.sudo.resolve_password()
            except Exception as exc:  # noqa: BLE001
                result["sudo_ok"] = False
                result["sudo_error"] = f"{type(exc).__name__}: {exc}"
            else:
                # 强制要密码（-k）才能验证密码本身对不对；NOPASSWD 时也会成功
                sudo_cmd = "sudo -S -k -p '' whoami"
                code2, out2, err2, _t2, _to2 = pool._exec_sync(
                    _Chan(client=client, host=host),
                    sudo_cmd,
                    timeout=timeout,
                    max_bytes=4096,
                    sudo_password=pw,
                    encoding=host.encoding,
                )
                ok_sudo = code2 == 0 and b"root" in (out2 or b"")
                result["sudo_ok"] = ok_sudo
                if not ok_sudo:
                    msg = (err2 or out2 or b"").decode(host.encoding, errors="replace").strip()
                    result["sudo_error"] = msg[:300] or f"exit {code2}"
        result["stage"] = "done"
    except SSHExecError as exc:
        # _connect_sync 已经把 AuthenticationException 换成带公钥提示的友好文案了
        cause = exc.__cause__
        if isinstance(cause, paramiko.AuthenticationException) or "认证失败" in str(exc):
            result["error"] = str(exc)
            result["stage"] = "auth"
        else:
            result["error"] = str(exc)
            result["stage"] = "connect"
    except paramiko.AuthenticationException as exc:
        result["error"] = auth_failure_message(host, pkey)
        result["stage"] = "auth"
    except Exception as exc:  # noqa: BLE001
        msg = str(exc)
        if isinstance(exc, (socket.timeout, TimeoutError)) or "timed out" in msg.lower():
            result["error"] = (
                f"连接 {host.host}:{host.port} 超时（{timeout:g}s）："
                "检查地址/端口是否正确、目标是否在防火墙后面、网络是否可达"
            )
            result["stage"] = "connect"
        elif "Connection refused" in msg or "refused" in msg.lower():
            result["error"] = (
                f"{host.host}:{host.port} 拒绝连接：端口没开，或 sshd 没在该端口监听"
            )
            result["stage"] = "connect"
        elif isinstance(exc, socket.gaierror) or "Name or service not known" in msg:
            result["error"] = f"域名解析失败：{host.host}"
            result["stage"] = "connect"
        else:
            result["error"] = msg
    finally:
        if client is not None:
            try:
                pool._close_sync(client)
            except Exception:  # noqa: BLE001
                pass
        result["elapsed_ms"] = int((time.perf_counter() - started) * 1000)
    return result


def _probe_config(host: Host) -> ServerConfig:
    """给 probe_host 用的最小配置：只要一台主机，策略全放开（不会写审计）。"""
    cfg = ServerConfig(hosts={host.alias: host})
    cfg.policy.allow_sudo = True
    cfg.audit.enabled = False
    return cfg


@dataclass
class ShellSession:
    """一条 PTY 交互会话。所有 channel 操作都在它的锁里做。"""

    sid: str
    alias: str
    host: Host
    channel: paramiko.Channel
    cols: int
    rows: int
    term: str
    created_at: float = field(default_factory=time.time)
    last_used: float = field(default_factory=time.time)
    bytes_out: int = 0
    closed: bool = False
    lock: threading.Lock = field(default_factory=threading.Lock)

    def info(self) -> dict[str, Any]:
        return {
            "session_id": self.sid,
            "alias": self.alias,
            "host": f"{self.host.host}:{self.host.port}",
            "term": self.term,
            "size": f"{self.cols}x{self.rows}",
            "bytes_out": self.bytes_out,
            "idle_seconds": int(time.time() - self.last_used),
            "uptime_seconds": int(time.time() - self.created_at),
            "closed": self.closed,
        }


@dataclass
class _Chan:
    """一条已建立的连接及其运行统计。"""

    client: paramiko.SSHClient
    host: Host
    created_at: float = field(default_factory=time.time)
    last_used: float = field(default_factory=time.time)
    exec_count: int = 0
    jump_alias: str | None = None
    # 正在使用这条 transport 的操作数：自愈线程只在 inflight=0 时才敢探测/丢弃
    inflight: int = 0
    lock: threading.Lock = field(default_factory=threading.Lock)
    probed_at: float = 0.0
    probe_failures: int = 0

    def enter(self) -> None:
        with self.lock:
            self.inflight += 1

    def leave(self) -> None:
        with self.lock:
            self.inflight = max(0, self.inflight - 1)

    @property
    def idle_seconds(self) -> float:
        return max(0.0, time.time() - self.last_used)


def _host_key_policy(host: Host) -> paramiko.MissingHostKeyPolicy:
    if host.host_key_policy == "auto_add":
        return paramiko.AutoAddPolicy()
    if host.host_key_policy == "ignore":
        return paramiko.WarningPolicy()
    return paramiko.RejectPolicy()


class SSHPool:
    """按 alias 维护长连接的 SSH 中间层。"""

    def __init__(self, cfg: ServerConfig) -> None:
        self.cfg = cfg
        self._conns: dict[str, _Chan] = {}
        self._locks: dict[str, anyio.Lock] = {}
        self._sems: dict[str, anyio.Semaphore] = {}
        self._sftp_locks: dict[str, threading.Lock] = {}
        self._shells: dict[str, ShellSession] = {}
        self._guard = threading.Lock()
        self._healer: threading.Thread | None = None
        self._healer_stop = threading.Event()

    # ---------------------------------------------------------------- helpers
    def _lock(self, alias: str) -> anyio.Lock:
        with self._guard:
            lock = self._locks.get(alias)
            if lock is None:
                lock = anyio.Lock()
                self._locks[alias] = lock
            return lock

    def _sem(self, alias: str, limit: int) -> anyio.Semaphore:
        with self._guard:
            sem = self._sems.get(alias)
            if sem is None:
                sem = anyio.Semaphore(max(1, limit))
                self._sems[alias] = sem
            return sem

    def _sftp_lock(self, alias: str) -> threading.Lock:
        with self._guard:
            lock = self._sftp_locks.get(alias)
            if lock is None:
                lock = threading.Lock()
                self._sftp_locks[alias] = lock
            return lock

    # ------------------------------------------------------------ connection
    def _connect_sync(self, host: Host, depth: int = 0) -> tuple[paramiko.SSHClient, str | None]:
        if depth > 4:
            raise SSHExecError("proxy_jump 嵌套层级过深（>4），疑似配置成环")

        client = paramiko.SSHClient()
        if host.known_hosts:
            kh = Path(host.known_hosts)
            if kh.is_file():
                client.load_host_keys(str(kh))
                if host.host_key_policy == "auto_add":
                    # AutoAddPolicy 只在持有私有 known_hosts 时写回，避免污染系统文件
                    client._host_keys_filename = str(kh)  # type: ignore[attr-defined]
            else:
                client.load_system_host_keys()
        else:
            client.load_system_host_keys()
        client.set_missing_host_key_policy(_host_key_policy(host))

        jump_alias: str | None = None
        sock = None
        jump_client = None
        if host.proxy_jump:
            jump_alias = host.proxy_jump
            if jump_alias == host.alias:
                raise SSHExecError("proxy_jump 不能指向自己")
            jump_host = self.cfg.hosts.get(jump_alias)
            if jump_host is None:
                raise SSHExecError(f"proxy_jump 指向未配置的别名 {jump_alias!r}")
            jump_client, _ = self._connect_sync(jump_host, depth + 1)
            transport = jump_client.get_transport()
            if transport is None or not transport.is_active():
                raise SSHExecError(f"跳板机 {jump_alias} 连接不可用")
            sock = transport.open_channel(
                "direct-tcpip", (host.host, host.port), ("127.0.0.1", 0), timeout=host.connect_timeout
            )

        kwargs: dict[str, Any] = {
            "hostname": host.host,
            "port": host.port,
            "username": host.user,
            "timeout": host.connect_timeout,
            "banner_timeout": max(host.connect_timeout, 30.0),
            "auth_timeout": max(host.connect_timeout, 30.0),
            "allow_agent": host.auth.allow_agent,
            "look_for_keys": host.auth.look_for_keys,
        }
        if sock is not None:
            kwargs["sock"] = sock
        if host.auth.method == "password":
            kwargs["password"] = host.auth.resolve_password()
        elif host.auth.method == "key":
            pp = host.auth.resolve_passphrase()
            pem = host.auth.resolve_key_content()
            if pem:
                # 直接把私钥内容贴在配置里：不走文件，自己解析成 PKey
                kwargs["pkey"] = load_inline_key(pem, pp, host.alias)
            else:
                if not host.auth.key_file:
                    raise SSHExecError(
                        f"hosts.{host.alias}.auth 使用 key 方式，但 key_file / key_content / "
                        "key_content_env 三者都没配"
                    )
                kwargs["key_filename"] = host.auth.key_file
                if pp:
                    kwargs["passphrase"] = pp

        try:
            client.connect(**kwargs)
        except Exception as exc:  # noqa: BLE001 - 统一包装成可读错误
            try:
                client.close()
            finally:
                pass
            if isinstance(exc, paramiko.AuthenticationException):
                raise SSHExecError(auth_failure_message(host, kwargs.get("pkey"))) from exc
            raise SSHExecError(f"连接 {host.alias} ({host.host}:{host.port}) 失败: {exc}") from exc

        transport = client.get_transport()
        if transport is not None and host.keepalive > 0:
            transport.set_keepalive(host.keepalive)
        if jump_client is not None:
            # 跳板 client 只用于承载 channel，随主连接一起存活
            client._ssh_mcp_jump = jump_client  # type: ignore[attr-defined]
        return client, jump_alias

    async def get_conn(self, alias: str, *, reconnect: bool = False) -> _Chan:
        host = self.cfg.get(alias)
        async with self._lock(alias):
            conn = self._conns.get(alias)
            alive = conn is not None and conn.client.get_transport() is not None and conn.client.get_transport().is_active()
            if conn is not None and alive and not reconnect:
                # 自愈第一层：空闲太久就先探一次，半开连接在真正用之前就换掉
                if self._should_probe(conn):
                    ok = await anyio.to_thread.run_sync(lambda: self._probe(conn))
                    if not ok:
                        await self._drop_conn(alias, conn)
                        conn = None
                if conn is not None:
                    conn.last_used = time.time()
                    return conn
            if conn is not None:
                await self._drop_conn(alias, conn)
            client, jump_alias = await anyio.to_thread.run_sync(self._connect_sync, host)
            conn = _Chan(client=client, host=host, jump_alias=jump_alias)
            self._conns[alias] = conn
            return conn

    async def _drop_conn(self, alias: str, conn: _Chan) -> None:
        self._conns.pop(alias, None)
        await anyio.to_thread.run_sync(self._close_sync, conn.client)

    # ------------------------------------------------------------ 自愈
    def _should_probe(self, conn: _Chan) -> bool:
        after = self.cfg.policy.idle_probe_after
        if after <= 0:
            return False
        if conn.inflight > 0:
            return False
        # 有活跃交互会话时别动这条 transport，否则会把别人的终端踢掉
        with self._guard:
            if any(s.alias == conn.host.alias and not s.closed for s in self._shells.values()):
                return False
        return conn.idle_seconds >= after

    def _probe(self, conn: _Chan, timeout: float | None = None) -> bool:
        """轻量探活：开一个 channel 跑 `true`，拿到 exit-status 就算活着。

        只要拿到退出码（哪怕非 0，比如目标是 Windows）就说明 transport 和 sshd 都在响。
        任何异常、超时都判为死连接。
        """
        limit = float(timeout if timeout is not None else self.cfg.policy.probe_timeout)
        transport = conn.client.get_transport()
        if transport is None or not transport.is_active():
            return False
        try:
            chan = transport.open_session(timeout=limit)
            chan.settimeout(limit)
            chan.exec_command("true")
        except Exception:  # noqa: BLE001
            return False
        try:
            started = time.monotonic()
            while time.monotonic() - started < limit:
                if chan.exit_status_ready() or chan.closed:
                    break
                time.sleep(0.01)
            alive = chan.exit_status_ready()
            if not alive and not chan.closed:
                try:
                    chan.close()
                except Exception:  # noqa: BLE001
                    pass
            return alive
        finally:
            try:
                chan.close()
            except Exception:  # noqa: BLE001
                pass

    def heal_once(self) -> list[str]:
        """巡检一轮：探活所有空闲连接，把死掉的摘掉。返回被摘掉的 alias。

        线程安全：只动 inflight==0 的连接；探测失败才丢，探测成功只更新 last_used。
        """
        dropped: list[str] = []
        for alias, conn in list(self._conns.items()):
            if not self._should_probe(conn):
                continue
            ok = self._probe(conn)
            conn.probed_at = time.time()
            if ok:
                conn.probe_failures = 0
                conn.last_used = time.time()  # 探活成功也算活跃，别每轮都探
            else:
                conn.probe_failures += 1
                self._conns.pop(alias, None)
                self._close_sync(conn.client)
                dropped.append(alias)
        return dropped

    def start_healer(self) -> None:
        """后台巡检线程（daemon）。间隔 <=0 表示关闭。"""
        interval = float(self.cfg.policy.heal_interval)
        if interval <= 0 or self._healer is not None:
            return
        self._healer_stop.clear()
        self._healer = threading.Thread(target=self._heal_loop, args=(interval,), daemon=True,
                                        name="ssh-mcp-healer")
        self._healer.start()

    def stop_healer(self) -> None:
        if self._healer is None:
            return
        self._healer_stop.set()
        thread, self._healer = self._healer, None
        thread.join(timeout=5)

    def _heal_loop(self, interval: float) -> None:
        while not self._healer_stop.wait(interval):
            try:
                dropped = self.heal_once()
                if dropped:
                    _log_heal(f"dropped dead connections: {', '.join(dropped)}")
            except Exception:  # noqa: BLE001 - 巡检线程绝不因为异常退出
                pass

    @staticmethod
    def _close_sync(client: paramiko.SSHClient) -> None:
        for attr in ("_ssh_mcp_jump",):
            jump = getattr(client, attr, None)
            if jump is not None:
                try:
                    jump.close()
                except Exception:  # noqa: BLE001
                    pass
        try:
            client.close()
        except Exception:  # noqa: BLE001
            pass

    async def close(self, alias: str | None = None) -> list[str]:
        closed: list[str] = []
        aliases = [alias] if alias else list(self._conns)
        # 连接关了，挂在它上面的交互会话也一起收掉
        with self._guard:
            doomed = [sid for sid, s in self._shells.items() if alias is None or s.alias == alias]
            sessions = [self._shells.pop(sid) for sid in doomed]
        for sess in sessions:
            self._close_shell_sync(sess)
        for a in aliases:
            conn = self._conns.pop(a, None)
            if conn is None:
                continue
            await anyio.to_thread.run_sync(self._close_sync, conn.client)
            closed.append(a)
        return closed

    def close_sync_all(self) -> list[str]:
        """同步关闭所有连接（给配置热加载的后台清理线程用）。"""
        self.close_all_shells()
        closed: list[str] = []
        for alias, conn in list(self._conns.items()):
            self._conns.pop(alias, None)
            self._close_sync(conn.client)
            closed.append(alias)
        return closed

    def status(self) -> list[dict[str, Any]]:
        rows: list[dict[str, Any]] = []
        for alias, conn in sorted(self._conns.items()):
            transport = conn.client.get_transport()
            rows.append(
                {
                    "alias": alias,
                    "host": f"{conn.host.host}:{conn.host.port}",
                    "user": conn.host.user,
                    "connected": bool(transport is not None and transport.is_active()),
                    "exec_count": conn.exec_count,
                    "idle_seconds": int(time.time() - conn.last_used),
                    "uptime_seconds": int(time.time() - conn.created_at),
                    "via_jump": conn.jump_alias,
                    "inflight": conn.inflight,
                    "probe_failures": conn.probe_failures,
                    "probe_eligible": self._should_probe(conn),
                }
            )
        return rows

    def heal_status(self) -> dict[str, Any]:
        policy = self.cfg.policy
        return {
            "enabled": policy.heal_interval > 0,
            "interval_seconds": policy.heal_interval,
            "idle_probe_after": policy.idle_probe_after,
            "probe_timeout": policy.probe_timeout,
            "thread_alive": bool(self._healer is not None and self._healer.is_alive()),
        }

    # ------------------------------------------------------------ exec engine
    def _open_chan(self, conn: _Chan, command: str, timeout: float):
        transport = conn.client.get_transport()
        if transport is None or not transport.is_active():
            raise RetryableError(f"{conn.host.alias} 的连接已断开")
        chan = transport.open_session(timeout=min(timeout, 30.0))
        # 留一个有限的超时：连接半死不活时 exec_command 里的 _wait_for_event 才能抛出来，
        # 否则它会一直等服务器回应（见下面的 _safe_exit_status）
        chan.settimeout(min(timeout, 60.0))
        chan.exec_command(command)
        return chan

    @staticmethod
    def _safe_exit_status(chan: paramiko.Channel, wait: float) -> int | None:
        """取退出码，但**绝不超过 wait 秒**。

        paramiko 的 recv_exit_status() 内部是 `self.status_event.wait()`，
        没有任何超时；连接在执行途中断掉时它永远等不到 exit-status，会把线程
        永久挂住（这正是 05:50 之后整个服务卡死的直接原因）。
        所以只在「状态已就绪」时调它，否则关掉 channel 返回 None。
        """
        deadline = time.monotonic() + max(0.0, wait)
        while time.monotonic() < deadline:
            if chan.exit_status_ready() or chan.closed:
                break
            time.sleep(0.01)
        if chan.exit_status_ready():
            try:
                return chan.recv_exit_status()
            except Exception:  # noqa: BLE001
                return None
        try:
            chan.close()
        except Exception:  # noqa: BLE001
            pass
        return None

    @staticmethod
    def _drain(chan: paramiko.Channel, deadline: float, max_bytes: int) -> tuple[bytes, bytes, bool, bool]:
        out = bytearray()
        err = bytearray()
        truncated = False
        timed_out = False
        while True:
            got_data = False
            while chan.recv_ready():
                chunk = chan.recv(65536)
                if not chunk:
                    break
                got_data = True
                room = max_bytes - len(out)
                if room > 0:
                    out += chunk[:room]
                    if len(chunk) > room:
                        truncated = True
                else:
                    truncated = True
            while chan.recv_stderr_ready():
                chunk = chan.recv_stderr(65536)
                if not chunk:
                    break
                got_data = True
                room = max_bytes - len(err)
                if room > 0:
                    err += chunk[:room]
                    if len(chunk) > room:
                        truncated = True
                else:
                    truncated = True
            if chan.exit_status_ready() and not chan.recv_ready() and not chan.recv_stderr_ready():
                break
            if chan.closed and not chan.recv_ready() and not chan.recv_stderr_ready():
                # channel 关了：连接断掉，或者命令已经结束但没给 exit-status。
                # 立刻退出循环，别死等到 deadline（上层据此判断连接是否断掉）。
                break
            if time.monotonic() > deadline:
                timed_out = True
                try:
                    chan.close()
                except Exception:  # noqa: BLE001
                    pass
                break
            if not got_data:
                # paramiko 的 Channel 在 Windows 上不能进 select()，用短轮询最稳
                time.sleep(0.01)
        return bytes(out), bytes(err), truncated, timed_out

    def _exec_sync(
        self,
        conn: _Chan,
        command: str,
        *,
        timeout: float,
        max_bytes: int,
        sudo_password: str | None,
        encoding: str,
    ) -> tuple[int, bytes, bytes, bool, bool]:
        chan = self._open_chan(conn, command, timeout)
        try:
            if sudo_password is not None:
                chan.sendall(sudo_password.encode(encoding) + b"\n")
            deadline = time.monotonic() + timeout
            out, err, truncated, timed_out = self._drain(chan, deadline, max_bytes)

            exit_code: int | None = -1
            if not timed_out:
                if not chan.exit_status_ready() and chan.closed:
                    # channel 关了却没有 exit-status：连接是在执行途中断的
                    raise RetryableError(f"{conn.host.alias} 的连接在执行命令途中断开")
                exit_code = self._safe_exit_status(chan, max(1.0, deadline - time.monotonic()))
                if exit_code is None:
                    raise RetryableError(
                        f"{conn.host.alias} 没有返回退出码（连接可能已断开），命令可能未完成"
                    )
            return exit_code, out, err, truncated, timed_out
        finally:
            try:
                chan.close()
            except Exception:  # noqa: BLE001
                pass

    async def exec(
        self,
        alias: str,
        command: str,
        *,
        cwd: str | None = None,
        timeout: float | None = None,
        max_output_bytes: int | None = None,
        sudo: bool = False,
        encoding: str | None = None,
        _attempt: int = 0,
    ) -> ExecResult:
        host = self.cfg.get(alias)
        policy = self.cfg.policy
        policy.check_command(command)

        eff_timeout = min(
            timeout if timeout is not None else host.command_timeout,
            policy.max_command_timeout,
        )
        if eff_timeout <= 0:
            raise ValueError("timeout 必须大于 0")
        eff_max = min(max_output_bytes or host.max_output_bytes, policy.max_output_bytes)

        sudo_password: str | None = None
        if sudo:
            if not policy.allow_sudo:
                raise PermissionError("policy.allow_sudo=false，禁止提权执行")
            if host.sudo is None:
                raise PermissionError(f"{alias} 未配置 sudo 段，无法提权执行")
            sudo_password = host.sudo.resolve_password()

        eff_encoding = encoding or host.encoding
        remote_cmd = build_remote_command(
            command,
            shell_kind=host.shell_kind,
            posix_shell=host.posix_shell,
            cwd=cwd or host.default_cwd,
            sudo=sudo,
            sudo_user=host.sudo.user if (sudo and host.sudo) else None,
        )

        sem = self._sem(alias, host.max_concurrency)
        async with sem:
            conn = await self.get_conn(alias)
            started = time.perf_counter()
            conn.enter()
            try:
                exit_code, out, err, truncated, timed_out = await anyio.to_thread.run_sync(
                    lambda: self._exec_sync(
                        conn,
                        remote_cmd,
                        timeout=eff_timeout,
                        max_bytes=eff_max,
                        sudo_password=sudo_password,
                        encoding=eff_encoding,
                    )
                )
            except RetryableError:
                # 连接层面的失败：换一条新连接重试一次（inflight 由 finally 统一收）
                if _attempt >= 1:
                    raise
                await self.get_conn(alias, reconnect=True)
                return await self.exec(
                    alias,
                    command,
                    cwd=cwd,
                    timeout=timeout,
                    max_output_bytes=max_output_bytes,
                    sudo=sudo,
                    encoding=encoding,
                    _attempt=_attempt + 1,
                )
            except Exception:  # noqa: BLE001 - 其它异常也重连一次再放弃
                if _attempt >= 1:
                    raise
                await self.get_conn(alias, reconnect=True)
                return await self.exec(
                    alias,
                    command,
                    cwd=cwd,
                    timeout=timeout,
                    max_output_bytes=max_output_bytes,
                    sudo=sudo,
                    encoding=encoding,
                    _attempt=_attempt + 1,
                )
            finally:
                conn.leave()
        conn.last_used = time.time()
        duration_ms = int((time.perf_counter() - started) * 1000)
        return ExecResult(
            alias=alias,
            host=f"{host.host}:{host.port}",
            command=command,
            cwd=cwd or host.default_cwd,
            sudo=sudo,
            exit_code=exit_code,
            stdout=out.decode(eff_encoding, errors="replace"),
            stderr=err.decode(eff_encoding, errors="replace"),
            duration_ms=duration_ms,
            truncated=truncated,
            timed_out=timed_out,
        )

    async def exec_many(
        self,
        aliases: list[str],
        command: str,
        *,
        on_start: Callable[[str], None] | None = None,
        **kwargs: Any,
    ) -> list[dict[str, Any]]:
        results: list[dict[str, Any]] = []

        async def one(a: str) -> None:
            if on_start:
                on_start(a)
            try:
                res = await self.exec(a, command, **kwargs)
                results.append(res.to_dict())
            except Exception as exc:  # noqa: BLE001 - 单机失败不影响其他主机
                results.append(
                    {
                        "alias": a,
                        "ok": False,
                        "exit_code": None,
                        "error": f"{type(exc).__name__}: {exc}",
                    }
                )

        async with anyio.create_task_group() as tg:
            for a in aliases:
                tg.start_soon(one, a)
        results.sort(key=lambda r: aliases.index(r["alias"]))
        return results

    # ------------------------------------------------------------------ sftp
    def _sftp_op(
        self,
        conn: _Chan,
        fn: Callable[[paramiko.SFTPClient], Any],
        *,
        timeout: float | None = None,
    ) -> Any:
        """跑一个 SFTP 操作。

        关键：给 sftp 背后的 channel 设超时。paramiko 默认 timeout=None，
        连接被对端掐断后 recv 会**永久阻塞**——之前一次上传就是这么把整个
        MCP 服务卡死的（后续所有工具调用都排在它后面）。
        """
        sftp = conn.client.open_sftp()
        if timeout:
            try:
                sftp.get_channel().settimeout(timeout)
            except Exception:  # noqa: BLE001 - 拿不到 channel 就算了，靠上层兜底
                pass
        try:
            return fn(sftp)
        except TimeoutError as exc:  # socket.timeout 是 TimeoutError 的子类
            raise SSHExecError(f"传输超时（{timeout:g}s 无数据），连接可能已断开") from exc
        except OSError as exc:
            if "timed out" in str(exc).lower():
                raise SSHExecError(f"传输超时（{timeout:g}s 无数据），连接可能已断开") from exc
            raise
        finally:
            try:
                sftp.close()
            except Exception:  # noqa: BLE001
                pass

    def _transfer_timeout(self, host: Host, timeout: float | None) -> float:
        policy_cap = self.cfg.policy.max_transfer_timeout
        want = timeout if timeout is not None else host.command_timeout * 2
        return max(5.0, min(float(want), float(policy_cap)))

    async def _sftp_call(
        self,
        alias: str,
        fn: Callable[[paramiko.SFTPClient], Any],
        *,
        timeout: float | None,
    ) -> Any:
        """带超时的 SFTP 调用；超时/断链后把这条连接丢弃，下次自动重连。"""
        host = self.cfg.get(alias)
        eff = self._transfer_timeout(host, timeout)
        conn = await self.get_conn(alias)
        conn.enter()
        try:
            with self._sftp_lock(alias):
                return await anyio.to_thread.run_sync(lambda: self._sftp_op(conn, fn, timeout=eff))
        except BaseException:
            # 传输失败后这条 transport 大概率已经废了，别让后续调用继续踩
            await self.close(alias)
            raise
        finally:
            conn.leave()

    async def upload(
        self, alias: str, local_path: str, remote_path: str, *, timeout: float | None = None
    ) -> dict[str, Any]:
        host = self.cfg.get(alias)
        if not self.cfg.policy.allow_upload:
            raise PermissionError("policy.allow_upload=false，禁止上传")
        lp = Path(local_path).expanduser()
        if not lp.is_file():
            raise FileNotFoundError(f"本地文件不存在: {lp}")
        digest = hashlib.sha256(lp.read_bytes()).hexdigest()
        size = lp.stat().st_size

        def op(sftp: paramiko.SFTPClient) -> dict[str, Any]:
            _ensure_remote_dir(sftp, posixpath.dirname(remote_path))
            sftp.put(str(lp), remote_path)
            st = sftp.stat(remote_path)
            return {"remote_size": st.st_size}

        info = await self._sftp_call(alias, op, timeout=timeout)
        return {
            "alias": alias,
            "local_path": str(lp),
            "remote_path": remote_path,
            "local_size": size,
            "remote_size": info["remote_size"],
            "sha256": digest,
            "ok": info["remote_size"] == size,
        }

    async def download(
        self, alias: str, remote_path: str, local_path: str, *, timeout: float | None = None
    ) -> dict[str, Any]:
        self.cfg.get(alias)
        if not self.cfg.policy.allow_download:
            raise PermissionError("policy.allow_download=false，禁止下载")
        dest = Path(local_path).expanduser()
        dest.parent.mkdir(parents=True, exist_ok=True)

        def op(sftp: paramiko.SFTPClient) -> int:
            sftp.get(remote_path, str(dest))
            return sftp.stat(remote_path).st_size

        remote_size = await self._sftp_call(alias, op, timeout=timeout)
        data = dest.read_bytes()
        return {
            "alias": alias,
            "remote_path": remote_path,
            "local_path": str(dest.resolve()),
            "remote_size": remote_size,
            "local_size": len(data),
            "sha256": hashlib.sha256(data).hexdigest(),
            "ok": len(data) == remote_size,
        }

    async def write_remote_file(
        self,
        alias: str,
        remote_path: str,
        content: str,
        mode: str | None = None,
        *,
        timeout: float | None = None,
    ) -> dict[str, Any]:
        self.cfg.get(alias)
        if not self.cfg.policy.allow_write_file:
            raise PermissionError("policy.allow_write_file=false，禁止写远端文件")
        payload = content.encode("utf-8")

        def op(sftp: paramiko.SFTPClient) -> int:
            _ensure_remote_dir(sftp, posixpath.dirname(remote_path))
            with sftp.open(remote_path, "wb") as fh:
                fh.write(payload)
            if mode:
                sftp.chmod(remote_path, int(mode, 8))
            return sftp.stat(remote_path).st_size

        size = await self._sftp_call(alias, op, timeout=timeout)
        return {
            "alias": alias,
            "remote_path": remote_path,
            "bytes_written": size,
            "sha256": hashlib.sha256(payload).hexdigest(),
            "mode": mode,
        }

    async def read_remote_file(
        self, alias: str, remote_path: str, max_bytes: int = 262144, *, timeout: float | None = None
    ) -> dict[str, Any]:
        self.cfg.get(alias)

        def op(sftp: paramiko.SFTPClient) -> tuple[bytes, int]:
            st = sftp.stat(remote_path)
            with sftp.open(remote_path, "rb") as fh:
                return fh.read(max_bytes), st.st_size

        data, size = await self._sftp_call(alias, op, timeout=timeout)
        return {
            "alias": alias,
            "remote_path": remote_path,
            "size": size,
            "truncated": size > len(data),
            "content": data.decode(self.cfg.get(alias).encoding, errors="replace"),
        }

    # ------------------------------------------------------------ shell / PTY
    # 交互式会话：get_pty() + invoke_shell()，远端会把命令当成终端程序来跑，
    # 所以 top / vi / less / 带颜色的日志都能正常工作。

    def _reap_shells(self) -> None:
        """关掉超时没动静的会话，防止忘了 close 一直挂着。"""
        ttl = self.cfg.policy.shell_idle_timeout
        now = time.time()
        with self._guard:
            dead = [sid for sid, s in self._shells.items() if now - s.last_used > ttl]
            for sid in dead:
                sess = self._shells.pop(sid, None)
                if sess is not None:
                    self._close_shell_sync(sess)

    @staticmethod
    def _close_shell_sync(sess: ShellSession) -> None:
        with sess.lock:
            sess.closed = True
            try:
                sess.channel.close()
            except Exception:  # noqa: BLE001
                pass

    def _drain_shell(self, sess: ShellSession, *, idle: float, timeout: float, max_bytes: int) -> tuple[bytes, bool]:
        """把 channel 上当前能读的数据全读走。

        读到「连续 idle 秒没新数据」或「总时长超过 timeout」为止——这样一次
        send 之后能拿到程序的完整一屏输出，而不是半截。
        """
        buf = bytearray()
        deadline = time.monotonic() + timeout
        last_data = time.monotonic()
        while True:
            got = False
            while sess.channel.recv_ready():
                chunk = sess.channel.recv(65536)
                if not chunk:
                    break
                got = True
                room = max_bytes - len(buf)
                if room > 0:
                    buf += chunk[:room]
            while sess.channel.recv_stderr_ready():
                chunk = sess.channel.recv_stderr(65536)
                if not chunk:
                    break
                got = True
                room = max_bytes - len(buf)
                if room > 0:
                    buf += chunk[:room]
            now = time.monotonic()
            if got:
                last_data = now
                continue
            if sess.channel.closed or sess.channel.exit_status_ready():
                sess.closed = True
                break
            if now - last_data >= idle or now >= deadline:
                break
            time.sleep(0.02)
        return bytes(buf), sess.closed

    def _shell_result(self, sess: ShellSession, raw: bytes) -> dict[str, Any]:
        text = raw.decode(sess.host.encoding, errors="replace")
        sess.bytes_out += len(raw)
        sess.last_used = time.time()
        return {
            "session_id": sess.sid,
            "alias": sess.alias,
            "output": text,
            "plain": strip_ansi(text),
            "bytes": len(raw),
            "closed": sess.closed,
        }

    def _open_shell_sync(
        self, conn: _Chan, alias: str, cols: int, rows: int, term: str, command: str | None
    ) -> ShellSession:
        transport = conn.client.get_transport()
        if transport is None or not transport.is_active():
            raise ShellError(f"{alias} 的连接已断开")
        chan = transport.open_session(timeout=15)
        # 同样别把 timeout 设成 None：invoke_shell / resize_pty 内部都会等对端回应
        chan.settimeout(15.0)
        chan.get_pty(term=term, width=cols, height=rows)
        chan.invoke_shell()

        sess = ShellSession(
            sid=uuid.uuid4().hex[:12],
            alias=alias,
            host=conn.host,
            channel=chan,
            cols=cols,
            rows=rows,
            term=term,
        )
        if command:
            try:
                chan.send(command.encode(sess.host.encoding) + b"\n")
            except Exception:  # noqa: BLE001
                pass
        return sess

    async def open_shell(
        self,
        alias: str,
        *,
        cols: int = 120,
        rows: int = 32,
        term: str = "xterm-256color",
        command: str | None = None,
        wait: float = 0.6,
        timeout: float = 10.0,
    ) -> dict[str, Any]:
        host = self.cfg.get(alias)
        policy = self.cfg.policy
        if not policy.allow_shell:
            raise PermissionError("policy.allow_shell=false，禁止交互式 shell")
        if command:
            policy.check_command(command)
        if not (10 <= cols <= 500 and 5 <= rows <= 200):
            raise ValueError("cols 需在 10-500、rows 需在 5-200 之间")

        self._reap_shells()
        with self._guard:
            active = sum(1 for s in self._shells.values() if not s.closed)
            if active >= policy.max_shell_sessions:
                raise ShellError(
                    f"已达交互会话上限 {policy.max_shell_sessions}，先 ssh_shell_close 掉不用的"
                )

        conn = await self.get_conn(alias)
        sess = await anyio.to_thread.run_sync(
            lambda: self._open_shell_sync(conn, alias, cols, rows, term, command)
        )
        with self._guard:
            self._shells[sess.sid] = sess

        raw, _closed = await anyio.to_thread.run_sync(
            lambda: self._drain_shell(sess, idle=wait, timeout=timeout, max_bytes=host.max_output_bytes)
        )
        result = self._shell_result(sess, raw)
        result["info"] = sess.info()
        result["hint"] = "用 ssh_shell_send 发送按键（回车用 \\r），ssh_shell_read 取后续输出"
        return result

    def _get_shell(self, sid: str) -> ShellSession:
        with self._guard:
            sess = self._shells.get(sid)
        if sess is None:
            raise ShellError(f"没有会话 {sid!r}；用 ssh_shell_open 新建，或用 ssh_status 看现有会话")
        return sess

    async def shell_send(
        self,
        sid: str,
        data: str,
        *,
        wait: float = 0.35,
        timeout: float = 8.0,
    ) -> dict[str, Any]:
        sess = self._get_shell(sid)
        host = sess.host

        def job() -> tuple[bytes, bool]:
            with sess.lock:
                if sess.closed:
                    return b"", True
                try:
                    sess.channel.send(data.encode(host.encoding))
                except Exception as exc:  # noqa: BLE001
                    sess.closed = True
                    raise ShellError(f"发送失败（会话可能已结束）: {exc}") from exc
                return self._drain_shell(
                    sess, idle=wait, timeout=timeout, max_bytes=host.max_output_bytes
                )

        raw, _closed = await anyio.to_thread.run_sync(job)
        return self._shell_result(sess, raw)

    async def shell_read(self, sid: str, *, timeout: float = 1.0) -> dict[str, Any]:
        sess = self._get_shell(sid)

        def job() -> tuple[bytes, bool]:
            with sess.lock:
                if sess.closed:
                    return b"", True
                return self._drain_shell(
                    sess, idle=min(0.2, timeout), timeout=timeout, max_bytes=sess.host.max_output_bytes
                )

        raw, _closed = await anyio.to_thread.run_sync(job)
        return self._shell_result(sess, raw)

    async def shell_resize(self, sid: str, cols: int, rows: int) -> dict[str, Any]:
        sess = self._get_shell(sid)
        if not (10 <= cols <= 500 and 5 <= rows <= 200):
            raise ValueError("cols 需在 10-500、rows 需在 5-200 之间")

        def job() -> None:
            with sess.lock:
                if not sess.closed:
                    sess.channel.resize_pty(width=cols, height=rows)
                    sess.cols, sess.rows = cols, rows
                    sess.last_used = time.time()

        await anyio.to_thread.run_sync(job)
        return {"session_id": sid, "size": f"{sess.cols}x{sess.rows}", "closed": sess.closed}

    async def shell_close(self, sid: str) -> dict[str, Any]:
        with self._guard:
            sess = self._shells.pop(sid, None)
        if sess is None:
            return {"session_id": sid, "closed": True, "existed": False}
        await anyio.to_thread.run_sync(lambda: self._close_shell_sync(sess))
        return {"session_id": sid, "closed": True, "existed": True, "alias": sess.alias}

    def shell_list(self) -> list[dict[str, Any]]:
        self._reap_shells()
        with self._guard:
            sessions = list(self._shells.values())
        return [s.info() for s in sorted(sessions, key=lambda s: s.created_at)]

    def close_all_shells(self) -> list[str]:
        with self._guard:
            sessions = list(self._shells.items())
            self._shells.clear()
        for _sid, sess in sessions:
            self._close_shell_sync(sess)
        return [sid for sid, _ in sessions]


def _ensure_remote_dir(sftp: paramiko.SFTPClient, remote_dir: str) -> None:
    if not remote_dir or remote_dir in (".", "/", ""):
        return
    parts = []
    cur = remote_dir
    while cur and cur not in ("/", "."):
        try:
            sftp.stat(cur)
            break
        except IOError:
            parts.append(cur)
            cur = posixpath.dirname(cur)
    for d in reversed(parts):
        try:
            sftp.mkdir(d)
        except IOError:
            pass


def build_remote_command(
    command: str,
    *,
    shell_kind: str = "posix",
    posix_shell: str = "bash",
    cwd: str | None = None,
    sudo: bool = False,
    sudo_user: str | None = None,
) -> str:
    """把用户命令包装成最终交给 exec 请求的字符串。

    posix:  [sudo -S -p '' [-u user]] bash -lc '<cd ... && cmd>'
    powershell: powershell -NoProfile -NonInteractive -Command "<Set-Location ...; cmd>"
    cmd:    cmd /c "<cmd>"
    """
    if shell_kind == "powershell":
        body = command
        if cwd:
            safe_cwd = cwd.replace("'", "''")
            body = "Set-Location -LiteralPath '" + safe_cwd + "'; " + command
        escaped = body.replace('"', '\\"')
        return 'powershell -NoProfile -NonInteractive -Command "' + escaped + '"'

    if shell_kind == "cmd":
        body = command
        if cwd:
            body = 'cd /d "' + cwd + '" && ' + command
        return 'cmd /c "' + body + '"'

    inner = command
    if cwd:
        inner = "cd " + shlex.quote(cwd) + " && " + command
    quoted = shlex.quote(inner)
    if sudo:
        parts = ["sudo", "-S", "-p", "''"]
        if sudo_user:
            parts += ["-u", sudo_user]
        parts += [posix_shell, "-lc", quoted]
        return " ".join(parts)
    return posix_shell + " -lc " + quoted
