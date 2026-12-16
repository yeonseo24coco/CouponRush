"""회원가입, 로그인, 로그아웃.

- 비밀번호는 scrypt로 해시해서 저장한다.
- 로그인하면 임의의 세션 토큰을 HttpOnly 쿠키로 주고, DB에는 토큰의 SHA-256만 둔다.
  worker가 여러 개여도 같은 DB를 보므로 어느 worker가 받아도 로그인 상태가 같다.
"""

import hashlib
import secrets
from datetime import datetime, timedelta, timezone

from fastapi import APIRouter, HTTPException, Request, Response
from pydantic import BaseModel, Field, field_validator
from sqlalchemy import delete
from sqlalchemy.exc import IntegrityError

from app.config import settings
from app.database import SessionLocal
from app.models import LoginSession, User

COOKIE = "cr_session"
SESSION_TTL = timedelta(days=7)
SCRYPT = {"n": 2**14, "r": 8, "p": 1, "dklen": 32}

router = APIRouter(prefix="/api/auth", tags=["auth"])


class LoginRequest(BaseModel):
    username: str = Field(max_length=100)
    password: str = Field(max_length=200)

    @field_validator("username")
    @classmethod
    def lowercase(cls, value: str) -> str:
        return value.strip().lower()


class SignupRequest(LoginRequest):
    username: str = Field(pattern=r"^\s*[A-Za-z0-9_.-]{3,30}\s*$")
    password: str = Field(min_length=8, max_length=200)


class Me(BaseModel):
    username: str


def hash_password(password: str) -> str:
    salt = secrets.token_bytes(16)
    digest = hashlib.scrypt(password.encode(), salt=salt, **SCRYPT)
    return f"{salt.hex()}${digest.hex()}"


def check_password(password: str, stored: str) -> bool:
    salt, expected = stored.split("$")
    digest = hashlib.scrypt(password.encode(), salt=bytes.fromhex(salt), **SCRYPT)
    return secrets.compare_digest(digest.hex(), expected)


# 없는 아이디로 로그인해도 같은 계산을 해서, 응답 시간으로 가입 여부를 짐작하기 어렵게 한다.
_DUMMY_HASH = hash_password(secrets.token_hex(8))


def _token_hash(token: str) -> str:
    return hashlib.sha256(token.encode()).hexdigest()


def _as_utc(value: datetime) -> datetime:
    return value if value.tzinfo else value.replace(tzinfo=timezone.utc)


def _start_session(response: Response, username: str) -> None:
    token = secrets.token_urlsafe(32)
    now = datetime.now(timezone.utc)
    with SessionLocal() as db:
        db.execute(delete(LoginSession).where(LoginSession.expires_at < now))
        db.add(LoginSession(token_hash=_token_hash(token), username=username, expires_at=now + SESSION_TTL))
        db.commit()
    response.set_cookie(COOKIE, token, max_age=int(SESSION_TTL.total_seconds()), httponly=True, samesite="lax", path="/")


def current_username(request: Request) -> str:
    """로그인한 사용자 아이디. 로그인하지 않았으면 401."""
    token = request.cookies.get(COOKIE)
    if token:
        with SessionLocal() as db:
            session = db.get(LoginSession, _token_hash(token))
            if session is not None and _as_utc(session.expires_at) > datetime.now(timezone.utc):
                return session.username
    raise HTTPException(401, detail="LOGIN_REQUIRED")


def issuing_user(request: Request, requested: str | None) -> str:
    """쿠폰을 받을 사람. 요청 본문의 user_id는 관리자 토큰이 있을 때만 쓴다 (부하 시험, 장애 시연)."""
    token = request.headers.get("x-admin-token", "")
    if token:
        if not settings.admin_token or not secrets.compare_digest(token.encode(), settings.admin_token.encode()):
            raise HTTPException(403, detail="FORBIDDEN")
        if not requested:
            raise HTTPException(422, detail="USER_ID_REQUIRED")
        return requested
    return current_username(request)


@router.post("/signup", response_model=Me, status_code=201)
def signup(body: SignupRequest, response: Response):
    password_hash = hash_password(body.password)
    with SessionLocal() as db:
        db.add(User(username=body.username, password_hash=password_hash))
        try:
            db.commit()
        except IntegrityError:
            raise HTTPException(409, detail="USERNAME_TAKEN") from None
    _start_session(response, body.username)
    return Me(username=body.username)


@router.post("/login", response_model=Me)
def login(body: LoginRequest, response: Response):
    with SessionLocal() as db:
        user = db.get(User, body.username)
        stored = user.password_hash if user else None
    matched = check_password(body.password, stored or _DUMMY_HASH)
    if stored is None or not matched:
        raise HTTPException(401, detail="WRONG_CREDENTIALS")
    _start_session(response, body.username)
    return Me(username=body.username)


@router.post("/logout", status_code=204)
def logout(request: Request, response: Response):
    token = request.cookies.get(COOKIE)
    if token:
        with SessionLocal() as db:
            db.execute(delete(LoginSession).where(LoginSession.token_hash == _token_hash(token)))
            db.commit()
    response.delete_cookie(COOKIE, path="/")


@router.get("/me", response_model=Me)
def me(request: Request):
    return Me(username=current_username(request))
