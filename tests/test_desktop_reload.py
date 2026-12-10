"""桌面端「保存后列表/编辑不一致」的回归测试。

现场：
  21:45:08 保存成功（servers.yaml 里出现新主机 CentOS）
  21:45:12 点「编辑」→ KeyError: 'CentOS' → tk 回调静默失败 → 用户看到「没反应」

根因是运行时配置 rt.cfg 没跟上磁盘。这里锁住三条：
  1. 列表刷新时以磁盘为准（maybe_reload）
  2. 运行时没有的别名，编辑时从磁盘兜底
  3. 两边都没有时给提示，而不是抛 KeyError
"""

from __future__ import annotations

import textwrap
from pathlib import Path

import pytest

tkinter = pytest.importorskip("tkinter")

from ssh_mcp import desktop  # noqa: E402


def _write_cfg(path: Path, *aliases: str) -> None:
    lines = ["name: t", "hosts:"]
    for alias in aliases:
        lines += [
            f"  {alias}:",
            "    host: 10.0.0.9",
            "    user: ops",
            "    auth:",
            "      method: agent",
        ]
    path.write_text("\n".join(lines) + "\n", encoding="utf-8")


@pytest.fixture(scope="module")
def app(tmp_path_factory):
    """整个模块共用一个 App：Tk root 在同一个进程里只能可靠地建一次。

    把 cred 目录指到临时目录，避免碰真实凭据。
    """
    import os

    work = tmp_path_factory.mktemp("reload")
    old_cred = os.environ.get("SSH_MCP_CRED_DIR")
    os.environ["SSH_MCP_CRED_DIR"] = str(work / "creds")
    cfg = work / "servers.yaml"
    _write_cfg(cfg, "alpha")
    application = desktop.App(cfg)
    application.withdraw()
    try:
        yield application, cfg
    finally:
        try:
            application.destroy()
        except Exception:  # noqa: BLE001
            pass
        if old_cred is None:
            os.environ.pop("SSH_MCP_CRED_DIR", None)
        else:
            os.environ["SSH_MCP_CRED_DIR"] = old_cred


def test_list_follows_config_on_disk(app):
    """磁盘新增主机后，刷新列表就能看到——不依赖任何异步回调。"""
    application, cfg = app
    assert list(application.rt.cfg.hosts) == ["alpha"]

    _write_cfg(cfg, "alpha", "CentOS")
    # 关键：只刷新列表，不手动 reload
    application._refresh_hosts()

    assert "CentOS" in application.rt.cfg.hosts
    assert "CentOS" in application.tree.get_children()


def test_edit_host_missing_from_runtime_falls_back_to_disk(app):
    """复刻现场的 KeyError：rt 里没有、磁盘里有 → 应该能拿到表单数据。"""
    application, cfg = app
    _write_cfg(cfg, "alpha", "CentOS")  # 磁盘有，rt 还是旧的

    host = application._host_for_dialog("CentOS")
    assert host is not None
    assert host["alias"] == "CentOS"
    assert host["host"] == "10.0.0.9"
    assert host["auth"]["method"] == "agent"


def test_edit_unknown_alias_warns_instead_of_raising(app, monkeypatch):
    """两边都没有时给提示并刷新，而不是让 tk 回调抛异常。"""
    application, _cfg = app
    warned = []
    monkeypatch.setattr(
        desktop.messagebox, "showwarning", lambda *a, **k: warned.append(a)
    )

    assert application._host_for_dialog("nope") is None
    assert warned and "nope" in str(warned[0])


def test_reload_survives_broken_config(app, monkeypatch):
    """配置写坏时不能把界面搞崩，而且要明确告诉用户。"""
    application, cfg = app
    errors = []
    monkeypatch.setattr(
        desktop.messagebox, "showerror", lambda *a, **k: errors.append(a)
    )
    cfg.write_text("name: t\nhosts:\n  bad: [oops\n", encoding="utf-8")  # 故意坏掉

    application._reload("已保存 bad")  # 不应抛异常

    assert application.rt.cfg is not None          # 旧配置还在，界面可用
    assert errors, "应该弹出「配置未生效」"


def test_reload_picks_up_saved_host(app):
    """正常保存后，_reload 立刻让新主机出现在列表里。"""
    application, cfg = app
    _write_cfg(cfg, "alpha", "beta")

    application._reload("已保存 beta")

    assert "beta" in application.rt.cfg.hosts
    assert "beta" in application.tree.get_children()
