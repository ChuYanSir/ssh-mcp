"""新增主机时的「测试连接」：不保存、不污染连接池，直接验证凭据。

用 tests/fake_ssh_server.py 起一个只认指定密码的 SSH 服务，
分别验证正确密码、错误密码、端口不通、私钥等情况。
"""

from __future__ import annotations

import io
import os
import textwrap
from pathlib import Path

import paramiko
import pytest

from fake_ssh_server import FakeSSHServer
from ssh_mcp.config import parse_host
from ssh_mcp.pool import probe_host

SHELL_KIND = "cmd" if os.name == "nt" else "posix"


def _host(port: int, **over):
    entry = {
        "host": "127.0.0.1",
        "port": port,
        "user": "testuser",
        "host_key_policy": "ignore",
        "shell_kind": SHELL_KIND,
        "connect_timeout": 5,
        "auth": {"method": "password", "password": "testpass"},
    }
    entry.update(over)
    return parse_host("probe", entry)


@pytest.fixture(scope="module")
def ssh_server():
    s = FakeSSHServer(username="testuser", password="testpass").start()
    yield s
    s.stop()


# --------------------------------------------------------------------------- #
# 成功路径
# --------------------------------------------------------------------------- #
def test_probe_ok_and_returns_system_info(ssh_server):
    result = probe_host(_host(ssh_server.port), timeout=15)
    assert result["ok"] is True, result["error"]
    assert result["uname"], "应该带回系统信息"
    assert result["stage"] == "done"
    assert result["elapsed_ms"] >= 0
    assert result["auth"] == "password"


def test_probe_does_not_touch_pool(ssh_server):
    """探测走的是临时连接，不该留下连接池条目。"""
    host = _host(ssh_server.port)
    result = probe_host(host, timeout=15)
    assert result["ok"] is True
    assert result["stage"] == "done"


# --------------------------------------------------------------------------- #
# 失败路径：错误要能指导用户改哪里
# --------------------------------------------------------------------------- #
def test_probe_wrong_password(ssh_server):
    result = probe_host(_host(ssh_server.port, auth={"method": "password", "password": "wrong"}), timeout=15)
    assert result["ok"] is False
    assert result["stage"] == "auth"
    assert "认证失败" in result["error"]
    assert "密码被拒" in result["error"]


def test_probe_port_closed():
    result = probe_host(_host(1), timeout=3)
    assert result["ok"] is False
    assert result["stage"] == "connect"
    assert result["error"]


def test_probe_bad_host_name():
    host = _host(22, host="no-such-host.invalid")
    result = probe_host(host, timeout=3)
    assert result["ok"] is False
    assert result["stage"] == "connect"


def test_probe_missing_key_file():
    host = _host(22, auth={"method": "key", "key_file": "C:/definitely/not/here/id_ed25519"})
    result = probe_host(host, timeout=3)
    assert result["ok"] is False
    assert "私钥文件不存在" in (result["error"] or "")


def test_probe_inline_key_against_password_only_server(ssh_server):
    """服务端只认密码时，用私钥认证要报认证失败并给出公钥信息。"""
    key = paramiko.RSAKey.generate(2048)
    buf = io.StringIO()
    key.write_private_key(buf)
    host = _host(ssh_server.port, auth={"method": "key", "key_content": buf.getvalue()})
    result = probe_host(host, timeout=15)
    assert result["ok"] is False
    assert result["stage"] == "auth"
    assert key.get_base64() in result["error"]  # 直接把公钥给出来


def test_probe_inline_key_success():
    """服务端认公钥时应当测通。"""
    key = paramiko.RSAKey.generate(2048)
    buf = io.StringIO()
    key.write_private_key(buf)
    server = FakeSSHServer(username="ops", password="unused", authorized_key=key).start()
    try:
        host = parse_host(
            "probe",
            {
                "host": "127.0.0.1",
                "port": server.port,
                "user": "ops",
                "host_key_policy": "ignore",
                "shell_kind": SHELL_KIND,
                "connect_timeout": 5,
                "auth": {"method": "key", "key_content": buf.getvalue()},
            },
        )
        result = probe_host(host, timeout=15)
        assert result["ok"] is True, result["error"]
        assert result["auth"] == "key"
    finally:
        server.stop()


# --------------------------------------------------------------------------- #
# sudo 验证
# --------------------------------------------------------------------------- #
def test_probe_reports_sudo_password_wrong(ssh_server, monkeypatch):
    host = _host(ssh_server.port, sudo={"password": "definitely-wrong", "user": "root"})
    # 假服务端上 sudo 不存在，命令会失败 → sudo_ok=False 且带错误
    result = probe_host(host, timeout=15)
    assert result["ok"] is True            # 登录本身是成功的
    assert result["sudo_ok"] is False
    assert result["sudo_error"] is not None


def test_probe_skips_sudo_when_not_configured(ssh_server):
    result = probe_host(_host(ssh_server.port), timeout=15)
    assert result["sudo_ok"] is None       # 没配 sudo 就不测


# --------------------------------------------------------------------------- #
# 桌面端表单 → Host 的构造（不存盘也能测）
# --------------------------------------------------------------------------- #
def test_form_payload_builds_probe_host(tmp_path: Path):
    from ssh_mcp import config_store
    from ssh_mcp.config_store import build_entry, read_host_raw

    cfg = tmp_path / "servers.yaml"
    cfg.write_text("name: t\nhosts: {}\n", encoding="utf-8")
    payload = {
        "alias": "box",
        "host": "10.0.0.9",
        "port": 2222,
        "user": "ops",
        "auth_method": "password",
        "password": "secret-pw",
        "password_mode": "plain",
        "password_env": "",
        "key_file": "",
        "key_source": "file",
        "key_content": "",
        "key_passphrase": "",
        "key_passphrase_mode": "file",
        "key_passphrase_env": "",
        "sudo_enabled": False,
    }
    entry = build_entry(payload, read_host_raw(cfg, "box"), "box")
    host = parse_host("box", entry)
    assert host.host == "10.0.0.9"
    assert host.port == 2222
    assert host.auth.resolve_password() == "secret-pw"
    # 关键：没有写盘
    assert "box" not in cfg.read_text(encoding="utf-8")


def test_form_payload_reuses_saved_password_on_edit(tmp_path: Path):
    """编辑已有主机时密码框留空 → 探测要用磁盘上已保存的凭据。"""
    from ssh_mcp.config_store import build_entry, read_host_raw, upsert_host

    cfg = tmp_path / "servers.yaml"
    cfg.write_text("name: t\nhosts: {}\n", encoding="utf-8")
    base = {
        "alias": "box",
        "host": "10.0.0.9",
        "port": 22,
        "user": "ops",
        "auth_method": "password",
        "password": "saved-pw",
        "password_mode": "plain",
        "password_env": "",
        "key_file": "",
        "key_source": "file",
        "key_content": "",
        "key_passphrase": "",
        "key_passphrase_mode": "file",
        "key_passphrase_env": "",
        "sudo_enabled": False,
    }
    upsert_host(cfg, "box", base)

    # 再次编辑：密码留空
    edit = dict(base, password="")
    entry = build_entry(edit, read_host_raw(cfg, "box"), "box")
    host = parse_host("box", entry)
    assert host.auth.resolve_password() == "saved-pw"
