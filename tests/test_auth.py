"""앱 요청 Firebase ID 토큰 확인 (app/auth.py). 테스트용 키로 서명한 토큰과 그 인증서를 Google 인증서 대신 쓴다."""

import datetime as dt
import os
import time

os.environ["AI_LOAD_MODELS"] = "0"

import jwt  # noqa: E402
import pytest  # noqa: E402
from cryptography import x509  # noqa: E402
from cryptography.hazmat.primitives import hashes, serialization  # noqa: E402
from cryptography.hazmat.primitives.asymmetric import rsa  # noqa: E402
from cryptography.x509.oid import NameOID  # noqa: E402
from fastapi.testclient import TestClient  # noqa: E402

from app import auth, config  # noqa: E402
from app.main import app  # noqa: E402

PROJECT = "safepath-test"
PCM = bytes(24000 * 2)


def make_key_and_cert():
    key = rsa.generate_private_key(public_exponent=65537, key_size=2048)
    name = x509.Name([x509.NameAttribute(NameOID.COMMON_NAME, "securetoken.system.gserviceaccount.com")])
    now = dt.datetime.now(dt.timezone.utc)
    cert = (x509.CertificateBuilder().subject_name(name).issuer_name(name).public_key(key.public_key())
            .serial_number(1).not_valid_before(now - dt.timedelta(days=1)).not_valid_after(now + dt.timedelta(days=1))
            .sign(key, hashes.SHA256()))
    return key, cert.public_bytes(serialization.Encoding.PEM).decode()


KEY, CERT = make_key_and_cert()
OTHER_KEY, _ = make_key_and_cert()


def token(key=KEY, kid="k1", alg="RS256", **override):
    now = int(time.time())
    claims = {"iss": f"https://securetoken.google.com/{PROJECT}", "aud": PROJECT, "sub": "uid-123",
              "iat": now - 10, "exp": now + 3600, "auth_time": now - 10}
    claims.update(override)
    claims = {k: v for k, v in claims.items() if v is not None}
    return jwt.encode(claims, key, algorithm=alg, headers={"kid": kid})


def bearer(t):
    return {"Authorization": f"Bearer {t}"}


@pytest.fixture
def google(monkeypatch):
    """Google 인증서 서버 대신. fetches: 받은 횟수, certs: 돌려줄 인증서, fail: True면 오류."""
    state = {"fetches": 0, "certs": {"k1": CERT}, "fail": False}

    def fetch():
        state["fetches"] += 1
        if state["fail"]:
            raise OSError("network down")
        return dict(state["certs"]), 3600

    monkeypatch.setattr(auth, "fetch_certs", fetch)
    monkeypatch.setattr(config, "FIREBASE_PROJECT_ID", PROJECT)
    monkeypatch.setattr(config, "BACKEND_URL", None)
    auth.certs.clear()
    yield state
    auth.certs.clear()


def analyze(c, headers=None):
    return c.post("/api/ai/analyze/pcm", content=PCM, headers=headers or {})


def test_valid_token_is_accepted(google):
    with TestClient(app) as c:
        assert analyze(c, bearer(token())).status_code == 200
        r = c.post("/api/ai/analyze", files={"file": ("voice_1.wav", b"RIFF0000", "audio/wav")},
                   headers=bearer(token()))
        assert r.status_code == 200
        r = c.post("/api/ai/voice-profiles", files={"file": ("enroll.wav", b"RIFF0000", "audio/wav")},
                   headers=bearer(token()))
        assert r.status_code == 200


def test_missing_token_is_rejected_on_every_app_api(google):
    with TestClient(app) as c:
        responses = [
            analyze(c),
            c.post("/api/ai/analyze", files={"file": ("voice_1.wav", b"RIFF0000", "audio/wav")}),
            c.post("/api/ai/voice-profiles", files={"file": ("enroll.wav", b"RIFF0000", "audio/wav")}),
        ]
    for r in responses:
        assert r.status_code == 401
        assert r.json()["detail"]["code"] == "no_token"
        assert r.headers["WWW-Authenticate"] == "Bearer"


@pytest.mark.parametrize("bad, code", [
    (lambda: token(exp=int(time.time()) - 60), "expired_token"),
    (lambda: token(key=OTHER_KEY), "invalid_token"),                     # 다른 키로 서명(위조)
    (lambda: token(aud="other-project"), "invalid_token"),                # 다른 Firebase 프로젝트
    (lambda: token(iss="https://securetoken.google.com/other"), "invalid_token"),
    (lambda: token(sub=""), "invalid_token"),
    (lambda: token(sub=None), "invalid_token"),
    (lambda: token(iat=int(time.time()) + 600), "invalid_token"),         # 미래에 발급
    (lambda: token(auth_time=int(time.time()) + 600), "invalid_token"),
    (lambda: token(kid="unknown"), "invalid_token"),
    (lambda: token(key="s" * 32, alg="HS256"), "invalid_token"),          # 알고리즘 바꿔치기
    (lambda: "not-a-jwt", "invalid_token"),
])
def test_bad_tokens_are_rejected(google, bad, code):
    with TestClient(app) as c:
        r = analyze(c, bearer(bad()))
    assert r.status_code == 401
    assert r.json()["detail"]["code"] == code


def test_token_without_bearer_prefix_is_accepted(google):
    with TestClient(app) as c:
        assert analyze(c, {"Authorization": token()}).status_code == 200


def test_rejected_before_analysis(google, monkeypatch):
    called = []

    async def fake_run_analysis(*args, **kwargs):
        called.append(1)
        return {}

    monkeypatch.setattr("app.main.run_analysis", fake_run_analysis)
    with TestClient(app) as c:
        assert analyze(c, bearer(token(key=OTHER_KEY))).status_code == 401
        c.post("/api/ai/analyze", files={"file": ("voice_1.wav", b"RIFF0000", "audio/wav")})
    assert called == []


def test_certs_are_cached(google):
    with TestClient(app) as c:
        for _ in range(5):
            assert analyze(c, bearer(token())).status_code == 200
    assert google["fetches"] == 1


def test_new_kid_triggers_refetch_but_not_too_often(google, monkeypatch):
    with TestClient(app) as c:
        assert analyze(c, bearer(token())).status_code == 200
        google["certs"] = {"k1": CERT, "k2": CERT}  # Google이 키를 교체
        monkeypatch.setattr(auth, "CERTS_REFRESH_MIN_SEC", 0)
        assert analyze(c, bearer(token(kid="k2"))).status_code == 200
        assert google["fetches"] == 2
        monkeypatch.setattr(auth, "CERTS_REFRESH_MIN_SEC", 3600)
        for _ in range(3):  # 모르는 kid가 계속 와도 다시 받지 않는다
            assert analyze(c, bearer(token(kid="k3"))).status_code == 401
    assert google["fetches"] == 2


def test_certs_unavailable_is_503(google):
    google["fail"] = True
    with TestClient(app) as c:
        r = analyze(c, bearer(token()))
    assert r.status_code == 503
    assert r.json()["detail"]["code"] == "auth_unavailable"


def test_keeps_old_certs_when_refresh_fails(google, monkeypatch):
    with TestClient(app) as c:
        assert analyze(c, bearer(token())).status_code == 200
        google["fail"] = True
        auth.certs._expires = 0  # 캐시 만료
        assert analyze(c, bearer(token())).status_code == 200


def test_no_project_id_means_no_check(monkeypatch):
    monkeypatch.setattr(config, "FIREBASE_PROJECT_ID", None)
    with TestClient(app) as c:
        assert analyze(c).status_code == 200


def test_route_status_does_not_need_app_token(google):
    with TestClient(app) as c:
        r = c.post("/api/ai/route-status", json={"sessionId": "s1", "deviated": False})
    assert r.status_code == 200


def test_pcm_can_be_disabled(google, monkeypatch):
    monkeypatch.setattr(config, "PCM_ENABLED", False)
    with TestClient(app) as c:
        assert analyze(c, bearer(token())).status_code == 404
        assert analyze(c).status_code == 404  # 토큰 확인 전에 404
    assert google["fetches"] == 0
