import hashlib

from gemini_task_agent.env_cmd import fix_token_verifier, generate_token


class _Cfg:
    def __init__(self, state):
        self.state_dir = state

    @property
    def envs_dir(self):
        return self.state_dir / "envs"


def test_generate_token_verifier_is_sha256_of_plain(tmp_path):
    cfg = _Cfg(tmp_path)
    verifier = generate_token(cfg, "demo")
    plain = (tmp_path / "envs/demo/token").read_text().strip()
    parts = verifier.split(":")
    assert parts[0] == "sha256" and len(parts) == 4
    assert parts[3] == hashlib.sha256(plain.encode()).hexdigest()


def test_fix_token_verifier_repairs_old_formula(tmp_path):
    cfg = _Cfg(tmp_path)
    verifier = generate_token(cfg, "demo")
    plain = (tmp_path / "envs/demo/token").read_text().strip()
    # 模拟旧版错误公式
    _, kid, nonce, _ = verifier.split(":")
    bad = hashlib.sha256((nonce + plain).encode()).hexdigest()
    (tmp_path / "envs/demo/token.verifier").write_text(f"sha256:{kid}:{nonce}:{bad}\\n")

    fixed = fix_token_verifier(cfg, "demo")
    assert fixed.split(":")[3] == hashlib.sha256(plain.encode()).hexdigest()
    assert fixed.split(":")[1:3] == [kid, nonce]  # kid/nonce 保留
