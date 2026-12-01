"""
앱 요청 인증: Firebase ID 토큰 확인.

Caddy가 /api/ai/** 요청을 백엔드를 거치지 않고 AI 서버로 바로 보내므로, AI 서버가 토큰을 직접 확인한다.
AI_FIREBASE_PROJECT_ID를 설정하면 /api/ai/analyze·/api/ai/analyze/pcm·/api/ai/voice-profiles 요청은
`Authorization: Bearer <Firebase ID 토큰>`이 유효해야 하고, 아니면 모델 분석 전에 401로 거부한다.
비워 두면 확인하지 않는다(로컬 개발·테스트).

확인 방법 (Firebase 문서 "Verify ID tokens using a third-party JWT library"):
    - 서명: RS256, 헤더 kid에 맞는 Google 공개 인증서 (CERTS_URL, Cache-Control max-age 동안 캐시)
    - aud = 프로젝트 ID, iss = https://securetoken.google.com/<프로젝트 ID>
    - exp(만료)·iat(발급)·auth_time이 현재 시각과 맞고 sub(=Firebase UID)가 비어 있지 않음
공개 인증서만 쓰므로 서비스 계정 키 같은 비밀값이 필요 없다. 토큰 폐기(revoke) 여부는 확인하지 않는다(서비스 계정 필요).
"""

import json
import logging
import re
import threading
import time
import urllib.request

import jwt
from cryptography.x509 import load_pem_x509_certificate
from fastapi import Header, HTTPException

from app import config

log = logging.getLogger("safepath.auth")

CERTS_URL = "https://www.googleapis.com/robot/v1/metadata/x509/securetoken@system.gserviceaccount.com"
CLOCK_SKEW_SEC = 10        # 서버 시각 오차 허용
CERTS_DEFAULT_MAX_AGE = 3600
CERTS_REFRESH_MIN_SEC = 60  # 모르는 kid가 와도 이 간격 안에서는 인증서를 다시 받지 않는다
CERTS_TIMEOUT_SEC = 5


class AuthError(Exception):
    """토큰 문제(401). code: no_token / invalid_token / expired_token"""

    def __init__(self, code: str, message: str):
        super().__init__(message)
        self.code, self.message = code, message


class CertsUnavailable(Exception):
    """Google 공개 인증서를 받지 못함(503)."""


def fetch_certs() -> tuple[dict[str, str], int]:
    """Google 공개 인증서 {kid: PEM}과 캐시 시간(초)."""
    with urllib.request.urlopen(CERTS_URL, timeout=CERTS_TIMEOUT_SEC) as r:
        certs = json.loads(r.read())
        m = re.search(r"max-age=(\d+)", r.headers.get("Cache-Control", ""))
    return certs, int(m.group(1)) if m else CERTS_DEFAULT_MAX_AGE


class _Certs:
    """kid → 공개키 캐시. 만료됐거나 모르는 kid가 오면 다시 받는다."""

    def __init__(self):
        self._lock = threading.Lock()
        self._keys: dict = {}
        self._expires = 0.0
        self._fetched = 0.0

    def clear(self):
        with self._lock:
            self._keys, self._expires, self._fetched = {}, 0.0, 0.0

    def key(self, kid: str):
        with self._lock:
            now = time.monotonic()
            stale = now >= self._expires
            unknown = kid not in self._keys and now - self._fetched >= CERTS_REFRESH_MIN_SEC
            if stale or unknown:
                try:
                    certs, max_age = fetch_certs()
                    self._keys = {k: load_pem_x509_certificate(pem.encode()).public_key()
                                  for k, pem in certs.items()}
                    self._expires, self._fetched = now + max_age, now
                except Exception as exc:  # 네트워크·형식 오류
                    log.warning("Firebase 공개 인증서를 받지 못함: %s", exc)
                    if not self._keys:
                        raise CertsUnavailable(str(exc)) from exc
                    # 받아 둔 인증서로 계속 확인하고, 잠시 뒤에 다시 받아 본다
                    self._fetched = now
                    if stale:
                        self._expires = now + CERTS_REFRESH_MIN_SEC
            return self._keys.get(kid)


certs = _Certs()


def bearer_token(authorization: str | None) -> str | None:
    """'Bearer <토큰>' → 토큰. 'Bearer' 없이 토큰만 와도 받는다."""
    if not authorization:
        return None
    parts = authorization.split()
    if len(parts) == 2 and parts[0].lower() == "bearer":
        return parts[1]
    return parts[0] if len(parts) == 1 else None


def verify_id_token(token: str, project_id: str) -> dict:
    """Firebase ID 토큰을 확인하고 claims를 돌려준다. 문제가 있으면 AuthError."""
    try:
        header = jwt.get_unverified_header(token)
    except jwt.PyJWTError as exc:
        raise AuthError("invalid_token", "로그인 토큰 형식이 올바르지 않습니다.") from exc
    if header.get("alg") != "RS256" or not header.get("kid"):
        raise AuthError("invalid_token", "로그인 토큰 형식이 올바르지 않습니다.")
    key = certs.key(header["kid"])
    if key is None:
        raise AuthError("invalid_token", "로그인 토큰 서명을 확인할 수 없습니다.")
    try:
        claims = jwt.decode(
            token, key, algorithms=["RS256"], audience=project_id,
            issuer=f"https://securetoken.google.com/{project_id}", leeway=CLOCK_SKEW_SEC,
            options={"require": ["exp", "iat", "sub", "aud", "iss"]},
        )
    except jwt.ExpiredSignatureError as exc:
        raise AuthError("expired_token", "로그인 토큰이 만료되었습니다. 다시 로그인해 주세요.") from exc
    except jwt.PyJWTError as exc:
        raise AuthError("invalid_token", "로그인 토큰이 올바르지 않습니다.") from exc
    sub = claims.get("sub")
    if not isinstance(sub, str) or not sub or len(sub) > 128:
        raise AuthError("invalid_token", "로그인 토큰이 올바르지 않습니다.")
    auth_time = claims.get("auth_time")
    if auth_time is not None and (not isinstance(auth_time, (int, float)) or auth_time > time.time() + CLOCK_SKEW_SEC):
        raise AuthError("invalid_token", "로그인 토큰이 올바르지 않습니다.")
    return claims


def require_user(authorization: str | None = Header(default=None)) -> str | None:
    """FastAPI 의존성. 확인을 켜 두면 Firebase UID, 꺼 두면 None. 실패하면 401(토큰)·503(인증서)."""
    project_id = config.FIREBASE_PROJECT_ID
    if not project_id:
        return None
    try:
        token = bearer_token(authorization)
        if not token:
            raise AuthError("no_token", "로그인 토큰(Authorization)이 필요합니다.")
        return verify_id_token(token, project_id)["sub"]
    except AuthError as exc:
        raise HTTPException(status_code=401, detail={"code": exc.code, "message": exc.message},
                            headers={"WWW-Authenticate": "Bearer"}) from exc
    except CertsUnavailable as exc:
        raise HTTPException(status_code=503, detail={
            "code": "auth_unavailable", "message": "로그인 확인을 잠시 할 수 없습니다. 잠시 후 다시 시도해 주세요."}) from exc
