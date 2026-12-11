# gemini-task-agent

给云端 AI（Gemini Task 模式的远程电脑）一条受控的本地执行通道：

- 云端只有 80/443 → 本地 `bridge` 经 Cloudflare Tunnel 暴露；
- `bridge` 验签后反代到 **rootless Podman 长效容器**里的 `execd`；
- 容器有 GPU、有 sway 无头图形环境，AI 自己写命令截图/点击；
- 一个"环境"= 一个容器 + 一组 Ed25519 公钥 + 一个本地端口。

## 安装

```bash
python3 -m venv .venv
. .venv/bin/activate
pip install -e '.[bridge]'
```

## 命令

```bash
sudo gta setup                  # 幂等：建账户、收权限、装 CDI 补丁、构建镜像、装 bridge 服务
sudo gta new proj-a             # 建环境，生成 Ed25519 密钥对并输出私钥路径
gta list                        # 列出环境
sudo gta edit proj-a --cpus 6   # 改属性 / --regenerate-key / --disable
sudo gta run                    # 启动 bridge（顺带启动启用的环境）
gta status                      # bridge + 环境状态（含安装版本漂移提示）
sudo gta stop --envs            # 停止
sudo gta upgrade                # 改完仓库后增量发布并重启 bridge
```

`setup` 每一步都是"先检查再改"，重复执行安全；`new` 失败不会留下半成品（密钥最后落盘）。

## 结构

```
src/gemini_task_agent/
  cli.py          命令入口
  setup_cmd.py    幂等宿主配置
  env_cmd.py      new/list/edit
  service.py      run/status/stop
  upgrade.py      增量发布与版本/源码漂移检测
  keys.py         Ed25519 生成、签名、key_id
  state.py        环境元数据（只含公钥）
  system.py       sudo -u agentdev 执行 podman/systemctl
  bridge/app.py   验签 + 反代 + 审计
```

## 安全边界

- 容器内 root 在宿主只是 `agentdev`；账户无 sudo、无 docker 组；
- 只挂载 `~/projects/<env>` 与缓存卷；
- `bridge` 只绑 127.0.0.1，公网入口靠隧道；
- GPU 透传不是隔离边界，内核/驱动逃逸仍可越界；
- 私钥只写调用者家目录（0600），state 目录中只有公钥。

详见 `docs/BOOTSTRAP.md`（宿主配置细节）与 `docs/CLIENT.md`（云端调用示例）。
