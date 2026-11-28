import os
import uuid
import hashlib
from datetime import datetime, timedelta
from passlib.context import CryptContext
import jwt
from fastapi import HTTPException
from sqlalchemy.orm import Session
from sqlalchemy import text
from . import models
from . import db as shard_db


PWD_CONTEXT = CryptContext(schemes=["bcrypt"], deprecated="auto")
SECRET_KEY = os.environ.get("SECRET_KEY", "dev-secret-key")
ALGORITHM = "HS256"
ACCESS_TOKEN_EXPIRE_MINUTES = 60 * 24 * 7  # 7 days


def get_password_hash(password: str) -> str:
    sha_hash = hashlib.sha256(password.encode()).hexdigest()
    return PWD_CONTEXT.hash(sha_hash)


def verify_password(plain_password: str, hashed_password: str) -> bool:
    sha_hash = hashlib.sha256(plain_password.encode()).hexdigest()
    return PWD_CONTEXT.verify(sha_hash, hashed_password)


def create_access_token(subject: str, expires_delta: timedelta | None = None) -> str:
    to_encode = {"sub": subject}
    if expires_delta:
        expire = datetime.utcnow() + expires_delta
    else:
        expire = datetime.utcnow() + timedelta(minutes=ACCESS_TOKEN_EXPIRE_MINUTES)
    to_encode.update({"exp": expire})
    return jwt.encode(to_encode, SECRET_KEY, algorithm=ALGORITHM)


def create_user(_unused_db: Session | None, user):
    email_clean = user.email.strip().lower()
    dir_sess = shard_db.get_directory_session()
    try:
        existing = dir_sess.execute(
            text("SELECT user_id FROM user_directory WHERE email = :email"),
            {"email": email_clean},
        ).first()
        if existing:
            raise ValueError("User already exists")

        row = dir_sess.execute(
            text("INSERT INTO user_directory (email) VALUES (:email) RETURNING user_id"),
            {"email": email_clean},
        ).first()
        new_user_id = row[0] if isinstance(row[0], uuid.UUID) else uuid.UUID(str(row[0]))
        dir_sess.commit()
    except Exception:
        dir_sess.rollback()
        raise
    finally:
        dir_sess.close()

    user_sess = shard_db.get_shard_session(new_user_id)
    try:
        hashed = get_password_hash(user.password)
        db_user = models.User(id=new_user_id, email=email_clean, hashed_password=hashed)
        user_sess.add(db_user)
        user_sess.commit()
        user_sess.refresh(db_user)
        return db_user
    finally:
        user_sess.close()


def authenticate_user(_unused_db: Session | None, email: str, password: str):
    email_clean = email.strip().lower()
    dir_sess = shard_db.get_directory_session()
    try:
        row = dir_sess.execute(
            text("SELECT user_id FROM user_directory WHERE email = :email"),
            {"email": email_clean},
        ).first()
        if not row:
            return None
        user_id = row[0] if isinstance(row[0], uuid.UUID) else uuid.UUID(str(row[0]))
    finally:
        dir_sess.close()

    user_sess = shard_db.get_shard_session(user_id)
    try:
        user = user_sess.query(models.User).filter(models.User.id == user_id).first()
        if not user or not verify_password(password, user.hashed_password):
            return None
        return create_access_token(subject=str(user.id))
    finally:
        user_sess.close()


def authenticate_user_for_html(db: Session | None, email: str, password: str):
    return authenticate_user(db, email, password)


def get_current_user_id(token: str) -> uuid.UUID:
    """Decode a JWT bearer token and return the user UUID."""
    try:
        payload = jwt.decode(token, SECRET_KEY, algorithms=[ALGORITHM])
        sub = payload.get("sub")
        if sub is None:
            raise HTTPException(status_code=401, detail="Invalid token")
        return uuid.UUID(sub)
    except jwt.ExpiredSignatureError:
        raise HTTPException(status_code=401, detail="Token expired")
    except (jwt.InvalidTokenError, ValueError):
        raise HTTPException(status_code=401, detail="Invalid token")