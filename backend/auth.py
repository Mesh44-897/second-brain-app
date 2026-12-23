import hashlib
import hmac
import json
import os
import secrets
from pathlib import Path
from fastapi import Header, HTTPException

from backend.db import APP_ROOT

DEFAULT_AUTH_FILE = APP_ROOT / "second-brain-data" / "auth.json"
PBKDF2_ITERATIONS = 310_000

# In-memory active session tokens (cleared when Uvicorn restarts)
_ACTIVE_TOKENS: dict[str, str] = {}

def hash_password(password: str, salt_hex: str | None = None) -> tuple[str, str]:
    """Return (salt_hex, derived_key_hex) using PBKDF2-HMAC-SHA256."""
    if not password or len(password) < 8:
        raise ValueError("Password must be at least 8 characters long.")
    salt = bytes.fromhex(salt_hex) if salt_hex else os.urandom(16)
    dk = hashlib.pbkdf2_hmac(
        "sha256",
        password.encode("utf-8"),
        salt,
        PBKDF2_ITERATIONS,
    )
    return salt.hex(), dk.hex()

def configure_local_user(
    username: str,
    password: str,
    auth_file: Path = DEFAULT_AUTH_FILE,
) -> None:
    """Create or update the local single-user credentials file (mode 600)."""
    clean_user = username.strip()
    if not clean_user:
        raise ValueError("Username cannot be empty.")
    salt_hex, hash_hex = hash_password(password)
    auth_file.parent.mkdir(parents=True, exist_ok=True)
    payload = {
        "username": clean_user,
        "salt": salt_hex,
        "password_hash": hash_hex,
    }
    auth_file.write_text(json.dumps(payload, indent=2), encoding="utf-8")
    os.chmod(auth_file, 0o600)

def verify_credentials(
    username: str,
    password: str,
    auth_file: Path = DEFAULT_AUTH_FILE,
) -> bool:
    """Verify username and password in constant time."""
    if not auth_file.is_file():
        return False
    try:
        stored = json.loads(auth_file.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return False
    if not isinstance(stored, dict):
        return False

    stored_username = stored.get("username")
    salt_hex = stored.get("salt")
    expected_hash = stored.get("password_hash")
    if not all(isinstance(value, str) for value in (stored_username, salt_hex, expected_hash)):
        return False
    if not hmac.compare_digest(username.strip(), stored_username):
        return False
    try:
        _, candidate_hash = hash_password(password, salt_hex=salt_hex)
    except (TypeError, ValueError):
        # A too-short or otherwise invalid candidate password is simply wrong.
        return False
    return hmac.compare_digest(candidate_hash, expected_hash)

def create_session_token(username: str) -> str:
    """Generate and store a fresh random session token."""
    token = secrets.token_urlsafe(32)
    _ACTIVE_TOKENS[token] = username
    return token

def revoke_session_token(token: str) -> None:
    """Invalidate an active session token on logout."""
    _ACTIVE_TOKENS.pop(token, None)

def require_auth(authorization: str | None = Header(default=None)) -> str:
    """FastAPI dependency that enforces a valid Bearer session token."""
    if not authorization or not authorization.startswith("Bearer "):
        raise HTTPException(status_code=401, detail="Authentication required.")
    token = authorization.removeprefix("Bearer ").strip()
    username = _ACTIVE_TOKENS.get(token)
    if not username:
        raise HTTPException(status_code=401, detail="Invalid or expired session token.")
    return username
