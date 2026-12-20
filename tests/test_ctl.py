import json
import os
import pwd
import socket
import subprocess
import sys
import tempfile
import threading
import time
from pathlib import Path
from types import SimpleNamespace

import pytest

from gemini_task_agent import cli, context, ctl, ctl_server, env_cmd, keys, service, setup_cmd, system


@pytest.fixture()
def ctl_env(tmp_path, monkeypatch):
    """搭建带真实 Unix Socket 控制守护进程的隔离测试环境（不触碰真实宿主路径）。"""
    short_dir = Path(tempfile.mkdtemp(prefix="gta-", dir="/tmp"))
    state_dir = short_dir / "state"
    state_dir.mkdir(parents=True)
    agent_home = tmp_path / "agent_home"
    agent_home.mkdir()
    caller_home = tmp_path / "caller_home"
    caller_home.mkdir()

    caller_pw = pwd.getpwuid(os.getuid())
    fake_user = SimpleNamespace(
        pw_name=caller_pw.pw_name,
        pw_uid=caller_pw.pw_uid,
        pw_gid=caller_pw.pw_gid,
        pw_dir=str(caller_home),
    )

    cfg_path = tmp_path / "config.toml"
    # agent_user 与当前测试进程不同，强制 CLI 走 UDS 控制通道而非直连分支
    cfg_path.write_text(
        'agent_user = "agentdev"\n'
        'image = "localhost/agent-dev:latest"\n'
        f'state_dir = "{state_dir}"\n'
        f'ctl_users = ["{caller_pw.pw_name}"]\n'
        'service_mode = "bridge"\n'
    )

    monkeypatch.setenv("GTA_CONFIG", str(cfg_path))
    monkeypatch.setenv("GTA_STATE_DIR", str(state_dir))
    monkeypatch.setattr(env_cmd, "invoking_user", lambda: fake_user)
    monkeypatch.setattr(env_cmd, "_agent_home", lambda _cfg: agent_home)

    calls: list[tuple[str, tuple[str, ...]]] = []

    def fake_as_agent(_cfg, cmd, **_kwargs):
        calls.append(("podman", tuple(cmd)))
        if cmd[:3] == ["podman", "image", "exists"]:
            return system.Result(0, "", "")
        return system.Result(0, "", "")

    def fake_systemctl_user(_cfg, *args, check=False):
        calls.append(("systemctl_user", tuple(args)))
        if args and args[0] == "is-active":
            return system.Result(0, "active\n", "")
        return system.Result(0, "", "")

    monkeypatch.setattr(env_cmd, "as_agent", fake_as_agent)
    monkeypatch.setattr(env_cmd, "systemctl_user", fake_systemctl_user)
    monkeypatch.setattr(service, "systemctl_user", fake_systemctl_user)
    monkeypatch.setattr(service, "LEGACY_BRIDGE_UNIT", tmp_path / "no-legacy.service")
    monkeypatch.setattr(system, "systemctl_user", fake_systemctl_user)
    monkeypatch.setattr(system, "containers_state", lambda _cfg, names: {n: "running" for n in names})

    cfg = context.load()
    stop_event = threading.Event()
    ready = threading.Event()

    def _run_srv():
        # 先等 socket 文件建好再通知测试
        ctl_server.serve(socket_path=cfg.ctl_socket, idle_timeout=5.0, stop_event=stop_event)

    orig_acquire = ctl_server._acquire_socket

    def _acquire_and_signal(path):
        res = orig_acquire(path)
        ready.set()
        return res

    monkeypatch.setattr(ctl_server, "_acquire_socket", _acquire_and_signal)
    thread = threading.Thread(target=_run_srv, daemon=True)
    thread.start()
    assert ready.wait(timeout=5.0), "ctl_server 未按期就绪"

    try:
        yield SimpleNamespace(
            cfg=cfg,
            cfg_path=cfg_path,
            state_dir=state_dir,
            agent_home=agent_home,
            caller_home=caller_home,
            calls=calls,
        )
    finally:
        stop_event.set()
        thread.join(timeout=5.0)
        import shutil

        shutil.rmtree(short_dir, ignore_errors=True)


def test_ping_and_peercred_uid_rejection(ctl_env, monkeypatch):
    res = ctl.call(ctl_env.cfg, "ping")
    assert res["uid"] == os.getuid()

    monkeypatch.setattr(ctl_server, "allowed_uids", lambda _cfg: {999999})
    with pytest.raises(ctl.CtlError) as exc_info:
        ctl.call(ctl_env.cfg, "ping")
    assert exc_info.value.code == "forbidden"


def test_env_new_and_idempotent_rerun_via_uds(ctl_env, capsys):
    rc = cli.main(["new", "demo"])
    assert rc == 0
    out = json.loads(capsys.readouterr().out)
    priv_path = Path(out["private_key"])

    assert priv_path.is_file()
    assert priv_path.is_relative_to(ctl_env.caller_home)
    assert priv_path.stat().st_mode & 0o777 == 0o600
    # 私钥绝不进入 state_dir 或 agent_home
    assert not list(ctl_env.state_dir.rglob("*.pem"))
    assert not list(ctl_env.agent_home.rglob("*.pem"))

    env_dir = ctl_env.state_dir / "envs" / "demo"
    assert (env_dir / "env.toml").is_file()
    assert (env_dir / "token").is_file()
    assert (env_dir / "token.verifier").is_file()
    assert (ctl_env.agent_home / ".config/containers/systemd/demo.container").is_file()
    assert (ctl_env.agent_home / "projects/demo").is_dir()
    assert ("systemctl_user", ("start", "demo")) in ctl_env.calls

    # 同名重跑只做幂等重配/重启，不生成也不覆盖私钥
    before_pems = sorted(ctl_env.caller_home.rglob("*.pem"))
    rc2 = cli.main(["new", "demo"])
    assert rc2 == 0
    out2 = capsys.readouterr().out
    assert "环境已存在: demo" in out2
    assert "sudo gta edit" not in out2
    assert sorted(ctl_env.caller_home.rglob("*.pem")) == before_pems


def test_env_edit_and_key_rotation_and_mcp_client_via_uds(ctl_env, capsys):
    assert cli.main(["new", "demo"]) == 0
    capsys.readouterr()

    assert cli.main(["edit", "demo", "--cpus", "4", "--memory", "6g", "--regenerate-key"]) == 0
    out = capsys.readouterr().out
    assert "已更新环境 demo" in out

    from gemini_task_agent.state import Environment

    env = Environment.load(ctl_env.cfg, "demo")
    assert env.cpus == "4"
    assert env.memory == "6g"
    assert len(env.active_keys) == 1
    assert len(env.keys) == 2
    pems = sorted(ctl_env.caller_home.rglob("*.pem"))
    assert len(pems) == 2
    assert all((p.stat().st_mode & 0o777) == 0o600 for p in pems)
    assert keys.load_private(pems[-1])

    # MCP OAuth client 签发与吊销
    assert cli.main(["edit", "demo", "--mcp-client"]) == 0
    mcp_info = json.loads(capsys.readouterr().out)
    cid = mcp_info["client_id"]
    assert cid.startswith("demo-")
    assert (ctl_env.state_dir / "bridge" / "oauth.db").is_file()

    assert cli.main(["edit", "demo", "--revoke-mcp-client", cid]) == 0
    assert f"已吊销 MCP client {cid}" in capsys.readouterr().out


def test_run_mode_writes_runtime_toml_and_ignores_disallowed_keys(ctl_env, capsys):
    cfg_before = ctl_env.cfg_path.read_text()

    assert cli.main(["run", "--mode", "mcp", "--bridge-only"]) == 0
    out = capsys.readouterr().out
    assert "模式 mcp" in out

    # config.toml 保持只读不动，变更写入 state_dir/runtime.toml
    assert ctl_env.cfg_path.read_text() == cfg_before
    rt = ctl_env.state_dir / "runtime.toml"
    assert rt.is_file()
    assert 'service_mode = "mcp"' in rt.read_text()
    assert ("systemctl_user", ("restart", "gemini-task-bridge.service")) in ctl_env.calls

    # 往 runtime.toml 注入敏感字段必须被忽略
    rt.write_text(
        'service_mode = "both"\n'
        'agent_user = "root"\n'
        'ctl_users = ["evil"]\n'
        'bridge_port = 9999\n'
    )
    reloaded = context.load()
    assert reloaded.service_mode == "both"
    assert reloaded.agent_user == "agentdev"
    assert reloaded.bridge_port == 8081
    assert "evil" not in reloaded.ctl_users


def test_containers_state_batch_parse(monkeypatch):
    cfg = context.Config()
    monkeypatch.setattr(
        system,
        "as_agent",
        lambda _cfg, cmd, **_kw: system.Result(125, "/gta-a\trunning\ngta-b\texited\n", "no such container"),
    )
    states = system.containers_state(cfg, ["gta-a", "gta-b", "gta-c"])
    assert states == {"gta-a": "running", "gta-b": "exited", "gta-c": "absent"}

    monkeypatch.setattr(
        system,
        "as_agent",
        lambda _cfg, cmd, **_kw: system.Result(1, "", "sudo: a password is required"),
    )
    assert system.containers_state(cfg, ["gta-a"]) == {"gta-a": "unknown"}


def test_unavailable_socket_raises_clear_ctl_error(tmp_path, monkeypatch):
    short_dir = Path(tempfile.mkdtemp(prefix="gta-miss-", dir="/tmp"))
    try:
        monkeypatch.setenv("GTA_STATE_DIR", str(short_dir))
        monkeypatch.setenv("GTA_CONFIG", str(tmp_path / "none.toml"))
        cfg = context.load()
        with pytest.raises(ctl.CtlError) as exc_info:
            ctl.call(cfg, "ping")
        assert exc_info.value.code == "unavailable"
        assert "sudo gta setup" in str(exc_info.value)
    finally:
        import shutil

        shutil.rmtree(short_dir, ignore_errors=True)


def test_socket_activated_idle_timeout_keeps_socket_file(tmp_path):
    short_dir = Path(tempfile.mkdtemp(prefix="gta-sa-", dir="/tmp"))
    try:
        state_dir = short_dir / "state"
        ctl_dir = state_dir / "ctl"
        ctl_dir.mkdir(parents=True)
        sock_path = ctl_dir / "gta.sock"
        cfg_path = tmp_path / "config.toml"
        cfg_path.write_text(
            'agent_user = "agentdev"\n'
            f'state_dir = "{state_dir}"\n'
        )

        srv = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
        srv.bind(str(sock_path))
        srv.listen(4)
        fd = srv.fileno()

        script = (
            "import os\n"
            "from pathlib import Path\n"
            f"passed = {fd}\n"
            "if passed != 3:\n"
            "    os.dup2(passed, 3)\n"
            "    os.close(passed)\n"
            "os.environ['LISTEN_PID'] = str(os.getpid())\n"
            "os.environ['LISTEN_FDS'] = '1'\n"
            "from gemini_task_agent import ctl_server\n"
            f"ctl_server.serve(socket_path=Path({str(sock_path)!r}), idle_timeout=0.35)\n"
        )
        env = {
            **os.environ,
            "GTA_CONFIG": str(cfg_path),
            "GTA_STATE_DIR": str(state_dir),
            "PYTHONPATH": str(Path(__file__).resolve().parents[1] / "src"),
        }
        proc = subprocess.Popen([sys.executable, "-c", script], pass_fds=(fd,), env=env)
        srv.close()

        # 通过 socket 激活路径真实调用一次 ping
        deadline = time.monotonic() + 3.0
        cfg = context.Config(state_dir=state_dir)
        while True:
            try:
                pong = ctl.call(cfg, "ping", timeout=1.0)
                break
            except ctl.CtlError:
                if time.monotonic() > deadline:
                    raise
                time.sleep(0.05)
        assert pong["uid"] == os.getuid()

        # 空闲超时后进程应干净退出，且绝不能删除由 systemd 持有的 socket 文件
        assert proc.wait(timeout=5.0) == 0
        assert sock_path.exists()
        assert sock_path.is_socket()
    finally:
        import shutil

        shutil.rmtree(short_dir, ignore_errors=True)


def test_list_status_stop_via_uds(ctl_env, capsys):
    assert cli.main(["new", "demo"]) == 0
    capsys.readouterr()

    assert cli.main(["list", "--json"]) == 0
    items = json.loads(capsys.readouterr().out)
    assert len(items) == 1
    assert items[0]["name"] == "demo"
    assert items[0]["state"] == "running"

    assert cli.main(["status"]) == 0
    st = capsys.readouterr().out
    assert "bridge : running" in st
    assert "控制套接字未启用" not in st
    assert "demo" in st and "running" in st

    assert cli.main(["stop", "--envs"]) == 0
    assert "环境容器也已停止" in capsys.readouterr().out
    assert ("systemctl_user", ("stop", "gemini-task-bridge.service")) in ctl_env.calls
    assert ("systemctl_user", ("stop", "demo")) in ctl_env.calls


def test_setup_no_restart_preserves_active_legacy_bridge(tmp_path, monkeypatch):
    legacy = tmp_path / "gemini-task-bridge.service"
    legacy.write_text("[Unit]\nDescription=legacy\n")
    agent_home = tmp_path / "agent_home"
    agent_home.mkdir()

    monkeypatch.setattr(setup_cmd, "LEGACY_BRIDGE_UNIT", legacy)
    monkeypatch.setattr(
        setup_cmd,
        "invoking_user",
        lambda: SimpleNamespace(pw_name=pwd.getpwuid(os.getuid()).pw_name),
    )
    monkeypatch.setattr(setup_cmd.Setup, "_agent_home", lambda self: agent_home)

    ran: list[list[str]] = []

    def fake_run(cmd, **_kw):
        ran.append(list(cmd))
        if cmd == ["systemctl", "is-active", "gemini-task-bridge"]:
            return system.Result(0, "active\n", "")
        raise AssertionError(f"意外的系统命令调用: {cmd}")

    monkeypatch.setattr(setup_cmd, "run", fake_run)
    monkeypatch.setattr(
        setup_cmd,
        "systemctl_user",
        lambda *_a, **_kw: pytest.fail("--no-restart 下不应动 user bridge unit"),
    )

    cfg = context.Config(state_dir=tmp_path / "state")
    s = setup_cmd.Setup(cfg, no_restart=True)
    s.ensure_bridge_unit()

    assert legacy.is_file()
    assert ran == [["systemctl", "is-active", "gemini-task-bridge"]]
    assert s.steps[-1].changed is False
    assert "--no-restart" in s.steps[-1].message
    assert not (agent_home / ".config/systemd/user/gemini-task-bridge.service").exists()


def test_legacy_active_bridge_status_and_guard_via_uds(ctl_env, monkeypatch, capsys):
    monkeypatch.setattr(service, "_legacy_bridge_active", lambda: True)

    def inactive_user(_cfg, *args, check=False):
        ctl_env.calls.append(("systemctl_user", tuple(args)))
        if args and args[0] == "is-active":
            return system.Result(3, "inactive\n", "")
        return system.Result(0, "", "")

    monkeypatch.setattr(service, "systemctl_user", inactive_user)

    assert cli.main(["status"]) == 0
    st = capsys.readouterr().out
    assert "bridge : running" in st
    assert "仍以旧版系统服务运行" in st

    assert cli.main(["run", "--bridge-only"]) == 0
    assert "已启动" in capsys.readouterr().out
    assert ("systemctl_user", ("start", "gemini-task-bridge.service")) not in ctl_env.calls

    assert cli.main(["run", "--mode", "mcp", "--bridge-only"]) == 1
    assert "sudo gta setup" in capsys.readouterr().err

    assert cli.main(["stop"]) == 1
    assert "sudo gta setup" in capsys.readouterr().err
