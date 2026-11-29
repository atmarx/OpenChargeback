"""Authentication utilities for the web interface."""

import hashlib
import hmac
import secrets
from collections.abc import MutableMapping
from datetime import datetime, timedelta
from functools import lru_cache
from typing import Any

import bcrypt as bcrypt_lib
from pydantic import BaseModel

from openchargeback.config import Config, WebUserConfig
from openchargeback.db.repository import Database, DBUser


class User(BaseModel):
    """Authenticated user model."""

    id: str
    username: str
    email: str
    display_name: str
    role: str = "viewer"
    is_db_user: bool = False  # True if loaded from database
    db_id: int | None = None  # Database primary key if is_db_user

    class Config:
        extra = "allow"  # Allow extra fields for future extensibility

    def is_admin(self) -> bool:
        """Check if user has admin role."""
        return self.role == "admin"

    def is_reviewer(self) -> bool:
        """Check if user has reviewer role (or higher)."""
        return self.role in ("admin", "reviewer")

    def can_modify(self) -> bool:
        """Check if user can modify data (admin or reviewer)."""
        return self.role in ("admin", "reviewer")


def verify_password(plain_password: str, hashed_password: str) -> bool:
    """Verify a password against its hash."""
    try:
        return bcrypt_lib.checkpw(
            plain_password.encode("utf-8"),
            hashed_password.encode("utf-8"),
        )
    except Exception:
        return False


@lru_cache(maxsize=1)
def _timing_equalizer_hash() -> str:
    """A real bcrypt hash at the default cost, to check against when no user matched.

    Without it, a wrong password for a real user cost one bcrypt (~0.3 s) and
    one for a made-up name cost nothing, so response time said which usernames
    exist.  Made once, on first use, at the same cost as hash_password.
    """
    return bcrypt_lib.hashpw(b"no such user", bcrypt_lib.gensalt()).decode("utf-8")


def hash_password(plain_password: str) -> str:
    """Hash a password for storage."""
    return bcrypt_lib.hashpw(
        plain_password.encode("utf-8"),
        bcrypt_lib.gensalt(),
    ).decode("utf-8")


def _user_from_db(db_user: DBUser) -> User:
    """Convert a DBUser to a User model."""
    return User(
        id=db_user.username,
        username=db_user.username,
        email=db_user.email,
        display_name=db_user.display_name or db_user.username,
        role=db_user.role,
        is_db_user=True,
        db_id=db_user.id,
    )


def _user_from_config(username: str, user_config: WebUserConfig) -> User:
    """Convert a WebUserConfig to a User model."""
    return User(
        id=username,
        username=username,
        email=user_config.email,
        display_name=user_config.display_name,
        role=user_config.role,
        is_db_user=False,
        db_id=None,
    )


def authenticate_user(
    username: str,
    password: str,
    config: Config,
    db: Database | None = None,
) -> User | None:
    """Authenticate a user against config recovery users, database, then config.

    Auth order:
    1. Config users with recovery=true (always checked first for lockout recovery)
    2. Database users (if DB available)
    3. Config users without recovery flag (fallback for bootstrap)

    Args:
        username: The username to authenticate.
        password: The plain-text password.
        config: Application configuration containing user definitions.
        db: Database connection (optional, for DB-backed auth).

    Returns:
        User object if authentication succeeds, None otherwise.

    Blocking: bcrypt takes ~0.3 s per check.  Call it from a worker thread
    (``run_in_threadpool``) in an async route, never on the event loop, or
    every failed login stalls the whole app for everyone.
    """
    users = config.web.users
    # Whether any real bcrypt check ran; if none did, one runs anyway (below).
    checked = False

    # 1. Check recovery users first (bypass DB for lockout recovery)
    user_config = users.get(username)
    if user_config is not None and user_config.recovery:
        checked = True
        if verify_password(password, user_config.password_hash):
            return _user_from_config(username, user_config)
        # Recovery user with wrong password - still try DB in case they changed it

    # 2. Try database if available
    if db is not None:
        db_user = db.get_user_by_username(username)
        if db_user is not None:
            checked = True
            if verify_password(password, db_user.password_hash):
                return _user_from_db(db_user)
            else:
                # User exists in DB but wrong password - don't fall through to non-recovery config
                return None

    # 3. Fall back to config.yaml (non-recovery users for bootstrap)
    if user_config is not None and not user_config.recovery:
        checked = True
        if verify_password(password, user_config.password_hash):
            return _user_from_config(username, user_config)

    if not checked:
        # An unknown username costs what a wrong password costs.
        verify_password(password, _timing_equalizer_hash())
    return None


def get_user_by_id(
    user_id: str,
    config: Config,
    db: Database | None = None,
) -> User | None:
    """Get a user by their ID (username).

    Checks database first, then falls back to config.yaml.

    Args:
        user_id: The user's ID (same as username).
        config: Application configuration.
        db: Database connection (optional, for DB-backed auth).

    Returns:
        User object if found, None otherwise.
    """
    # Try database first if available
    if db is not None:
        db_user = db.get_user_by_username(user_id)
        if db_user is not None:
            return _user_from_db(db_user)

    # Fall back to config.yaml
    user_config = config.web.users.get(user_id)
    if user_config is None:
        return None

    return _user_from_config(user_id, user_config)


# --- Sessions -------------------------------------------------------------
#
# A session is a signed cookie: nothing about it is kept on the server, so on
# its own it cannot be taken back.  Two things are added to it at login so it
# can be:
#
#   sid -- a random id for this one login.  Logout records it as revoked, so
#          a copy of the cookie stops working without logging out every other
#          browser on the account (which matters for a shared demo login).
#   pw  -- a fingerprint of the user's password hash at login.  Any change to
#          that hash -- self-service change, admin reset, a config.yaml edit
#          re-synced at boot -- ends every session the account has.
#
# A session missing either is from before this existed and is not honoured.


def password_fingerprint(password_hash: str) -> str:
    """A short, one-way tag for a password hash, safe to put in a cookie."""
    return hashlib.sha256(password_hash.encode("utf-8")).hexdigest()[:16]


def _current_password_hash(username: str, config: Config, db: Database | None) -> str | None:
    """The hash get_user_by_id would resolve this user from: DB first, then config."""
    if db is not None:
        db_user = db.get_user_by_username(username)
        if db_user is not None:
            return db_user.password_hash
    user_config = config.web.users.get(username)
    return user_config.password_hash if user_config is not None else None


def start_session(
    session: MutableMapping[str, Any], user: User, config: Config, db: Database | None
) -> None:
    """Bind the session to this login: who, which login, and which password."""
    password_hash = _current_password_hash(user.id, config, db) or ""
    session["user_id"] = user.id
    session["sid"] = secrets.token_urlsafe(16)
    session["pw"] = password_fingerprint(password_hash)


def check_session(
    session: MutableMapping[str, Any], config: Config, db: Database | None
) -> tuple[User | None, str | None]:
    """The session's user, or why it no longer counts.

    Returns ``(user, None)`` for a good session, ``(None, None)`` for no
    session at all, and ``(None, reason)`` for one that names a user but is
    refused.  The reasons are the ones audit.log_session_invalidated documents.
    """
    user_id = session.get("user_id")
    if not user_id:
        return None, None
    sid = session.get("sid")
    fingerprint = session.get("pw")
    if not (sid and fingerprint):
        return None, "unbound_session"

    password_hash = _current_password_hash(user_id, config, db)
    if password_hash is None:
        return None, "user_no_longer_exists"
    if db is not None and db.is_session_revoked(str(sid)):
        return None, "logged_out"
    if not hmac.compare_digest(password_fingerprint(password_hash), str(fingerprint)):
        return None, "password_changed"

    user = get_user_by_id(user_id, config, db)
    if user is None:
        return None, "user_no_longer_exists"
    return user, None


def user_from_session(
    session: MutableMapping[str, Any], config: Config, db: Database | None
) -> User | None:
    """The session's user, or None if the session is absent, revoked or stale."""
    return check_session(session, config, db)[0]


def end_session(session: MutableMapping[str, Any], config: Config, db: Database | None) -> None:
    """Revoke this login's id and empty the session.

    The revocation is kept for one full session lifetime.  That is long
    enough: a rejected session is cleared rather than re-signed (see
    deps.get_current_user_optional), so no copy of this cookie can be signed
    later than now, and Starlette refuses any signature older than the
    lifetime.
    """
    sid = session.get("sid")
    if sid and db is not None:
        lifetime = timedelta(hours=config.web.session_lifetime_hours)
        db.revoke_session(str(sid), datetime.now() + lifetime + timedelta(minutes=5))
    session.clear()
