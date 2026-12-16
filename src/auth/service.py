"""Login, sessions and passwords: one set of functions for web, mobile and LINE.

Every login-like action ends in `issue_session`, so web and mobile get the
same token pair in the response body (CONVENTIONS.md §5).
"""

import re
from datetime import timedelta
from uuid import UUID

from src import db
from src.actor import Actor, Channel
from src.auth import attempts, passwords, tokens
from src.auth.schemas import SessionUser, TokenPairOut
from src.clock import utc_now_naive
from src.config import settings
from src.database import Session, transaction
from src.db.auth import UserRow
from src.exceptions import (
    Conflict,
    Invalid,
    InvalidLiffToken,
    LineAccountNotLinked,
    TooManyAttempts,
    Unauthorized,
)
from src.line import liff
from src.system_log import events, line_join

_WRONG_LOGIN = "ชื่อผู้ใช้หรือรหัสผ่านไม่ถูกต้อง"
_USERNAME_TAKEN = "ชื่อผู้ใช้นี้ถูกใช้งานแล้ว"
EMAIL_TAKEN = "อีเมลนี้ถูกใช้งานแล้ว"
_EMAIL = re.compile(r"[^@\s]+@[^@\s]+\.[^@\s]+")
# Two requests racing with the same refresh token (two browser tabs, a retry)
# are not theft; only a reuse after this window revokes every session.
_REUSE_GRACE = timedelta(seconds=60)


async def issue_session(session: Session, user: UserRow) -> TokenPairOut:
    """New access + refresh token for this user, with their roles as of now.
    Caller commits (it runs inside the caller's transaction).
    """
    roles, perms = await db.auth.roles_and_permissions(session, user.user_id)
    refresh = tokens.new_refresh_token()
    await db.auth.insert_refresh_token(
        session,
        user.user_id,
        tokens.hash_refresh_token(refresh),
        tokens.refresh_expires_at().replace(tzinfo=None),
    )
    return TokenPairOut(
        access_token=tokens.issue_access_token(user.user_id, user.username, roles, perms),
        refresh_token=refresh,
        expires_in=settings.ACCESS_TOKEN_TTL_SECONDS,
        user=SessionUser(
            user_id=user.user_id,
            username=user.username,
            email=user.email,
            roles=sorted(roles),
            must_reset_password=user.must_reset_password,
        ),
    )


def clean_email(email: str | None) -> str | None:
    """An email as stored: lower case. Blank means none."""
    cleaned = (email or "").strip().lower()
    if not cleaned:
        return None
    if not _EMAIL.fullmatch(cleaned):
        raise Invalid("รูปแบบอีเมลไม่ถูกต้อง", fields={"email": "รูปแบบไม่ถูกต้อง"})
    return cleaned


async def create_account(
    session: Session,
    username: str,
    password: str,
    *,
    email: str | None = None,
    requires_reset: bool = False,
) -> UUID:
    """New account with no roles, in the caller's transaction. A username that
    is an email address is the account's email too, unless one was given. No
    name may sign in to two accounts, so a username can't be another account's
    email, or the reverse.
    """
    username = username.strip()
    email = clean_email(email)
    if email is None and _EMAIL.fullmatch(username.lower()):
        email = username.lower()
    if await db.auth.login_name_in_use(session, username.lower()):
        raise Conflict(_USERNAME_TAKEN)
    if email and await db.auth.login_name_in_use(session, email):
        raise Conflict(EMAIL_TAKEN)
    user_id = await db.auth.create_user(
        session,
        username,
        await passwords.hash_password(password),
        requires_reset=requires_reset,
        email=email,
    )
    if user_id is None:
        raise Conflict(_USERNAME_TAKEN)
    return user_id


async def register(
    session: Session, username: str, password: str, email: str | None = None
) -> TokenPairOut:
    """New account with no roles yet; the user adds roles through /me/roles."""
    passwords.check_strength(password)
    async with transaction(session):
        user_id = await create_account(session, username, password, email=email)
        user = await db.auth.user_by_id(session, user_id)
        assert user is not None
        pair = await issue_session(session, user)
    # Signing up goes on with the role and profile; me.service.add_role ends it.
    flow_id = events.current_flow_id()
    events.record(
        "account_created",
        category="account",
        user_id=user_id,
        flow="register" if flow_id else None,
        flow_id=flow_id,
        step="account" if flow_id else None,
    )
    return pair


async def _check_password(session: Session, login_name: str, password: str) -> UserRow:
    """The account for this login name and password, or Unauthorized.

    Wrong tries are counted per login name, known or not, and refused with
    429 past attempts.LOGIN (docs-and-plan#360). A right password does not
    reset the count, so a guesser can't clear it by signing in to an account
    of their own in between.
    """
    try:
        await attempts.check(session, attempts.LOGIN, login_name)
    except TooManyAttempts:
        events.record("account_locked", category="auth", severity="warn")
        raise
    user = await db.auth.user_by_login(session, login_name.strip())
    if user is None or not await passwords.verify_password(password, user.password_hash):
        await attempts.record(session, attempts.LOGIN, login_name)
        # Never the typed name: people type passwords into the username box.
        events.record(
            "login_failed",
            category="auth",
            severity="warn",
            user_id=user.user_id if user else None,
            props={"reason": "wrong_password" if user else "unknown_login"},
        )
        raise Unauthorized(_WRONG_LOGIN)
    return user


async def login(session: Session, username: str, password: str) -> TokenPairOut:
    """`username` is the username or the email."""
    user = await _check_password(session, username, password)
    async with transaction(session):
        pair = await issue_session(session, user)
    events.complete_flow("login", user_id=user.user_id)
    return pair


async def refresh(session: Session, raw_refresh_token: str) -> TokenPairOut:
    """Swap a refresh token for a new pair. The old one is used up; presenting
    a used one again (after a short grace) is treated as theft and logs the
    user out everywhere.
    """
    stolen_from: UUID | None = None
    async with transaction(session):
        row = await db.auth.refresh_token_by_hash(
            session, tokens.hash_refresh_token(raw_refresh_token)
        )
        now = utc_now_naive()
        if row is None or row.revoked_at is not None or row.expires_at <= now:
            raise Unauthorized("Refresh token is not valid")
        if row.used_at is not None:
            if now - row.used_at > _REUSE_GRACE:
                await db.auth.revoke_all_refresh_tokens(session, row.user_id)
                stolen_from = row.user_id
            else:
                raise Unauthorized("Refresh token already used")
        else:
            await db.auth.mark_refresh_token_used(session, row.refresh_token_id, now)
            user = await db.auth.user_by_id(session, row.user_id)
            if user is None:
                raise Unauthorized("Refresh token is not valid")
            return await issue_session(session, user)
    # Committed the revocation above; only now refuse.
    assert stolen_from is not None
    raise Unauthorized("Refresh token already used -- signed out everywhere")


async def logout(session: Session, raw_refresh_token: str) -> None:
    """Revoke this device's refresh token. The access token simply expires."""
    async with transaction(session):
        await db.auth.revoke_refresh_token(session, tokens.hash_refresh_token(raw_refresh_token))


async def reset_password(session: Session, actor: Actor, new_password: str) -> TokenPairOut:
    """Change my password, sign out every other device, keep this one signed in.
    Any signed-in person may change their own password, whatever their roles
    (a brand-new account has none), so there is no permission key here.
    """
    if actor.user_id is None:
        raise Unauthorized("Not signed in")
    passwords.check_strength(new_password)
    # Hashed before the transaction, so it isn't held open for bcrypt.
    new_hash = await passwords.hash_password(new_password)
    async with transaction(session):
        await db.auth.set_password(session, actor.user_id, new_hash)
        await db.auth.revoke_all_refresh_tokens(session, actor.user_id)
        user = await db.auth.user_by_id(session, actor.user_id)
        if user is None:
            raise Unauthorized("Account no longer exists")
        return await issue_session(session, user)


# ---- LINE ------------------------------------------------------------------


def line_link_url(line_user_id: str) -> str:
    """Where this person can sign up or link by themselves; "" = nowhere."""
    url = settings.LINE_LINK_URL
    if not url or url.startswith("https://liff.line.me/"):
        return url
    # In the fragment, so the token stays out of server logs.
    return f"{url}#t={tokens.issue_line_link_token(line_user_id)}"


async def _line_account(token: str) -> tuple[str, str | None, bool]:
    """(LINE user id, display name, came from a chat link) of a LIFF ID token
    or of the token in a link the bot sent."""
    line_user_id = tokens.read_line_link_token(token)
    if line_user_id:
        return line_user_id, None, True
    claims = await liff.verify_for_any_channel(token)
    if not claims.get("sub"):
        raise InvalidLiffToken("LIFF token had no sub claim")
    return claims["sub"], claims.get("name"), False


async def line_login(session: Session, id_token: str) -> TokenPairOut:
    """LIFF: swap a LINE ID token for our own token pair, once. After this the
    LIFF page uses Bearer like every other client, instead of LINE verifying
    on every request. 403 if this LINE account isn't linked yet.
    """
    line_user_id, _, from_chat = await _line_account(id_token)
    user_id = await db.auth.user_id_for_line(session, line_user_id)
    user = await db.auth.user_by_id(session, user_id) if user_id else None
    if user is None:
        visitor = await line_join.seen(line_user_id, step="link_page")
        raise LineAccountNotLinked(visitor_id=str(visitor))
    if from_chat:
        # A link in a chat can be forwarded: it may link, never sign in.
        raise Conflict("บัญชี LINE นี้เชื่อมกับระบบแล้ว")
    async with transaction(session):
        return await issue_session(session, user)


async def line_link(session: Session, id_token: str, username: str, password: str) -> TokenPairOut:
    """Link a LINE account to an existing account (username + password),
    then sign in. Replaces mobile-backend's POST /public/liff/link.
    """
    user = await _check_password(session, username, password)
    line_user_id, display_name, _ = await _line_account(id_token)
    async with transaction(session):
        if not await db.auth.link_line(session, user.user_id, line_user_id, display_name):
            raise Conflict("บัญชี LINE นี้ถูกผูกกับบัญชีผู้ใช้ไปแล้ว")
        pair = await issue_session(session, user)
    await line_join.linked(line_user_id, user.user_id)
    events.record("line_linked", category="account", user_id=user.user_id, channel="line")
    return pair


# ---- SSO (LINE diary card -> web app) --------------------------------------


def sso_mint(user_id: UUID) -> str:
    """One-time, short-lived token for a link the chatbot pushes to LINE.
    In-process: no HTTP call to another server.
    """
    token, _, _ = tokens.issue_sso_token(user_id)
    return token


async def sso_exchange(session: Session, token: str) -> TokenPairOut:
    """Redeem an SSO token for a normal token pair. Works once per token: a
    forwarded or screenshotted link can't be used again.
    """
    user_id, jti, expires_at = tokens.read_sso_token(token)
    async with transaction(session):
        if not await db.auth.claim_sso_token(session, jti, expires_at.replace(tzinfo=None)):
            raise Unauthorized("This link has already been used")
        user = await db.auth.user_by_id(session, user_id)
        if user is None:
            raise Unauthorized("Account no longer exists")
        return await issue_session(session, user)


def actor_from_access_token(token: str, channel: Channel) -> Actor:
    """Bearer token -> Actor, without touching the DB."""
    claims = tokens.read_access_token(token)
    return Actor(user_id=claims.user_id, roles=claims.roles, perms=claims.perms, channel=channel)


async def actor_for_line(session: Session, line_user_id: str) -> Actor | None:
    """LINE webhook door: the linked person with their roles and permissions,
    or None if this LINE account isn't linked yet.
    """
    user_id = await db.auth.user_id_for_line(session, line_user_id)
    if user_id is None:
        return None
    return await load_actor(session, user_id, channel="line")


async def load_actor(session: Session, user_id: UUID, channel: Channel) -> Actor:
    """Actor straight from the DB -- for doors without a token (LINE webhook)."""
    roles, perms = await db.auth.roles_and_permissions(session, user_id)
    return Actor(user_id=user_id, roles=roles, perms=perms, channel=channel)
