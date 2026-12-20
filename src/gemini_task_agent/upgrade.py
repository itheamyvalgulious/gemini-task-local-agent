"""升级已安装的 bridge：只改仓库，装过去的那份重新发布。

原则：仓库是唯一源码；/opt/.../venv 里的是构建产物，永远不手改。
`gta upgrade` 做三件事：
  1. 把当前仓库以"复制安装"覆盖到系统 venv（--no-deps，几秒）
  2. 记录 build.json（源码路径、版本、git commit、时间）
  3. 重启 bridge
"""

from __future__ import annotations

import json
import os
import subprocess
import time
from pathlib import Path

from .context import Config, agent_pw, require_root, venv_dir
from .system import run, systemctl_system, systemctl_user


def repo_root() -> Path:
    return Path(__file__).resolve().parents[2]


def site_packages(venv: Path) -> Path | None:
    hits = sorted(venv.glob("lib/python*/site-packages"))
    return hits[0] if hits else None


def installed_version(venv: Path) -> str | None:
    sp = site_packages(venv)
    if sp is None:
        return None
    import importlib.metadata

    for dist in importlib.metadata.distributions(path=[str(sp)]):
        if dist.metadata["Name"] == "gemini-task-agent":
            return dist.version
    return None


def build_info_path(venv: Path) -> Path:
    return venv.parent / "build.json"


def read_build_info(venv: Path) -> dict:
    p = build_info_path(venv)
    if not p.is_file():
        return {}
    try:
        return json.loads(p.read_text())
    except Exception:
        return {}


def source_hash(src: Path) -> str:
    """源码内容哈希：用于发现"改了仓库但忘了 upgrade"。"""
    import hashlib

    h = hashlib.sha256()
    root = src / "src"
    for f in sorted(root.rglob("*.py")):
        h.update(str(f.relative_to(src)).encode())
        h.update(f.read_bytes())
    return h.hexdigest()[:16]


def git_commit(path: Path) -> str | None:
    res = run(["git", "-C", str(path), "rev-parse", "--short", "HEAD"])
    return res.out.strip() if res.ok else None


def record_build(venv: Path, src: Path, *, mode: str) -> None:
    from . import __version__

    info = {
        "version": __version__,
        "source": str(src),
        "mode": mode,
        "git": git_commit(src),
        "source_hash": source_hash(src),
        "installed_at": time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime()),
    }
    p = build_info_path(venv)
    p.parent.mkdir(parents=True, exist_ok=True)
    p.write_text(json.dumps(info, ensure_ascii=False, indent=2) + "\n")


def cmd_upgrade(cfg: Config, args) -> int:
    venv = venv_dir()
    if not venv.is_dir():
        raise SystemExit(f"没有安装目录 {venv}，先跑 sudo gta setup")

    # root 或 venv 可写即可（测试环境用 GTA_VENV 指向可写目录）
    if os.geteuid() != 0 and not os.access(venv.parent, os.W_OK):
        raise SystemExit(f"{venv} 不可写，请用 sudo 运行。")

    src = Path(args.repo).resolve() if args.repo else repo_root()
    pip = venv / "bin/pip"
    res = run([
        str(pip), "install", "-q",
        "--no-deps", "--force-reinstall", "--upgrade",
        f"{src}[bridge]",
    ])
    if not res.ok:
        print(res.err)
        return 1
    record_build(venv, src, mode="copy")

    if not args.no_restart:
        legacy = Path("/etc/systemd/system/gemini-task-bridge.service")
        pw = agent_pw(cfg)
        if legacy.is_file():
            print("⚠ 检测到旧版系统服务 /etc/systemd/system/gemini-task-bridge.service，建议运行一次 sudo gta setup 迁移为免 root 模式")
            systemctl_system("restart", "gemini-task-bridge")
        elif os.geteuid() == 0 or (pw is not None and os.geteuid() == pw.pw_uid):
            systemctl_user(cfg, "restart", "gemini-task-bridge.service", check=True)
            systemctl_user(cfg, "try-restart", "gta-ctl.service")
        else:
            from . import ctl

            ctl.call(cfg, "service_restart", {"unit": "gemini-task-bridge"})

    info = read_build_info(venv)
    print(f"已更新 {venv}")
    print(f"  版本   : {installed_version(venv) or info.get('version')}")
    print(f"  源码   : {info.get('source')}")
    print(f"  commit : {info.get('git') or '(非 git 仓库)'}")
    print("  bridge : " + ("已重启" if not args.no_restart else "未重启"))
    return 0


def drift(cfg: Config) -> dict:
    """返回安装状态，供 status 提示。"""
    venv = venv_dir()
    info = read_build_info(venv)
    current = None
    if info.get("source") and Path(info["source"]).is_dir():
        current = source_hash(Path(info["source"]))
    return {
        "installed": installed_version(venv),
        "built": info.get("version"),
        "source": info.get("source"),
        "git": info.get("git"),
        "stale": bool(current and info.get("source_hash") and current != info["source_hash"]),
    }
