"""用真实的 quadlet 生成器校验模板：防止再出现 podman 版本不支持的 key。

podman 4.9 的 Quadlet 不认 [Container] 下的 Memory=，必须走 PodmanArgs。
"""

import os
import shutil
import subprocess
import sys

import pytest

from gemini_task_agent.env_cmd import render_unit
from gemini_task_agent.state import Environment, Key

QUADLET = shutil.which("quadlet") or "/usr/libexec/podman/quadlet"


@pytest.mark.skipif(not os.path.exists(QUADLET), reason="quadlet 不可用")
def test_template_is_accepted_by_quadlet(tmp_path):
    env = Environment(
        name="t1",
        image="localhost/agent-dev:latest",
        container="gta-t1",
        port=44801,
        project_dir=str(tmp_path / "proj"),
        cpus="6",
        memory="12g",
        pids=4096,
    )
    env.keys = [Key(id="k", public_key="x", created_at="")]
    home = tmp_path / "home"
    unit_dir = home / ".config/containers/systemd"
    unit_dir.mkdir(parents=True)
    (unit_dir / "t1.container").write_text(render_unit(env, "sha256:a:b:c"))

    # 生成器靠 argv[0] 判断 user 模式，所以用符号链接名
    gen = tmp_path / "podman-user-generator"
    gen.symlink_to(QUADLET)
    out = tmp_path / "out"
    for sub in ("normal", "early", "late"):
        (out / sub).mkdir(parents=True)

    proc = subprocess.run(
        [str(gen), str(out / "normal"), str(out / "early"), str(out / "late")],
        capture_output=True,
        text=True,
        env={**os.environ, "HOME": str(home), "XDG_CONFIG_HOME": str(home / ".config")},
    )
    assert proc.returncode == 0, proc.stderr
    assert (out / "normal/t1.service").is_file(), proc.stderr


def test_disable_removes_install_section(tmp_path):
    env = Environment(name="t2", image="i", container="c", port=1, project_dir=str(tmp_path))
    assert "[Install]" in render_unit(env, "tok")
    assert "[Install]" not in render_unit(env, "tok", install=False)
