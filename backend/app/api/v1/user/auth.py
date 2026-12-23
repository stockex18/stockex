"""User auth endpoints — register, login, refresh, logout, 2FA, password reset."""

from __future__ import annotations

import logging

from fastapi import APIRouter, Request, status

from app.core.dependencies import CurrentUser
from app.core.exceptions import (
    ConflictError,
    InvalidCredentialsError,
    NotFoundError,
    ValidationFailedError,
)
from app.core.config import settings
from app.core.rate_limit import rate_limit
from app.models.audit_log import AuditAction
from app.models.user import UserRole, UserStatus
from app.schemas.auth import (
    AuthUserOut,
    ChangePasswordRequest,
    ForgotPasswordRequest,
    LoginRequest,
    LogoutRequest,
    OtpRequest,
    OtpVerifyRequest,
    RefreshRequest,
    RegisterRequest,
    ResetPasswordRequest,
    TokenPair,
    TwoFADisableRequest,
    TwoFAEnableRequest,
    TwoFASetupResponse,
)
from app.schemas.common import APIResponse, OkResponse
from app.services import auth_service, branding_service, referral_service, sms_service, user_service
from app.services.audit_service import log_event
from app.utils.otp import issue_otp, verify_otp
from app.utils.validators import is_valid_mobile_in, normalize_mobile_in

logger = logging.getLogger(__name__)

router = APIRouter(prefix="/auth", tags=["user-auth"])


def _client_ip(request: Request) -> str:
    fwd = request.headers.get("x-forwarded-for")
    if fwd:
        return fwd.split(",")[0].strip()
    return request.client.host if request.client else "0.0.0.0"


def _signup_host(request: Request) -> str:
    """Resolve the host the user is ACTUALLY on, for white-label signup
    attribution.

    The browser sits on the tenant's custom domain (e.g. ``stockcafe.live``)
    but the API lives on a shared host (``api.stockex.com``), so the
    request's ``Host`` header is the API host — NOT the tenant. The
    cross-origin fetch DOES carry ``Origin`` (and ``Referer``) = the tenant
    domain (the same signal the branding CORS middleware keys off), so we
    prefer those and fall back to ``Host`` only for same-origin / platform
    signups. Without this, EVERY custom-domain signup resolved to the API
    host, matched no admin, and silently landed in the super-admin pool
    instead of the domain owner's (the STOCKCAFE / stockcafe.live bug).
    """
    from urllib.parse import urlparse

    for header in ("origin", "referer"):
        raw = request.headers.get(header)
        if raw:
            try:
                host = urlparse(raw).hostname
            except Exception:
                host = None
            if host:
                return host.lower()
    return (request.headers.get("host") or "").split(":", 1)[0].lower()


async def _signup_brand_owner(payload: RegisterRequest, request: Request | None):
    """(owner, origin) when this signup happens on an admin's or broker's
    OWN domain, or on their own referral code; else (None, None).

    The domain is read from the browser's Origin/Referer (`_signup_host`)
    and only while the white-label feature is on. A referral code works
    regardless, like an ordinary user's referral code.
    """
    if request is not None and settings.BRANDING_ENABLED:
        owner = await branding_service.find_owner_by_domain(_signup_host(request))
        if owner is not None:
            return owner, branding_service.ORIGIN_CUSTOM_DOMAIN
    if payload.referral_code:
        owner = await branding_service.find_owner_by_user_code(payload.referral_code)
        if owner is not None:
            return owner, branding_service.ORIGIN_BRANDED_REFERRAL
    return None, None


def _refuse_if_signup_closed(owner) -> None:
    """New sign-ups are closed for this owner's domain and referral code
    (`branding_service.SIGNUP_CLOSED_OWNER_CODES`, client request 23 Dec
    2026). The wording avoids "broker"/"admin": the signup form reopens its
    picker on errors that mention either."""
    if branding_service.is_signup_closed(owner):
        brand = owner.brand_name or owner.full_name or owner.user_code
        raise ValidationFailedError(
            f"Sign-up isn't available here. Please contact {brand} to open your account."
        )


async def _placement_by_brand_owner(payload: RegisterRequest, request: Request | None):
    """Signup on an admin's or broker's own domain or link (client
    decision, 22 Dec 2026: "the domain decides"):

    * a BROKER's → the user goes straight under that broker, no picker;
    * an ADMIN's → the user still picks a broker, but only one of THIS
      admin's (or, while "Choose your admin" is on, this admin directly).

    None when the signup is not on anyone's domain or link.
    """
    from app.models.user import UserRole
    from app.services import broker_search_service

    owner, origin = await _signup_brand_owner(payload, request)
    if owner is None:
        return None
    _refuse_if_signup_closed(owner)
    if owner.role == UserRole.BROKER:
        return (
            owner.assigned_admin_id,
            owner.id,
            list(owner.broker_ancestry or []) + [owner.id],
            origin,
            None,
        )
    brand = owner.brand_name or owner.full_name or owner.user_code
    if (
        payload.admin_id
        and not payload.broker_id
        and str(payload.admin_id) == str(owner.id)
        and await broker_search_service.user_signup_admin_picker_enabled()
    ):
        return (owner.id, None, [], origin, None)
    broker = await broker_search_service.resolve_active_visible_broker(payload.broker_id or "")
    if broker is None or broker.assigned_admin_id != owner.id:
        raise ValidationFailedError(f"Please choose one of {brand}'s brokers to sign up.")
    return (
        owner.id,
        broker.id,
        list(broker.broker_ancestry or []) + [broker.id],
        origin,
        None,
    )


async def _resolve_signup_placement(payload: RegisterRequest, request: Request | None = None):
    """Resolve (assigned_admin_id, assigned_broker_id, broker_ancestry,
    signup_origin, referrer) for a self-signup.

    A user-to-user referral places the new user in the REFERRER's pool (an
    admin's user under that admin, a broker's user under that broker, …) —
    copying the referrer's attribution verbatim covers all cases and takes
    PRECEDENCE. Otherwise the explicitly-picked broker (searchable by city at
    signup) is the AUTHORITATIVE hierarchy and is REQUIRED — a signup with no
    referral and no valid broker is rejected. Shared by real + demo signup so a
    demo account already sits under the right broker, ready for conversion.

    While the super admin has the "Choose your admin" field ON, the user picks
    EITHER an admin OR a broker, never both (client request, 4 Dec 2026):
    an admin alone places the user DIRECTLY under that admin (no broker — the
    same shape as a user an admin takes back from a broker); a broker alone
    places them under that broker, as before. Both, or neither, is refused, so
    a hand-made request can't get round the form. With the field OFF,
    `admin_id` is ignored and the broker is required, as before.
    """
    from app.services import broker_search_service

    referrer = await referral_service.resolve_referrer(payload.referral_code)
    if referrer is not None:
        return (
            referrer.assigned_admin_id,
            referrer.assigned_broker_id,
            list(referrer.broker_ancestry or []),
            "REFERRAL",
            referrer,
        )
    owned = await _placement_by_brand_owner(payload, request)
    if owned is not None:
        return owned
    if await broker_search_service.user_signup_admin_picker_enabled():
        has_admin, has_broker = bool(payload.admin_id), bool(payload.broker_id)
        if has_admin and has_broker:
            raise ValidationFailedError(
                "Choose either an admin or a broker to sign up under — not both."
            )
        if not has_admin and not has_broker:
            raise ValidationFailedError("Please choose an admin or a broker to sign up.")
        if has_admin:
            picked_admin = await broker_search_service.resolve_user_signup_admin(
                payload.admin_id or ""
            )
            if picked_admin is None:
                raise ValidationFailedError("Please choose a valid admin to sign up.")
            return (picked_admin.id, None, [], "ADMIN_PICK", referrer)
    broker = await broker_search_service.resolve_active_visible_broker(payload.broker_id or "")
    if broker is None:
        raise ValidationFailedError("Please choose a valid broker to sign up.")
    return (
        broker.assigned_admin_id,
        broker.id,
        (broker.broker_ancestry or []) + [broker.id],
        "BROKER_PICK",
        referrer,
    )


async def _create_signup_user(payload: RegisterRequest, *, is_demo: bool, request: Request):
    """Create a self-signup client user (real or demo) under the resolved
    broker, inherit the admin's pool auto-settlement default, link the referral,
    and audit. Returns the persisted User. Funding + token minting are the
    caller's job (real signup funds nothing; demo seeds virtual balance)."""
    assigned_admin_id, assigned_broker_id, broker_ancestry, signup_origin, referrer = (
        await _resolve_signup_placement(payload, request)
    )

    user = await user_service.create_user(
        email=payload.email,
        mobile=payload.mobile,
        password=payload.password,
        full_name=payload.full_name,
        status=UserStatus.ACTIVE,  # for self-register; admin flow can set PENDING
        assigned_admin_id=assigned_admin_id,
        assigned_broker_id=assigned_broker_id,
        broker_ancestry=broker_ancestry,
        signup_origin=signup_origin,
        is_demo=is_demo,
    )
    user.gender = payload.gender
    await user.save()
    # A personal demo account is flagged DEMO so it is hidden from admin views
    # and blocked from deposits/withdrawals until it's converted to real.
    if is_demo:
        from app.models.user import AccountType

        user.account_type = AccountType.DEMO
        await user.save()
    # Link the referral (sets referred_by + creates the Referral doc). Never
    # let a referral bookkeeping error fail the signup.
    if referrer is not None:
        try:
            user.referred_by = referrer.id
            await user.save()
            await referral_service.create_referral_on_signup(referrer, user)
        except Exception:  # noqa: BLE001
            pass
    # A landing-page lead with this mobile has now opened an account.
    from app.services import lead_service

    await lead_service.mark_converted(user.mobile or payload.mobile, user.id)
    await log_event(
        action=AuditAction.CREATE,
        entity_type="User",
        entity_id=user.id,
        actor_id=user.id,
        ip_address=_client_ip(request),
        user_agent=request.headers.get("user-agent"),
    )
    return user


@router.post(
    "/register",
    response_model=APIResponse[TokenPair],
    status_code=status.HTTP_201_CREATED,
    dependencies=[rate_limit("auth")],
)
async def register(payload: RegisterRequest, request: Request):
    """Signing up opens a DEMO account and logs straight in.

    Operator: "register par direct real account open mat ho — demo hi bane,
    login ho jaye, aur jab wo switch kare tab real account banke admin ko
    dikhe." Nobody becomes a real client of the book by filling a form: they
    try the platform on virtual money first, and turn real deliberately
    through `POST /users/me/convert-to-real`, which is the moment the owning
    admin is told.

    Enforced HERE rather than in the app, so a stale build or a direct call to
    this endpoint cannot open a real account either. Same body and same reply
    as `/demo-register`, which this is now indistinguishable from — kept as a
    separate route only so the older app keeps working.
    """
    return await demo_register(payload, request)


@router.get("/brokers", response_model=APIResponse[list], dependencies=[rate_limit("broker_search")])
async def list_brokers_for_signup(
    q: str | None = None,
    limit: int = 30,
    by: str = "all",
    gender: str | None = None,
    admin_id: str | None = None,
):
    """PUBLIC broker directory for the signup broker-picker. Active brokers +
    sub-brokers across all admins (minus admins the super-admin hid from
    search). No auth (pre-login).

    `by` is the picker's search mode — "all" (city, PIN, name, code), "city",
    "pincode", or "female" (like "all", but only brokers who declared FEMALE).
    An empty `q` lists everyone in every mode, which is the picker's browse-all
    state. `gender` picks the list: FEMALE = female brokers, MALE = everyone
    else. Any client may join any broker; the picker offers both lists.
    `admin_id` (from the "Choose your admin" field) lists only that admin's
    brokers.
    """
    from app.services import broker_search_service

    rows = await broker_search_service.search_brokers(
        q=q,
        limit=min(max(int(limit or 30), 1), 50),
        by=(by or "all"),
        gender=gender,
        admin_id=admin_id,
    )
    return APIResponse(data=rows)


@router.get(
    "/signup-admins", response_model=APIResponse[list], dependencies=[rate_limit("broker_search")]
)
async def list_admins_for_user_signup(q: str | None = None, limit: int = 30):
    """PUBLIC admin list for the user signup's "Choose your admin" field.
    Active admins minus the ones the super admin hid from it; empty while the
    field is switched OFF."""
    from app.services import broker_search_service

    rows = await broker_search_service.search_user_signup_admins(
        q=q, limit=min(max(int(limit or 30), 1), 50)
    )
    return APIResponse(data=rows)


@router.post(
    "/login",
    response_model=APIResponse[TokenPair],
    dependencies=[rate_limit("auth")],
)
async def login(payload: LoginRequest, request: Request):
    pair = await auth_service.authenticate(
        identifier=payload.identifier,
        password=payload.password,
        two_fa_code=payload.two_fa_code,
        audience="user",
        ip=_client_ip(request),
        user_agent=request.headers.get("user-agent"),
    )
    await log_event(
        action=AuditAction.LOGIN,
        entity_type="User",
        entity_id=pair.user.id,
        actor_id=pair.user.id,
        ip_address=_client_ip(request),
        user_agent=request.headers.get("user-agent"),
    )
    return APIResponse(data=pair)


@router.post("/refresh", response_model=APIResponse[TokenPair])
async def refresh(payload: RefreshRequest):
    pair = await auth_service.refresh_tokens(payload.refresh_token)
    return APIResponse(data=pair)


@router.post("/logout", response_model=APIResponse[OkResponse])
async def logout(payload: LogoutRequest, user: CurrentUser, request: Request):
    # NEVER allow the all-sessions purge fallback on the SHARED demo account:
    # every demo visitor shares one user id, so a single demo logout without a
    # valid refresh_token would otherwise wipe EVERY concurrent demo user's
    # session. Demo logout only ever drops the one session it presents a token
    # for; the client clears its own local tokens regardless.
    await auth_service.logout(
        refresh_token=payload.refresh_token,
        user_id=str(user.id),
        allow_global_purge=not user.is_demo,
    )
    await log_event(
        action=AuditAction.LOGOUT,
        entity_type="User",
        entity_id=user.id,
        actor_id=user.id,
        ip_address=_client_ip(request),
    )
    return APIResponse(data=OkResponse(message="Logged out"))


async def _require_register_otp(payload: RegisterRequest) -> None:
    """Gate signup on the code texted to the mobile, when OTP is on — the
    super-admin's platform switch once set, SMS_OTP_ON_REGISTER before that.

    Fails CLOSED: if the gate is on and the SMS gateway is not configured, signup
    is refused with a clear error rather than quietly waved through — an OTP
    check that opens when its provider is misconfigured is not a check.

    The email/mobile conflict is checked BEFORE the code is consumed. A code is
    single-use and costs a text, so spending it on a signup that was always
    going to be refused for a taken email would charge the user twice.
    """
    if not await sms_service.register_otp_required():
        return
    if not sms_service.is_configured():
        logger.error("register_otp_on_but_sms_not_configured")
        raise ValidationFailedError("Signup is temporarily unavailable. Please try again later.")
    if not payload.otp:
        raise ValidationFailedError("Enter the verification code sent to your mobile.")

    conflict = await user_service.email_or_mobile_taken(
        str(payload.email), payload.mobile, UserRole.CLIENT
    )
    if conflict:
        raise ConflictError(
            f"A user with this {conflict} already exists", details={"field": conflict}
        )
    if not await verify_otp("register", payload.mobile, payload.otp):
        raise InvalidCredentialsError("Invalid or expired verification code")


@router.get("/signup-config", response_model=APIResponse[dict])
async def signup_config():
    """What the signup form needs to know before it draws itself.

    Whether signup wants a texted code, whether forgot-password can text
    one, and whether to show the "Choose your admin" field. The app cannot guess: showing a code box when the server is not asking
    for one makes people wait for a text they do not need and spends a credit on
    each, and not showing it when the server IS asking makes signup impossible.
    Cheap (one indexed read), so no limiter.
    """
    from app.services import broker_search_service

    configured = sms_service.is_configured()
    return APIResponse(
        data={
            "sms_otp": bool(configured and await sms_service.register_otp_required()),
            "reset_by_sms": bool(configured and await sms_service.reset_otp_enabled()),
            # Draw the "Choose your admin" field? Off until the super admin
            # switches it on in Platform settings.
            "admin_picker": await broker_search_service.user_signup_admin_picker_enabled(),
        }
    )


# ── OTP (used by register, forgot-password) ──────────────────────────
@router.post(
    "/otp/request",
    response_model=APIResponse[OkResponse],
    dependencies=[rate_limit("auth")],
)
async def request_otp(payload: OtpRequest):
    """Send a code. Only two purposes are DELIVERED — `register` (to the mobile
    in the body) and `reset_password` (to the account's own mobile).

    This endpoint is public and every delivered text is a paid credit, so it
    does not take a free-form identifier and text it: `register` needs a valid
    10-digit mobile that is not already an account, and `reset_password` only
    ever texts the number already on file. The throttles in `sms_service` sit
    underneath both.
    """
    if payload.purpose not in {"register", "login", "reset_password", "withdrawal"}:
        raise ValidationFailedError("Invalid OTP purpose")

    if payload.purpose == "register":
        # Switched OFF by the super-admin: the form does not ask, so nothing texts.
        if await sms_service.otp_switch() is False:
            raise ValidationFailedError("Mobile verification is not needed right now.")
        mobile = normalize_mobile_in(payload.identifier)
        if not is_valid_mobile_in(mobile):
            raise ValidationFailedError("Enter a valid 10-digit mobile number")
        if await user_service.email_or_mobile_taken("", mobile, UserRole.CLIENT) == "mobile":
            raise ConflictError(
                "This mobile number is already registered. Try signing in instead.",
                details={"field": "mobile"},
            )
        code = await issue_otp("register", mobile)
        try:
            await sms_service.send_otp(mobile, code, payload.name)
        except sms_service.SmsThrottled as e:
            raise ValidationFailedError(str(e)) from e
        except sms_service.SmsError as e:
            # Not hidden: for a signup there is no account to protect, and
            # "a code is on its way" for one that is not is the worst answer.
            raise ValidationFailedError(
                "We could not send the verification code right now. Please try again shortly."
            ) from e
        msg = f"Code sent to {sms_service.mask(mobile)}"
        if settings.APP_ENV == "development":
            msg += f" (dev only: {code})"
        return APIResponse(data=OkResponse(message=msg))

    if payload.purpose == "reset_password":
        return await forgot_password(ForgotPasswordRequest(identifier=payload.identifier))

    # login / withdrawal: nothing delivers these yet. Issued as before.
    code = await issue_otp(payload.purpose, payload.identifier.lower().strip())  # type: ignore[arg-type]
    # NEVER expose the code in the response outside local development.
    if settings.APP_ENV == "development":
        msg = f"OTP sent (dev only: {code})"
    else:
        msg = "If a matching account exists, a code has been sent"
    return APIResponse(data=OkResponse(message=msg))


@router.post(
    "/otp/verify",
    response_model=APIResponse[OkResponse],
    dependencies=[rate_limit("auth")],
)
async def verify_otp_endpoint(payload: OtpVerifyRequest):
    ok = await verify_otp(payload.purpose, payload.identifier.lower().strip(), payload.code)  # type: ignore[arg-type]
    if not ok:
        raise InvalidCredentialsError("Invalid or expired OTP")
    return APIResponse(data=OkResponse(message="OTP verified"))


# ── Forgot / reset ────────────────────────────────────────────────────
@router.post(
    "/forgot-password",
    response_model=APIResponse[OkResponse],
    dependencies=[rate_limit("auth")],
)
async def forgot_password(payload: ForgotPasswordRequest):
    # OTP switched off by the super-admin: no code can be sent, and a password
    # is never reset without one. Same answer for every identifier, so it says
    # nothing about which accounts exist.
    if not await sms_service.reset_otp_enabled():
        raise ValidationFailedError(
            "Password reset by SMS code is turned off right now. Please contact support."
        )
    # Client door — prefer the client row when a number is shared with a
    # staff account, or a broker's row would swallow their own reset.
    user = await user_service.find_by_identifier(
        payload.identifier, roles={UserRole.CLIENT}
    )
    # Don't reveal whether the account exists
    if user:
        code = await issue_otp("reset_password", user.email)
        # This used to stop here: the code was made and stored and sent to
        # nobody, so "forgot password" could not complete for anyone.
        #
        # Every failure below is swallowed on purpose. A throttle or a gateway
        # error that only happens for REAL accounts would be a way to find out
        # which numbers are registered; the operator sees them in the log.
        try:
            await sms_service.send_otp(user.mobile, code, getattr(user, "full_name", None))
        except sms_service.SmsThrottled:
            logger.info("reset_otp_throttled user=%s", user.id)
        except sms_service.SmsError:
            logger.error("reset_otp_not_sent user=%s", user.id)
    return APIResponse(data=OkResponse(message="If an account exists, a reset code has been sent"))


@router.post(
    "/reset-password",
    response_model=APIResponse[OkResponse],
    dependencies=[rate_limit("auth")],
)
async def reset_password(payload: ResetPasswordRequest, request: Request):
    user = await user_service.find_by_identifier(
        payload.identifier, roles={UserRole.CLIENT}
    )
    if user is None:
        raise NotFoundError("Account not found")
    # Admin-tier accounts must use the admin panel password-reset flow.
    # Never allow the public user API to touch admin/broker passwords.
    if user.role in {UserRole.SUPER_ADMIN, UserRole.ADMIN, UserRole.BROKER}:
        raise NotFoundError("Account not found")
    ok = await verify_otp("reset_password", user.email, payload.otp)
    if not ok:
        raise InvalidCredentialsError("Invalid or expired reset code")
    await auth_service.reset_password(user, new_password=payload.new_password)
    await log_event(
        action=AuditAction.PASSWORD_RESET,
        entity_type="User",
        entity_id=user.id,
        actor_id=user.id,
        ip_address=_client_ip(request),
    )
    return APIResponse(data=OkResponse(message="Password updated"))


@router.post("/change-password", response_model=APIResponse[OkResponse])
async def change_password(payload: ChangePasswordRequest, user: CurrentUser, request: Request):
    await auth_service.change_password(user, current=payload.current_password, new=payload.new_password)
    await log_event(
        action=AuditAction.PASSWORD_CHANGE,
        entity_type="User",
        entity_id=user.id,
        actor_id=user.id,
        ip_address=_client_ip(request),
    )
    return APIResponse(data=OkResponse(message="Password updated"))


# ── 2FA ───────────────────────────────────────────────────────────────
@router.post("/2fa/setup", response_model=APIResponse[TwoFASetupResponse])
async def two_fa_setup(user: CurrentUser):
    secret, uri = await auth_service.begin_2fa_setup(user)
    return APIResponse(data=TwoFASetupResponse(secret=secret, provisioning_uri=uri))


@router.post("/2fa/enable", response_model=APIResponse[OkResponse])
async def two_fa_enable(payload: TwoFAEnableRequest, user: CurrentUser):
    backup = await auth_service.confirm_2fa(user, payload.code)
    return APIResponse(
        data=OkResponse(message=f"2FA enabled. Backup codes: {', '.join(backup)}"),
    )


@router.post("/2fa/disable", response_model=APIResponse[OkResponse])
async def two_fa_disable(payload: TwoFADisableRequest, user: CurrentUser):
    await auth_service.disable_2fa(user, password=payload.password, code=payload.code)
    return APIResponse(data=OkResponse(message="2FA disabled"))


# ── Demo login ────────────────────────────────────────────────────────
@router.post(
    "/demo",
    response_model=APIResponse[TokenPair],
    dependencies=[rate_limit("auth")],
)
async def demo_login(request: Request):
    """Log into the shared demo account pre-funded with 🪙5 Lakh virtual money.

    No signup required — returns a full JWT pair immediately. The shared demo
    account is flattened + re-funded to 🪙5,00,000 every 24h (demo_reset_loop).
    Refused on a custom domain whose owner has new sign-ups closed.
    """
    if settings.BRANDING_ENABLED:
        owner = await branding_service.find_owner_by_domain(_signup_host(request))
        if owner is not None:
            _refuse_if_signup_closed(owner)
    pair = await auth_service.create_demo_session(
        ip=_client_ip(request),
        user_agent=request.headers.get("user-agent"),
    )
    return APIResponse(data=pair, message="Demo account ready. 🪙5,00,000 virtual balance credited.")


@router.post(
    "/demo-register",
    response_model=APIResponse[TokenPair],
    status_code=status.HTTP_201_CREATED,
    dependencies=[rate_limit("auth")],
)
async def demo_register(payload: RegisterRequest, request: Request):
    """Create the user's OWN demo account (their name / mobile / email / password
    + a chosen broker), pre-fund it with 🪙5,00,000 virtual money, and log in
    immediately.

    Unlike the shared ``/demo`` account, this is personal: its trades and balance
    are private, and it can later be CONVERTED into a real account
    (``POST /users/me/convert-to-real``) keeping the same login + broker while
    wiping the demo trades and zeroing the balance.
    """
    await _require_register_otp(payload)
    user = await _create_signup_user(payload, is_demo=True, request=request)
    # 🪙5,00,000 in main and 🪙1,00,000 into each of the four segment wallets
    # and the games wallet — trading and games read those, not main.
    from app.services import demo_service as _demo

    await _demo.ensure_demo_funding(user.id)
    # Re-fetch so the token pair's embedded user carries the DEMO flag/balance.
    from app.models.user import User as _User

    fresh = await _User.get(user.id) or user
    pair = await auth_service.mint_login_pair(
        fresh,
        ip=_client_ip(request),
        user_agent=request.headers.get("user-agent"),
    )
    return APIResponse(
        data=pair, message="Demo account ready. 🪙5,00,000 virtual balance credited."
    )
