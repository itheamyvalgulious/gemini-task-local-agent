from gemini_task_agent import keys


def test_sign_and_verify_roundtrip():
    priv, pub = keys.new_keypair()
    body = b'{"command":"echo hi"}'
    headers = keys.sign_request(priv, "POST", "/e/demo/command", body)
    message = keys.canonical("POST", "/e/demo/command", headers["X-Timestamp"], headers["X-Nonce"], body)
    keys.load_public(pub).verify(keys.b64d(headers["X-Sig"]), message)


def test_tampered_body_fails():
    import pytest

    priv, pub = keys.new_keypair()
    headers = keys.sign_request(priv, "POST", "/e/demo/command", b"original")
    message = keys.canonical("POST", "/e/demo/command", headers["X-Timestamp"], headers["X-Nonce"], b"tampered")
    with pytest.raises(Exception):
        keys.load_public(pub).verify(keys.b64d(headers["X-Sig"]), message)


def test_key_id_stable():
    _, pub = keys.new_keypair()
    a = keys.key_id(pub, "demo", ts=0)
    b = keys.key_id(pub, "demo", ts=0)
    assert a == b
    assert a.startswith("demo-19700101-")
