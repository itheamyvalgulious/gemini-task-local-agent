"""setup：幂等地把宿主配置到可运行状态。

每个 step 都是"先检查、再修改"，重复执行不会产生副作用。
"""

from __future__ import annotations

import os
import pwd
import shutil
import subprocess
import sys
from dataclasses import dataclass
from pathlib import Path

from .context import Config, agent_pw, config_path, invoking_user, require_root, venv_dir
from .system import ensure_agent_dir, run, systemctl_user

CDI_SCRIPT = Path("/usr/local/bin/nvidia-cdi-podman-fix")
CDI_SERVICE = Path("/etc/systemd/system/nvidia-cdi-podman-fix.service")
CDI_PATH_UNIT = Path("/etc/systemd/system/nvidia-cdi-podman-fix.path")
LEGACY_BRIDGE_UNIT = Path("/etc/systemd/system/gemini-task-bridge.service")
DRI_RULE = Path("/etc/udev/rules.d/70-gta-dri.rules")



@dataclass
class Step:
    name: str
    changed: bool
    message: str = ""


class Setup:
    def __init__(
        self,
        cfg: Config,
        dry_run: bool = False,
        editable: bool = False,
        force_venv: bool = False,
        skip_image: bool = False,
        rebuild_image: bool = False,
        build_proxy: str = "",
        apt_mirror: str = "",
        ctl_users: list[str] | None = None,
        no_restart: bool = False,
    ):
        self.cfg = cfg
        self.dry_run = dry_run
        self.editable = editable
        self.force_venv = force_venv
        self.skip_image = skip_image
        self.rebuild_image = rebuild_image
        self.build_proxy = build_proxy or self.cfg.build_proxy
        self.apt_mirror = apt_mirror or self.cfg.apt_mirror
        self.no_restart = no_restart
        users: list[str] = []
        for u in [*cfg.ctl_users, *(ctl_users or []), invoking_user().pw_name]:
            u = (u or "").strip()
            if u and u != "root" and u not in users:
                users.append(u)
        self.ctl_users: tuple[str, ...] = tuple(users)
        self.steps: list[Step] = []

    def record(self, name: str, changed: bool, message: str = "") -> None:
        self.steps.append(Step(name, changed, message))
        tag = "change" if changed else "ok"
        print(f"[{tag:>6}] {name}{(' — ' + message) if message else ''}")

    def _write(self, path: Path, content: str, mode: int = 0o644) -> bool:
        if path.is_file() and path.read_text() == content:
            return False
        if self.dry_run:
            return True
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(content)
        path.chmod(mode)
        return True

    # ------------------------------------------------------------------

    def run_all(self) -> int:
        self.ensure_user()
        self.ensure_linger()
        self.ensure_subids()
        self.ensure_user_manager()
        self.harden_home()
        self.strip_privileged_groups()
        self.ensure_dri_perms()
        self.ensure_state_dirs()
        self.ensure_config()
        self.ensure_cdi_patch()
        self.ensure_venv()
        self.ensure_image()
        self.ensure_bridge_unit()
        self.ensure_ctl_units()
        self.summary()
        return 0

    # ------------------------------------------------------------------

    def ensure_user(self) -> None:
        name = self.cfg.agent_user
        try:
            pwd.getpwnam(name)
            self.record(f"用户 {name}", False, "已存在")
        except KeyError:
            if not self.dry_run:
                run(["useradd", "-m", "-s", "/bin/bash", name], check=True)
            self.record(f"用户 {name}", True, "已创建")

    def ensure_linger(self) -> None:
        name = self.cfg.agent_user
        res = run(["loginctl", "show-user", name, "--property=Linger", "--value"])
        if res.ok and res.out.strip() == "yes":
            self.record("linger", False)
            return
        if not self.dry_run:
            run(["loginctl", "enable-linger", name], check=True)
        self.record("linger", True, "已开启（开机自启容器）")

    def ensure_user_manager(self) -> None:
        from .system import ensure_user_manager

        if self.dry_run:
            self.record("user manager", True, "将启动 user@.service")
            return
        ensure_user_manager(self.cfg)
        self.record("user manager", True, "已启动（systemctl --user 可用）")

    def ensure_subids(self) -> None:
        name = self.cfg.agent_user
        changed = False
        for path, flag in (("/etc/subuid", "--add-subuids"), ("/etc/subgid", "--add-subgids")):
            text = Path(path).read_text() if Path(path).is_file() else ""
            if any(line.split(":")[0] == name for line in text.splitlines()):
                continue
            if not self.dry_run:
                run(["usermod", flag, "100000-165535", name], check=True)
            changed = True
        self.record("subuid/subgid", changed, "" if not changed else "已分配 100000-165535")

    def harden_home(self) -> None:
        user = invoking_user()
        home = Path(user.pw_dir)
        mode = home.stat().st_mode & 0o777
        if mode & 0o007 == 0:
            self.record(f"家目录权限 {home}", False, oct(mode))
            return
        if not self.dry_run:
            home.chmod(mode & ~0o007)
        self.record(f"家目录权限 {home}", True, f"{oct(mode)} -> {oct(mode & ~0o007)}")

    def strip_privileged_groups(self) -> None:
        name = self.cfg.agent_user
        changed = False
        for group in ("sudo", "docker", "wheel"):
            res = run(["getent", "group", group])
            if res.ok and name in res.out.split(":")[-1].split(","):
                if not self.dry_run:
                    run(["gpasswd", "-d", name, group])
                changed = True
        self.record("特权组收口", changed, "已移出 sudo/docker/wheel" if changed else "无")

    def ensure_dri_perms(self) -> None:
        """rootless 容器里的 root 映射到 agentdev，进不了 0660 的 /dev/dri 节点。

        sway/wlroots 的 GBM 需要打开 render node；这里用 udev 把 DRM 节点
        放到 0666（与本机 /dev/nvidia* 现状一致），重启后仍生效。
        """
        content = 'KERNEL=="renderD*", MODE="0666"\nKERNEL=="card[0-9]*", MODE="0666"\n'
        changed = self._write(DRI_RULE, content)
        applied_now = False
        for node in ("/dev/dri/renderD129", "/dev/dri/card1"):
            p = Path(node)
            if p.is_file() and p.stat().st_mode & 0o777 != 0o666:
                applied_now = True
                if not self.dry_run:
                    p.chmod(0o666)
        if changed and not self.dry_run:
            run(["udevadm", "control", "--reload-rules"])
            run(["udevadm", "trigger", "--subsystem-match=drm"])
        self.record("DRM 节点权限", changed or applied_now,
                    "0666，agentdev 容器可打开 GPU render node" if (changed or applied_now) else "已是 0666")

    def _ensure_ctl_dir_perms(self) -> bool:
        d = self.cfg.ctl_dir
        has_setfacl = bool(shutil.which("setfacl"))
        has_getfacl = bool(shutil.which("getfacl"))
        if self.dry_run:
            if not d.is_dir():
                return True
            if has_setfacl and has_getfacl:
                acl = run(["getfacl", "-p", "-c", str(d)]).out
                return any(f"user:{u}:--x" not in acl for u in self.ctl_users)
            return False

        before_mode = d.stat().st_mode & 0o777
        before_acl = run(["getfacl", "-p", "-c", str(d)]).out if has_getfacl else ""
        shutil.chown(d, user=self.cfg.agent_user)
        if has_setfacl:
            d.chmod(0o700)
            run(["setfacl", "-b", str(d)], check=True)
            for u in self.ctl_users:
                run(["setfacl", "-m", f"u:{u}:x", str(d)], check=True)
        else:
            d.chmod(0o755)
        after_mode = d.stat().st_mode & 0o777
        after_acl = run(["getfacl", "-p", "-c", str(d)]).out if has_getfacl else ""
        return before_mode != after_mode or before_acl != after_acl

    def ensure_state_dirs(self) -> None:
        name = self.cfg.agent_user
        changed = False
        for d in (self.cfg.state_dir, self.cfg.envs_dir, self.cfg.bridge_dir, self.cfg.ctl_dir):
            if d.is_dir():
                continue
            if not self.dry_run:
                d.mkdir(parents=True, exist_ok=True)
                shutil.chown(d, user=name)
                if d == self.cfg.bridge_dir:
                    d.chmod(0o750)
                elif d == self.cfg.ctl_dir:
                    d.chmod(0o700)
                else:
                    d.chmod(0o755)
            changed = True
        changed |= self._ensure_ctl_dir_perms()
        self.record("状态目录", changed, str(self.cfg.state_dir))

    def ensure_config(self) -> None:
        ctl_users_toml = ", ".join(f'"{u}"' for u in self.ctl_users)
        text = (
            f'agent_user = "{self.cfg.agent_user}"\n'
            f'image = "{self.cfg.image}"\n'
            f'bridge_host = "{self.cfg.bridge_host}"\n'
            f"bridge_port = {self.cfg.bridge_port}\n"
            f'cpus = "{self.cfg.cpus}"\n'
            f'memory = "{self.cfg.memory}"\n'
            f"pids = {self.cfg.pids}\n"
            f'render_node = "{self.cfg.render_node}"\n'
            f'build_proxy = "{self.cfg.build_proxy}"\n'
            f'apt_mirror = "{self.cfg.apt_mirror}"\n'
            f'tunnel_name = "{self.cfg.tunnel_name}"\n'
            f'tunnel_hostname = "{self.cfg.tunnel_hostname}"\n'
            f'tunnel_id = "{self.cfg.tunnel_id}"\n'
            f'tunnel_mode = "{self.cfg.tunnel_mode}"\n'
            f'tunnel_proxy = "{self.cfg.tunnel_proxy}"\n'
            f'service_mode = "{self.cfg.service_mode}"\n'
            f"ctl_users = [{ctl_users_toml}]\n"
        )
        self.record(f"配置 {config_path()}", self._write(config_path(), text))

    def ensure_cdi_patch(self) -> None:
        if not shutil.which("nvidia-smi"):
            self.record("CDI 补丁", False, "未检测到 NVIDIA，跳过")
            return
        script = Path(__file__).with_name("data").joinpath("nvidia-cdi-podman-fix").read_text()
        changed = self._write(CDI_SCRIPT, script, 0o755)
        changed |= self._write(
            CDI_SERVICE,
            "[Unit]\nDescription=Patch NVIDIA CDI spec for podman 4.9\n"
            "After=nvidia-cdi-refresh.service\n\n[Service]\nType=oneshot\n"
            f"ExecStart={CDI_SCRIPT}\n",
        )
        changed |= self._write(
            CDI_PATH_UNIT,
            "[Unit]\nDescription=Re-patch NVIDIA CDI spec whenever it changes\n\n"
            f"[Path]\nPathChanged=/var/run/cdi/nvidia.yaml\nPathChanged=/etc/cdi/nvidia.yaml\n\n"
            "[Install]\nWantedBy=paths.target\n",
        )
        if changed and not self.dry_run:
            run(["systemctl", "daemon-reload"])
            run(["systemctl", "enable", "--now", "nvidia-cdi-podman-fix.path"])
            run(["systemctl", "start", "nvidia-cdi-podman-fix.service"])
        self.record("CDI 补丁", changed)

    def ensure_venv(self) -> None:
        # 默认"复制安装"：bridge 的 venv 自包含，仓库移动/删除不影响服务，
        # 也不要求 agent_user 能读仓库目录。--editable 仅供开发调试。
        from . import upgrade

        venv = venv_dir()
        src_root = Path(__file__).resolve().parents[2]
        mode = "editable" if self.editable else "copy"
        if venv.is_dir() and not self.force_venv:
            info = upgrade.read_build_info(venv)
            sp = upgrade.site_packages(venv)
            eff_mode = "editable" if (info.get("mode") == "editable" or self.editable) else mode
            if info.get("mode") == "editable" or self.editable:
                has_ctl = (Path(info.get("source") or src_root) / "src/gemini_task_agent/ctl_server.py").is_file()
            else:
                has_ctl = sp is not None and (sp / "gemini_task_agent/ctl_server.py").is_file()
            stale = upgrade.drift(self.cfg)["stale"]
            if not stale and has_ctl:
                self.record("bridge venv", False, f"{venv} ({eff_mode})")
                return
            if self.dry_run:
                self.record("bridge venv", True, f"将增量更新 ({eff_mode})")
                return
            inc_args = [
                str(venv / "bin/pip"), "install", "-q",
                "--no-deps", "--force-reinstall", "--upgrade",
            ]
            if eff_mode == "editable":
                inc_args.append("-e")
            inc_args.append(f"{src_root}[bridge]")
            res = run(inc_args)
            if not res.ok:
                raise RuntimeError(f"bridge venv 增量更新失败:\n{res.err.strip()}")
            upgrade.record_build(venv, src_root, mode=eff_mode)
            self.record("bridge venv", True, f"{venv} (已增量更新)")
            return
        if self.dry_run:
            self.record("bridge venv", True, f"将重建 ({mode})")
            return
        if venv.is_dir():
            shutil.rmtree(venv)
        venv.parent.mkdir(parents=True, exist_ok=True)
        run(["python3", "-m", "venv", str(venv)], check=True)
        args = [str(venv / "bin/pip"), "install", "-q"]
        if self.editable:
            args.append("-e")
        args.append(f"{src_root}[bridge]")
        res = run(args)
        if not res.ok:
            print(res.err, file=sys.stderr)
        else:
            upgrade.record_build(venv, src_root, mode=mode)
        self.record("bridge venv", True, f"{venv} ({mode})")

    def ensure_image(self) -> None:
        """用 agent_user 身份构建 agent-dev 镜像（rootless 存储按用户隔离）。"""
        from .system import as_agent

        tag = self.cfg.image
        if self.skip_image:
            self.record(f"镜像 {tag}", False, "按参数跳过")
            return

        if not self.dry_run and as_agent(self.cfg, ["podman", "image", "exists", tag]).ok and not self.rebuild_image:
            self.record(f"镜像 {tag}", False, "已存在")
            return

        src = Path(__file__).resolve().parents[2] / "image"
        if not src.is_dir():
            self.record(f"镜像 {tag}", False, f"缺少构建目录 {src}")
            return

        if self.dry_run:
            self.record(f"镜像 {tag}", True, f"将由 {self.cfg.agent_user} 构建")
            return

        # 复制到 agent_user 可读的临时目录，避免仓库在私有家目录下时构建失败
        import tempfile

        tmp = Path(tempfile.mkdtemp(prefix="gta-build-"))
        try:
            # agent_user 需要能进入构建上下文，临时目录本身必须是 755（mkdtemp 默认 700）
            tmp.chmod(0o755)
            ctx = tmp / "image"
            shutil.copytree(src, ctx)
            for root, dirs, files in os.walk(ctx):
                Path(root).chmod(0o755)
                for d in dirs:
                    (Path(root) / d).chmod(0o755)
                for f in files:
                    (Path(root) / f).chmod(0o644)

            build_cmd = ["podman", "build", "--network=host", "-t", tag]
            if self.apt_mirror:
                build_cmd += ["--build-arg", f"APT_MIRROR={self.apt_mirror}"]
            build_cmd.append(str(ctx))

            extra_env = {}
            if self.build_proxy:
                extra_env = {
                    "http_proxy": self.build_proxy,
                    "https_proxy": self.build_proxy,
                    "HTTP_PROXY": self.build_proxy,
                    "HTTPS_PROXY": self.build_proxy,
                    "no_proxy": "localhost,127.0.0.1",
                }
            res = as_agent(self.cfg, build_cmd, extra_env=extra_env, stream=True)
        finally:
            shutil.rmtree(tmp, ignore_errors=True)
        if not res.ok:
            print(res.err, file=sys.stderr)
            raise RuntimeError(f"镜像 {tag} 构建失败，setup 中止")
        self.record(f"镜像 {tag}", True, "已构建")

    def _agent_home(self) -> Path:
        if (pw := agent_pw(self.cfg)) is not None:
            return Path(pw.pw_dir)
        return Path("/home") / self.cfg.agent_user

    def _write_agent_unit(self, path: Path, content: str) -> bool:
        if path.is_file() and path.read_text() == content:
            if not self.dry_run and (pw := agent_pw(self.cfg)) is not None:
                path.chmod(0o644)
                shutil.chown(path, user=pw.pw_name, group=pw.pw_gid)
            return False
        if self.dry_run:
            return True
        ensure_agent_dir(self.cfg, path.parent)
        path.write_text(content)
        path.chmod(0o644)
        if (pw := agent_pw(self.cfg)) is not None:
            shutil.chown(path, user=pw.pw_name, group=pw.pw_gid)
        return True

    def ensure_bridge_unit(self) -> None:
        migrated = False
        was_active = False
        if LEGACY_BRIDGE_UNIT.is_file():
            was_active = run(["systemctl", "is-active", "gemini-task-bridge"]).out.strip() == "active"
            if was_active and self.no_restart:
                self.record(
                    "bridge 服务",
                    False,
                    "保持旧版系统服务运行（--no-restart，不中断在用环境；空闲后再跑 sudo gta setup 完成迁移）",
                )
                return
            if not self.dry_run:
                run(["systemctl", "disable", "--now", "gemini-task-bridge"])
                LEGACY_BRIDGE_UNIT.unlink(missing_ok=True)
                run(["systemctl", "daemon-reload"])
            migrated = True

        mounts = ""
        if self.editable:
            mounts = f"RequiresMountsFor={Path(__file__).resolve().parents[2]}\n"
        text = (
            "[Unit]\nDescription=Gemini Task bridge\nAfter=network-online.target\n"
            f"{mounts}\n"
            "[Service]\nType=simple\n"
            f"Environment=GTA_CONFIG={config_path()}\n"
            f"ExecStart={venv_dir()}/bin/python -m gemini_task_agent.bridge\n"
            "Restart=on-failure\nRestartSec=2\n\n"
            "[Install]\nWantedBy=default.target\n"
        )
        user_unit = self._agent_home() / ".config/systemd/user/gemini-task-bridge.service"
        changed = self._write_agent_unit(user_unit, text)
        if not self.dry_run:
            enabled = systemctl_user(self.cfg, "is-enabled", "gemini-task-bridge.service").ok
            if changed or migrated or not enabled:
                systemctl_user(self.cfg, "daemon-reload", check=True)
                systemctl_user(self.cfg, "enable", "gemini-task-bridge.service", check=True)
            if was_active:
                systemctl_user(self.cfg, "start", "gemini-task-bridge.service", check=True)
            elif changed and not self.no_restart:
                systemctl_user(self.cfg, "try-restart", "gemini-task-bridge.service")
        msg = "user systemd（已从系统服务迁移）" if migrated else "user systemd"
        self.record("bridge 服务", changed or migrated, msg)

    def ensure_ctl_units(self) -> None:
        unit_dir = self._agent_home() / ".config/systemd/user"
        sock_unit = unit_dir / "gta-ctl.socket"
        svc_unit = unit_dir / "gta-ctl.service"

        sock_text = (
            "[Unit]\nDescription=Gemini Task local control socket\n\n"
            "[Socket]\n"
            f"ListenStream={self.cfg.ctl_socket}\n"
            "SocketMode=0666\n"
            "RemoveOnStop=yes\n\n"
            "[Install]\nWantedBy=sockets.target\n"
        )
        svc_text = (
            "[Unit]\nDescription=Gemini Task local control daemon\n"
            "Requires=gta-ctl.socket\n"
            "After=gta-ctl.socket\n\n"
            "[Service]\nType=simple\n"
            f"Environment=GTA_CONFIG={config_path()}\n"
            f"ExecStart={venv_dir()}/bin/python -m gemini_task_agent.ctl_server\n"
            "TimeoutStopSec=10\n"
        )
        sock_changed = self._write_agent_unit(sock_unit, sock_text)
        svc_changed = self._write_agent_unit(svc_unit, svc_text)
        if not self.dry_run:
            sock_active = systemctl_user(self.cfg, "is-active", "gta-ctl.socket").out.strip() == "active"
            sock_enabled = systemctl_user(self.cfg, "is-enabled", "gta-ctl.socket").ok
            if sock_changed or svc_changed or not sock_active or not sock_enabled:
                systemctl_user(self.cfg, "daemon-reload", check=True)
                systemctl_user(self.cfg, "enable", "--now", "gta-ctl.socket", check=True)
            if sock_changed:
                systemctl_user(self.cfg, "restart", "gta-ctl.socket", check=True)
            if svc_changed and not self.no_restart:
                systemctl_user(self.cfg, "try-restart", "gta-ctl.service")
        self.record("本地控制套接字", sock_changed or svc_changed, str(self.cfg.ctl_socket))

    def summary(self) -> None:
        changed = sum(1 for s in self.steps if s.changed)
        print(f"\n完成：{len(self.steps)} 项检查，{changed} 项变更。")
        if any(s.changed for s in self.steps):
            print("接下来：gta new <name>  然后  gta run")


def cmd_setup(cfg: Config, args) -> int:
    if not args.dry_run:
        require_root("gta setup")
    setup = Setup(
        cfg,
        dry_run=args.dry_run,
        editable=getattr(args, "editable", False),
        force_venv=getattr(args, "force_venv", False),
        skip_image=getattr(args, "skip_image", False),
        rebuild_image=getattr(args, "rebuild_image", False),
        build_proxy=getattr(args, "build_proxy", "") or "",
        apt_mirror=getattr(args, "apt_mirror", "") or "",
        ctl_users=getattr(args, "ctl_user", []) or [],
        no_restart=getattr(args, "no_restart", False),
    )
    return setup.run_all()
