import datetime
import hashlib
import logging
from typing import Annotated, Any, Literal, Optional, cast

import jwt
from fastapi import Depends, HTTPException, Request, status
from fastapi.security import OAuth2PasswordBearer
from jwt import ExpiredSignatureError, InvalidTokenError
from passlib.context import CryptContext
from passlib.exc import UnknownHashError
from sqlalchemy.ext.asyncio import AsyncSession

from app.config import (
    ACCESS_TOKEN_EXPIRE_MINUTES,
    ALGORITHM,
    CONFIRM_TOKEN_EXPIRE_MINUTES,
    REDIS_URL,
    RESET_TOKEN_EXPIRE_MINUTES,
    SECRET_KEY,
)
from app.crud.user import get_user_by_email
from app.crud.user import get_user_by_id as crud_get_user_by_id
from app.dependencies import get_db
from app.models.user import User

logger = logging.getLogger(__name__)

pwd_context = CryptContext(schemes=["argon2", "pbkdf2_sha256"], deprecated="auto")


def _obfuscate_email(email: str) -> str:
    """PII-safe email for logs: keep the local prefix short, mask the rest."""
    local, _, domain = email.partition("@")
    return f"{local[:2]}***@{domain}" if local else email


oauth2_scheme = OAuth2PasswordBearer(tokenUrl="/api/v1/users/token", auto_error=False)

# Lazy Redis client initialization to handle event loop changes (especially in tests)
_redis_client = None

# Bounds for the app's shared Redis pool. Redis Cloud free tier caps at ~30
# clients; an unbounded pool grows to the request peak under a storm and the
# server starts rejecting new connections ("max number of clients reached"),
# which cascades into auth failures and logout storms.
REDIS_POOL_MAX_CONNECTIONS = 15
REDIS_POOL_HEALTH_CHECK_INTERVAL = 30
REDIS_SOCKET_CONNECT_TIMEOUT = 5
# Read/write timeout too — connect_timeout only covers "host refused"; a
# blackholed Redis (TCP accepts, never answers) must fail fast so the
# fail-open paths can engage instead of hanging every keyed request.
REDIS_SOCKET_TIMEOUT = 5


def _build_redis_client() -> Any:
    from redis import asyncio as aioredis

    return aioredis.from_url(
        REDIS_URL,
        decode_responses=True,
        max_connections=REDIS_POOL_MAX_CONNECTIONS,
        health_check_interval=REDIS_POOL_HEALTH_CHECK_INTERVAL,
        socket_connect_timeout=REDIS_SOCKET_CONNECT_TIMEOUT,
        socket_timeout=REDIS_SOCKET_TIMEOUT,
    )


def get_redis_client() -> Optional[Any]:
    """
    Returns a lazy-loaded Redis client instance.
    Uses the configured REDIS_URL for connection.
    Returns None if REDIS_URL is not configured or connection fails.
    """
    global _redis_client
    if REDIS_URL:
        try:
            if _redis_client is None:
                _redis_client = _build_redis_client()
            return _redis_client
        except Exception as e:
            logger.warning("Redis could not be initialized: %s", str(e))
    return None


async def close_redis_client() -> None:
    """
    Closes the active Redis client connection if it exists.
    """
    global _redis_client
    if _redis_client is not None:
        await _redis_client.close()
        _redis_client = None


def get_token(
    request: Request,
    token: Annotated[str | None, Depends(oauth2_scheme)] = None,
) -> str:
    """
    Extract the access token from either the Authorization header or an HttpOnly cookie.
    Raises a 401 Unauthorized exception if no token is found.
    """
    # First check the Authorization header (standard OAuth2)
    if token:
        return token

    # Fallback to HttpOnly cookie
    token = request.cookies.get("access_token")
    if token:
        return token

    raise create_credentials_exception("Not authenticated")


def create_credentials_exception(detail: str) -> HTTPException:
    return HTTPException(
        status_code=status.HTTP_401_UNAUTHORIZED,
        detail=detail,
        headers={"WWW-Authenticate": "Bearer"},
    )


def access_token_expire_time() -> int:
    return ACCESS_TOKEN_EXPIRE_MINUTES


def confirm_token_expire_time() -> int:
    return CONFIRM_TOKEN_EXPIRE_MINUTES


def reset_token_expire_time() -> int:
    return RESET_TOKEN_EXPIRE_MINUTES


async def blacklist_token(token: str, expires_in: int) -> None:
    """
    Blacklist a JWT token in Redis with a TTL.
    Uses a SHA256 hash of the token as the key.
    """
    client = get_redis_client()
    if client is None:
        logger.error("Redis client is not initialized; cannot blacklist token.")
        return
    try:
        # Store a hash of the token to keep Redis keys short and secure
        token_hash = hashlib.sha256(token.encode()).hexdigest()
        await client.setex(f"blacklist:{token_hash}", expires_in, "true")
        logger.debug("Token blacklisted successfully.")
    except RuntimeError as e:
        if "Event loop is closed" in str(e):
            # Re-initialize client for the new loop
            global _redis_client
            _redis_client = None
            client = get_redis_client()
            if client:
                token_hash = hashlib.sha256(token.encode()).hexdigest()
                await client.setex(f"blacklist:{token_hash}", expires_in, "true")
                return
        raise
    except Exception:
        logger.exception("Failed to blacklist token in Redis")
        # Failsafe: if we can't blacklist, we should probably know
        raise


async def claim_reset_token(token: str, expires_in: int) -> bool:
    """Atomically claim a one-time password reset token in Redis (fail-closed).

    Uses SET ... EX ... NX so concurrent requests cannot both claim the same
    token. Raises on Redis unavailability so callers fail closed instead of
    allowing replay during an outage.
    """
    client = get_redis_client()
    if client is None:
        raise RuntimeError("Redis client is not initialized; cannot claim reset token.")
    token_hash = hashlib.sha256(token.encode()).hexdigest()
    key = f"blacklist:{token_hash}"
    try:
        claimed = await client.set(key, "true", ex=expires_in, nx=True)
        return bool(claimed)
    except RuntimeError as e:
        if "Event loop is closed" in str(e):
            global _redis_client
            _redis_client = None
            client = get_redis_client()
            if client is None:
                raise RuntimeError(
                    "Redis client is not initialized; cannot claim reset token."
                ) from e
            claimed = await client.set(key, "true", ex=expires_in, nx=True)
            return bool(claimed)
        raise


async def release_reset_token(token: str) -> None:
    """Best-effort release of a claimed reset token after a failed DB commit."""
    client = get_redis_client()
    if client is None:
        return
    token_hash = hashlib.sha256(token.encode()).hexdigest()
    try:
        await client.delete(f"blacklist:{token_hash}")
    except Exception:
        logger.exception("Failed to release reset token claim in Redis")


async def is_token_blacklisted(token: str) -> bool:
    """
    Check if a JWT token exists in the Redis blacklist.
    """
    client = get_redis_client()
    if client is None:
        logger.warning("Redis client is not initialized; assuming token is not blacklisted.")
        return False
    try:
        token_hash = hashlib.sha256(token.encode()).hexdigest()
        exists_count: int = await client.exists(f"blacklist:{token_hash}")
        return exists_count > 0
    except RuntimeError as e:
        if "Event loop is closed" in str(e):
            # Re-initialize client for the new loop
            global _redis_client
            _redis_client = None
            client = get_redis_client()
            if client:
                try:
                    token_hash = hashlib.sha256(token.encode()).hexdigest()
                    exists_count = await client.exists(f"blacklist:{token_hash}")
                    return exists_count > 0
                except Exception:
                    logger.exception("Failed to check token blacklist in Redis (retry)")
        logger.warning("Token blacklist check unavailable; assuming not blacklisted.")
        return False
    except Exception:
        logger.exception("Failed to check token blacklist in Redis")
        # Fail-open: a Redis outage must not 401 every request — that turns a
        # storage blip into a mass-logout storm, amplifying the incident.
        # Tokens are short-lived (120 min); the blacklist only enforces logout.
        return False


def create_access_token(user_id: int) -> str:
    """
    Generate a new JWT access token for a user.
    """
    logger.debug("Creating access token for user_id=%s", user_id)
    expire = datetime.datetime.now(datetime.timezone.utc) + datetime.timedelta(
        minutes=access_token_expire_time()
    )
    jwt_payload = {"sub": str(user_id), "exp": expire, "type": "access"}
    jwt_encoded: str = jwt.encode(jwt_payload, SECRET_KEY, algorithm=ALGORITHM)
    return jwt_encoded


def create_confirm_token(user_id: int) -> str:
    """
    Generate a new JWT token for email confirmation.
    """
    logger.debug("Creating confirmation token for user_id=%s", user_id)
    expire = datetime.datetime.now(datetime.timezone.utc) + datetime.timedelta(
        minutes=confirm_token_expire_time()
    )
    jwt_payload = {"sub": str(user_id), "exp": expire, "type": "confirm"}
    jwt_encoded: str = jwt.encode(jwt_payload, SECRET_KEY, algorithm=ALGORITHM)
    return jwt_encoded


def create_reset_token(user_id: int) -> str:
    """
    Generate a new JWT token for password reset.
    """
    logger.debug("Creating reset token for user_id=%s", user_id)
    expire = datetime.datetime.now(datetime.timezone.utc) + datetime.timedelta(
        minutes=reset_token_expire_time()
    )
    jwt_payload = {"sub": str(user_id), "exp": expire, "type": "reset"}
    jwt_encoded: str = jwt.encode(jwt_payload, SECRET_KEY, algorithm=ALGORITHM)
    return jwt_encoded


def get_password_hash(password: str) -> str:
    """
    Hash a plain text password using the configured CryptContext.
    """
    hashed: str = pwd_context.hash(password)
    return hashed


def verify_password(plain_password: str, hashed_password: str) -> bool:
    """
    Verify a plain text password against a hashed password.
    """
    logger.debug(
        "Verifying password. Hash type: %s, Hash length: %s",
        type(hashed_password),
        len(hashed_password),
    )
    # Log the first 10 characters of the hash for debugging (safe enough for logs)
    logger.debug("Hash prefix: %s...", hashed_password[:10] if hashed_password else "EMPTY")
    try:
        verified: bool = pwd_context.verify(plain_password, hashed_password)
        return verified
    except UnknownHashError:
        logger.warning("Unknown hash format encountered. Rejecting authentication.")
        return False
    except Exception:
        logger.exception("Password verification failed")
        raise


def get_subject_for_token_type(
    token: str, expected_type: Literal["access", "confirm", "reset"]
) -> str:
    try:
        payload = jwt.decode(
            token, SECRET_KEY, algorithms=[ALGORITHM], options={"verify_sub": False}
        )
    except InvalidTokenError as e:
        if isinstance(e, ExpiredSignatureError):
            raise create_credentials_exception("Token has expired") from e
        logger.debug("JWT decode error: %s", str(e))
        raise create_credentials_exception("Invalid token") from e

    subject = cast(str, payload.get("sub"))
    if subject is None:
        raise create_credentials_exception("Token is missing subject field")
    token_type = payload.get("type")
    if token_type is None or token_type != expected_type:
        logger.debug("Invalid token type: expected '%s', got '%s'", expected_type, token_type)
        raise create_credentials_exception(f"Token has incorrect type, expected '{expected_type}'")

    return subject


async def authenticate_user(db: AsyncSession, email: str, password: str) -> User:
    """
    Verify user credentials and return the user object if successful.
    Performs automatic password re-hashing to the latest scheme (Argon2) if needed.
    """
    logger.info("Authenticating user: %s", _obfuscate_email(email))
    user = await get_user_by_email(db, email)
    if not user:
        raise create_credentials_exception("Invalid credentials")
    if not verify_password(password, user.password):
        raise create_credentials_exception("Invalid credentials")

    # Lazy migration to new hashing scheme (Argon2) if needed
    if pwd_context.needs_update(user.password):
        logger.info("Re-hashing password for user_id=%s", user.id)
        user.password = get_password_hash(password)
        # Note: Transaction commit is handled by the caller (router)

    if not user.confirmed:
        raise create_credentials_exception("Email not confirmed")
    return user


async def get_current_user(
    token: Annotated[str, Depends(get_token)],
    db: Annotated[AsyncSession, Depends(get_db)],
) -> User:
    """
    FastAPI dependency to retrieve the currently authenticated user.
    Checks blacklist status and validates token claims.
    """
    if await is_token_blacklisted(token):
        raise create_credentials_exception("Token is blacklisted")

    subject = get_subject_for_token_type(token, expected_type="access")
    try:
        user_id = int(subject)
    except ValueError as err:
        raise create_credentials_exception("Invalid user ID in token") from err

    user = await crud_get_user_by_id(db, user_id=user_id)
    if user is None:
        raise create_credentials_exception("Could not find user for this token")

    return user


def get_confirmed_user(
    current_user: Annotated[User, Depends(get_current_user)],
) -> User:
    """
    FastAPI dependency that requires the current user to have a confirmed email address.
    """
    if not current_user.confirmed:
        raise HTTPException(
            status_code=status.HTTP_403_FORBIDDEN,
            detail="Email not confirmed",
        )

    return current_user
