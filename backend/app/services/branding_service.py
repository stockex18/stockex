"""White-label branding service.

Single source of truth for all branding-related logic:

* Domain normalization + validation.
* Public lookups by ``user_code`` and ``custom_domain``.
* DNS verification (A-record check against ``PLATFORM_PUBLIC_IP``).
* Certbot orchestration handle (the actual subprocess lives in
  ``app.workers.branding_tasks`` so it can run on a Celery worker, not
  in the request thread).
* Logo storage on local disk under ``backend/uploads/logos/``.

Every public function below is a no-op / explicit error when
``settings.BRANDING_ENABLED`` is False, so this module is safe to
import even on Phase-1 deploys where the feature is gated off.
"""

from __future__ import annotations

import logging
import re
import time
from datetime import datetime
from pathlib import Path
from typing import Any, Final

from beanie import PydanticObjectId

from app.core.config import settings
from app.core.exceptions import (
    ConflictError,
    NotFoundError,
    ValidationFailedError,
)
from app.models.user import User, UserRole, UserStatus
from app.utils.time_utils import now_utc

logger = logging.getLogger(__name__)


# ── Constants ────────────────────────────────────────────────────────
LOGO_DIR: Final[Path] = Path("uploads") / "logos"
LOGO_DIR.mkdir(parents=True, exist_ok=True)

MAX_LOGO_BYTES: Final[int] = 2 * 1024 * 1024  # 2 MB
ALLOWED_LOGO_MIMES: Final[set[str]] = {
    "image/png",
    "image/jpeg",
    "image/webp",
    "image/svg+xml",
}
ALLOWED_LOGO_EXTS: Final[dict[str, str]] = {
    "image/png": ".png",
    "image/jpeg": ".jpg",
    "image/webp": ".webp",
    "image/svg+xml": ".svg",
}

# RFC 1035-ish: lowercase letters/digits/hyphens, dot-separated, 1-63 chars
# per label, total length <= 253. Matches what registrars accept.
_DOMAIN_RE = re.compile(
    r"^(?=.{1,253}$)(?:[a-z0-9](?:[a-z0-9-]{0,61}[a-z0-9])?\.)+"
    r"[a-z]{2,63}$"
)

# Custom-domain provisioning lifecycle.
STATUS_PENDING_DNS: Final[str] = "PENDING_DNS"
STATUS_DNS_VERIFIED: Final[str] = "DNS_VERIFIED"
STATUS_PROVISIONING: Final[str] = "PROVISIONING"
STATUS_READY: Final[str] = "READY"
STATUS_FAILED: Final[str] = "FAILED"

# Signup-origin tags stamped on User.signup_origin.
ORIGIN_PLATFORM: Final[str] = "PLATFORM"
ORIGIN_BRANDED_REFERRAL: Final[str] = "BRANDED_REFERRAL"
ORIGIN_CUSTOM_DOMAIN: Final[str] = "CUSTOM_DOMAIN"

#: Who may own a brand (logo, brand name, custom domain). Admins only at
#: first; brokers and sub-brokers joined on 22 Dec 2026 (client request:
#: "domain feature for broker as well"). No per-broker permission switch.
BRAND_OWNER_ROLES: Final[frozenset[UserRole]] = frozenset({UserRole.ADMIN, UserRole.BROKER})

#: Admins / brokers (by `user_code`) whose own custom domain and referral code
#: open NO new accounts: no Register, no Try Demo, the domain's home and
#: marketing pages go to login, and the server refuses those sign-ups. They add
#: clients themselves from the panel. Add or remove a code here and deploy.
SIGNUP_CLOSED_OWNER_CODES: Final[frozenset[str]] = frozenset({
    "BRK68391460",  # Rajesh — "RP Stocks", rpstocks.shop (client request, 23 Dec 2026)
})


def is_signup_closed(owner: User | None) -> bool:
    """Are new sign-ups closed on this owner's domain and referral code?"""
    code = (getattr(owner, "user_code", None) or "").strip().upper()
    return bool(code) and code in SIGNUP_CLOSED_OWNER_CODES


_closed_ids_cache: dict[str, Any] = {"at": 0.0, "codes": None, "ids": []}


async def signup_closed_owner_ids() -> list[PydanticObjectId]:
    """Ids of the owners in `SIGNUP_CLOSED_OWNER_CODES`. Kept for a minute
    (the broker picker asks on every keystroke); none when the list is empty.
    If the lookup fails it answers "none" with a warning, so the broker
    picker keeps working exactly as it did before this rule."""
    if not SIGNUP_CLOSED_OWNER_CODES:
        return []
    c = _closed_ids_cache
    now = time.monotonic()
    if c["codes"] == SIGNUP_CLOSED_OWNER_CODES and now - c["at"] < 60:
        return c["ids"]
    try:
        rows = await User.find(
            {"user_code": {"$in": sorted(SIGNUP_CLOSED_OWNER_CODES)}}
        ).to_list()
    except Exception:  # noqa: BLE001
        logger.warning("signup_closed_owner_ids_lookup_failed", exc_info=True)
        return []
    c.update(at=now, codes=SIGNUP_CLOSED_OWNER_CODES, ids=[r.id for r in rows])
    return c["ids"]


def is_under_closed_owner(broker: User, closed_ids) -> bool:
    """Is `broker` a sign-ups-closed owner, or under one (a broker higher up
    its chain, or its admin)? Such a broker takes no client by sign-up pick
    or by profile switch: its owner adds clients from the panel (client
    request, 23 Dec 2026)."""
    if not closed_ids:
        return False
    chain = {
        getattr(broker, "id", None),
        getattr(broker, "assigned_admin_id", None),
        *(getattr(broker, "broker_ancestry", None) or []),
    }
    return any(i in chain for i in closed_ids)


async def broker_switch_locked_by(user: User) -> User | None:
    """The sign-ups-closed owner above `user` (their broker, a broker higher
    up their chain, or their admin), or None. Such an owner adds clients
    from the panel, so those clients can't move themselves to another broker
    from their profile either (client request, 23 Dec 2026)."""
    if not SIGNUP_CLOSED_OWNER_CODES:
        return None
    ids = [
        i
        for i in (
            getattr(user, "assigned_broker_id", None),
            *(getattr(user, "broker_ancestry", None) or []),
            getattr(user, "assigned_admin_id", None),
        )
        if i
    ]
    if not ids:
        return None
    owners = await User.find({"_id": {"$in": list(dict.fromkeys(ids))}}).to_list()
    return next((o for o in owners if is_signup_closed(o)), None)


# ── Helpers ──────────────────────────────────────────────────────────
def _ensure_enabled() -> None:
    if not settings.BRANDING_ENABLED:
        # Caller decides whether to surface a 503 or silently skip; we
        # just raise so it's an explicit decision.
        raise ValidationFailedError(
            "Branding feature is disabled (set BRANDING_ENABLED=true)"
        )


def _require_brand_owner(user: User) -> None:
    if user.role not in BRAND_OWNER_ROLES:
        raise ValidationFailedError("Branding is only available for admin and broker accounts")


def _is_active_brand_owner(user: User | None) -> bool:
    """An ADMIN or a real (non-demo) BROKER whose account is ACTIVE."""
    return (
        user is not None
        and user.role in BRAND_OWNER_ROLES
        and user.status == UserStatus.ACTIVE
        and not getattr(user, "is_demo", False)
    )


def has_branding(user: User) -> bool:
    """Has this owner set anything of their own — a logo, a brand name or
    a live custom domain? Only the white-label fields count: a broker's
    plain display name (the one the signup broker-search shows) does NOT,
    so brokers who only ever set that keep showing their admin's brand."""
    return bool(
        user.brand_name
        or user.logo_url
        or (user.custom_domain and user.custom_domain_status == STATUS_READY)
    )


def normalize_domain(raw: str | None) -> str | None:
    """Strip scheme / leading-www / trailing slash + lowercase.

    Returns ``None`` for empty input. Raises ValidationFailedError if
    the result doesn't look like a valid public hostname.
    """
    if raw is None:
        return None
    v = raw.strip().lower()
    if not v:
        return None
    # Strip scheme
    if "://" in v:
        v = v.split("://", 1)[1]
    # Drop path/query
    v = v.split("/", 1)[0].split("?", 1)[0]
    # Drop port
    v = v.split(":", 1)[0]
    # Drop leading www. — we always cover both apex + www in certbot.
    if v.startswith("www."):
        v = v[4:]
    if not _DOMAIN_RE.match(v):
        raise ValidationFailedError(
            f"'{raw}' is not a valid domain (e.g. mybroker.com)"
        )
    return v


def normalize_user_code(raw: str | None) -> str | None:
    if raw is None:
        return None
    v = raw.strip().upper()
    return v or None


def to_branding_payload(admin: User) -> dict:
    """Public-safe branding fields for a brand owner — an admin or a
    broker (used by /by-code, /by-domain, /me/branding). Hides any
    internal/PII data. `admin_id` is kept as the key name for older
    clients; it is the OWNER's id, whichever role they have.

    `custom_domain_last_error` is included because the admin-side UI
    needs it to render the FAILED panel inline without a second
    /domain/status call. The string is operator-friendly (DNS error
    messages, certbot stderr summaries) — not sensitive — so it's
    safe to surface even on the public endpoints (they only return
    it when status == FAILED, which is a transient state public
    callers won't typically see anyway).
    """
    return {
        "admin_id": str(admin.id),
        "owner_role": getattr(admin.role, "value", admin.role),
        "user_code": admin.user_code,
        "brand_name": admin.brand_name,
        "logo_url": admin.logo_url,
        "custom_domain": admin.custom_domain,
        "custom_domain_status": admin.custom_domain_status,
        "custom_domain_last_error": admin.custom_domain_last_error,
        # New sign-ups closed on this owner's domain / referral code.
        "signup_disabled": is_signup_closed(admin),
    }


# ── Public lookups ────────────────────────────────────────────────────
async def find_owner_by_user_code(user_code: str | None) -> User | None:
    """An active brand owner — ADMIN or (non-demo) BROKER — by `user_code`.
    Case-insensitive. ``None`` for missing / other roles / inactive, so
    the caller maps it to a clean 404 without leaking which case hit."""
    code = normalize_user_code(user_code)
    if not code:
        return None
    user = await User.find_one(User.user_code == code)
    return user if _is_active_brand_owner(user) else None


async def find_platform_super_admin() -> User | None:
    """Return the platform-default super admin so the user app can
    render their branding (logo + brand_name + favicon) when the
    visitor isn't on a specific tenant's domain or referral link.

    Without this, the platform host (stockex.com) had no
    branding source at all — BrandingProvider stayed null and the
    auth screens fell back to the hard-coded StockEx glyph.
    Picking the OLDEST active SUPER_ADMIN matches the bootstrap
    seed's single-super-admin assumption while still being safe in
    multi-super-admin deployments (the founding row wins).
    """
    coll = User.get_motor_collection()
    doc = await coll.find_one(
        {
            "role": UserRole.SUPER_ADMIN.value,
            "status": UserStatus.ACTIVE.value,
        },
        sort=[("created_at", 1)],
    )
    if doc is None:
        return None
    return await User.get(doc["_id"])


async def find_owner_by_domain(domain: str | None) -> User | None:
    """The admin or broker whose ``custom_domain`` this is, else None.

    A leading ``www.`` is stripped, so ``www.broker.com`` resolves to the
    owner who saved ``broker.com``.
    """
    try:
        norm = normalize_domain(domain)
    except ValidationFailedError:
        return None
    if not norm:
        return None
    user = await User.find_one(User.custom_domain == norm)
    return user if _is_active_brand_owner(user) else None


def _chain_ids(user: User) -> list[PydanticObjectId]:
    """Ids whose brand `user` may show, NEAREST first (client decision,
    22 Dec 2026: "nearest wins").

    * An admin or broker starts with themselves.
    * Then the broker above: a client's own broker, a sub-broker's parent.
    * Then the rest of the broker chain, nearest first. `broker_ancestry`
      is stored root-first (a client's ends with their own broker, a
      broker's ends with their parent), so it is read backwards.
    * Then the admin.
    """
    out: list[PydanticObjectId] = []
    if user.role in BRAND_OWNER_ROLES:
        out.append(user.id)
    if user.role != UserRole.ADMIN:
        if user.assigned_broker_id:
            out.append(user.assigned_broker_id)
        out.extend(reversed(list(user.broker_ancestry or [])))
        if user.assigned_admin_id:
            out.append(user.assigned_admin_id)
    seen: set = set()
    return [x for x in out if x and not (x in seen or seen.add(x))]


async def resolve_brand_owner(user: User | None) -> User | None:
    """The NEAREST admin or broker above (or at) `user` who has set any
    branding of their own, else None (the caller falls back to the
    platform brand). A blocked, demo or brand-less link is skipped."""
    if user is None:
        return None
    ids = _chain_ids(user)
    if not ids:
        return None
    found = {u.id: u for u in await User.find({"_id": {"$in": ids}}).to_list()}
    for i in ids:
        owner = user if i == user.id else found.get(i)
        if _is_active_brand_owner(owner) and has_branding(owner):
            return owner
    return None


async def signup_branding_payload(owner: User) -> dict:
    """Branding for a visitor arriving on `owner`'s domain or referral
    link, before login: the nearest brand at or above `owner` (their own
    when they have one), plus WHO a signup there belongs to — `owner`
    themselves, whatever brand is shown. A broker with no logo of their
    own shows their admin's, yet their signups still land under them."""
    shown = await resolve_brand_owner(owner) or owner
    out = to_branding_payload(shown)
    out.update(
        signup_owner_id=str(owner.id),
        signup_owner_role=getattr(owner.role, "value", owner.role),
        signup_owner_code=owner.user_code,
        # The signup OWNER's setting, not the shown brand's: it is their
        # domain / link the visitor is on.
        signup_owner_signup_disabled=is_signup_closed(owner),
    )
    return out


async def brand_domain_for_user(user: User) -> str | None:
    """Return the READY ``custom_domain`` of the brand `user` sees (the
    nearest admin or broker with branding), or ``None`` when there is no
    branded domain to land on.

    Used so cross-app handoffs (e.g. admin "Login as user" impersonation)
    open DIRECTLY on the tenant's own host instead of the shared platform
    origin. Landing on the platform first triggers the white-label
    ``#wl=`` redirect, which restores tokens but NOT the auth-store user
    on the destination domain → the terminal guard bounces back to
    ``/login``. Going straight to the branded host avoids that hop.
    """
    if not settings.BRANDING_ENABLED:
        return None
    owner = await resolve_brand_owner(user)
    if owner is None or not owner.custom_domain or owner.custom_domain_status != STATUS_READY:
        return None
    return owner.custom_domain


async def all_active_custom_domains() -> list[str]:
    """Used by the dynamic CORS allow-list. Returns lowercase apex
    domains for every admin and broker currently in READY status. Cheap
    query — the partial-unique index on `custom_domain` makes this an
    O(k) scan where k = owners with a domain set."""
    if not settings.BRANDING_ENABLED:
        return []
    coll = User.get_motor_collection()
    cursor = coll.find(
        {
            "custom_domain": {"$ne": None},
            "custom_domain_status": STATUS_READY,
            "role": {"$in": [r.value for r in BRAND_OWNER_ROLES]},
            "status": UserStatus.ACTIVE.value,
        },
        {"custom_domain": 1},
    )
    return [doc["custom_domain"] async for doc in cursor]


# ── Admin-side mutations ──────────────────────────────────────────────
async def update_branding(
    *,
    admin: User,
    brand_name: str | None = None,
    custom_domain: str | None = None,
    clear_custom_domain: bool = False,
) -> User:
    """Update brand_name and/or custom_domain on an ADMIN or BROKER user.

    Setting ``custom_domain`` to a new value flips status to
    ``PENDING_DNS`` and clears any prior cert error, so the verify
    flow restarts cleanly. Pass ``clear_custom_domain=True`` to
    disconnect (status, error and verified_at are also cleared so
    the row looks pristine — the cert on disk is left alone).
    """
    _ensure_enabled()
    _require_brand_owner(admin)

    if brand_name is not None:
        # Empty string clears the brand name (frontend falls back to
        # the platform default), which is a deliberate user action.
        admin.brand_name = brand_name.strip() or None

    if clear_custom_domain:
        admin.custom_domain = None
        admin.custom_domain_status = None
        admin.custom_domain_last_error = None
        admin.custom_domain_verified_at = None
    elif custom_domain is not None:
        norm = normalize_domain(custom_domain)
        if norm and norm != admin.custom_domain:
            # Uniqueness is enforced by the sparse-unique Mongo index
            # too (race-safe), but we check here for a clean 409.
            existing = await User.find_one(
                {"custom_domain": norm, "_id": {"$ne": admin.id}}
            )
            if existing is not None:
                raise ConflictError(
                    f"Domain '{norm}' is already connected to another account",
                    details={"field": "custom_domain"},
                )
            admin.custom_domain = norm
            admin.custom_domain_status = STATUS_PENDING_DNS
            admin.custom_domain_last_error = None
            admin.custom_domain_verified_at = None

    await admin.save()
    return admin


async def save_logo(admin: User, *, content: bytes, mime: str) -> User:
    """Persist an uploaded logo to disk and update ``logo_url``.

    File is named ``logo-<admin_id>-<unix_ms>.<ext>`` so a refresh
    busts the CDN/browser cache automatically. Old logo (if any) is
    best-effort deleted to keep the dir from growing unbounded.
    """
    _ensure_enabled()
    _require_brand_owner(admin)
    if mime not in ALLOWED_LOGO_MIMES:
        raise ValidationFailedError(
            f"Unsupported logo mime '{mime}'. Allowed: "
            + ", ".join(sorted(ALLOWED_LOGO_MIMES))
        )
    if len(content) == 0:
        raise ValidationFailedError("Logo file is empty")
    if len(content) > MAX_LOGO_BYTES:
        raise ValidationFailedError(
            f"Logo too large ({len(content)} bytes). Max {MAX_LOGO_BYTES} bytes."
        )

    ext = ALLOWED_LOGO_EXTS[mime]
    ts_ms = int(now_utc().timestamp() * 1000)
    filename = f"logo-{admin.id}-{ts_ms}{ext}"
    path = LOGO_DIR / filename
    path.write_bytes(content)

    # Best-effort delete old file (different name → never collides).
    if admin.logo_url:
        try:
            old_name = Path(admin.logo_url).name
            old_path = LOGO_DIR / old_name
            if old_path.exists() and old_path != path:
                old_path.unlink()
        except Exception:  # pragma: no cover
            logger.exception("branding_old_logo_unlink_failed url=%s", admin.logo_url)

    admin.logo_url = f"/uploads/logos/{filename}"
    await admin.save()
    return admin


# ── DNS + SSL provisioning ────────────────────────────────────────────
async def check_dns_a_record(domain: str) -> tuple[bool, str | None]:
    """Resolve A records for both apex + www and confirm at least one
    points at ``settings.PLATFORM_PUBLIC_IP``.

    Returns ``(ok, error_message_or_None)``. Designed to be called
    from the verify endpoint *before* enqueuing certbot — bad DNS
    means certbot would fail anyway, and we'd waste a Let's Encrypt
    rate-limit slot.
    """
    target_ip = (settings.PLATFORM_PUBLIC_IP or "").strip()
    if not target_ip:
        return False, (
            "PLATFORM_PUBLIC_IP is not configured on the server; "
            "cannot verify DNS until the operator sets it."
        )

    try:
        import dns.resolver  # type: ignore
        import dns.exception  # type: ignore
    except ImportError:
        return False, (
            "dnspython is not installed in the backend env; "
            "run `pip install dnspython` and redeploy."
        )

    apex_ok = False
    www_ok = False
    seen: list[str] = []

    # Bypass the system resolver (e.g. systemd-resolved, dnsmasq) and
    # query Google + Cloudflare directly. Two reasons:
    #   1. The system resolver aggressively caches NXDOMAIN. If an admin
    #      added their A records minutes after we first checked, the
    #      negative cache (typically 15s–1h) keeps returning NXDOMAIN
    #      until it expires — manifesting as the bug where `dig` from
    #      the same host shows the right IP but our verify endpoint
    #      keeps failing.
    #   2. Public resolvers see the latest authoritative answer fastest
    #      and have no per-tenant negative cache that can wedge us.
    # Hardcoded list is fine — these are rock-solid and we just need a
    # working answer; if all four are down DNS itself is broken.
    resolver = dns.resolver.Resolver(configure=False)
    resolver.nameservers = ["8.8.8.8", "1.1.1.1", "8.8.4.4", "1.0.0.1"]
    resolver.lifetime = 5.0
    resolver.timeout = 5.0
    # Disable our own negative cache so a stale NXDOMAIN from this
    # process can't bite a subsequent retry inside the same worker.
    resolver.cache = None

    for host, target_flag in ((domain, "apex"), (f"www.{domain}", "www")):
        try:
            answers = resolver.resolve(host, "A")
            ips = {rdata.address for rdata in answers}
            seen.append(f"{host}={','.join(sorted(ips)) or 'none'}")
            if target_ip in ips:
                if target_flag == "apex":
                    apex_ok = True
                else:
                    www_ok = True
        except dns.exception.DNSException as exc:
            seen.append(f"{host}=ERR({exc.__class__.__name__})")

    # Apex MUST resolve to us (it's the canonical record). www is
    # nice-to-have — if it doesn't, we let certbot fail naturally on
    # that name and surface the error.
    if not apex_ok:
        return False, (
            f"A record for {domain} does not point to {target_ip}. "
            f"Found: {'; '.join(seen)}"
        )
    return True, None


async def resolve_dns_preview(domain: str) -> dict:
    """Return a side-by-side preview of the apex + www A records vs the
    expected ``PLATFORM_PUBLIC_IP``. Used by the admin UI to show the
    current registrar values right next to "Update to" so the admin can
    confidently spot exactly which records need editing.

    Shape (always returns this shape, even on errors):
    ::
        {
            "expected_ip": "82.25.110.52",
            "apex": {"current": ["84.32.84.32"], "ok": False, "error": None},
            "www":  {"current": [],              "ok": False, "error": "NXDOMAIN"},
        }

    Where ``ok`` means at least one resolved A record matches
    ``expected_ip``. Errors are returned per-host (NXDOMAIN, timeout)
    so the UI can render them inline without a 500.
    """
    expected_ip = (settings.PLATFORM_PUBLIC_IP or "").strip()
    out: dict = {
        "expected_ip": expected_ip or None,
        "apex": {"current": [], "ok": False, "error": None},
        "www": {"current": [], "ok": False, "error": None},
    }
    if not expected_ip:
        out["apex"]["error"] = "PLATFORM_PUBLIC_IP not configured on server"
        out["www"]["error"] = out["apex"]["error"]
        return out

    norm = normalize_domain(domain)
    if not norm:
        out["apex"]["error"] = "Invalid domain"
        out["www"]["error"] = "Invalid domain"
        return out

    try:
        import dns.resolver  # type: ignore
        import dns.exception  # type: ignore
    except ImportError:
        out["apex"]["error"] = "dnspython not installed in backend"
        out["www"]["error"] = out["apex"]["error"]
        return out

    # Same public-resolver bypass as check_dns_a_record — see comment
    # there for rationale (avoids stale system NXDOMAIN cache).
    resolver = dns.resolver.Resolver(configure=False)
    resolver.nameservers = ["8.8.8.8", "1.1.1.1", "8.8.4.4", "1.0.0.1"]
    resolver.lifetime = 5.0
    resolver.timeout = 5.0
    resolver.cache = None

    for host, key in ((norm, "apex"), (f"www.{norm}", "www")):
        try:
            answers = resolver.resolve(host, "A")
            ips = sorted({rdata.address for rdata in answers})
            out[key]["current"] = ips
            out[key]["ok"] = expected_ip in ips
        except dns.exception.DNSException as exc:
            out[key]["error"] = exc.__class__.__name__
    return out


async def begin_domain_verification(admin: User) -> User:
    """Trigger DNS check + enqueue cert-provisioning Celery task.

    Mutates the admin's status fields synchronously so the UI poll
    sees progress within the same tick. The actual ``certbot`` call
    happens on a worker (see ``app.workers.branding_tasks``).
    """
    _ensure_enabled()
    _require_brand_owner(admin)
    if not admin.custom_domain:
        raise ValidationFailedError(
            "No custom_domain set. Save a domain first via PUT /admin/branding."
        )

    ok, err = await check_dns_a_record(admin.custom_domain)
    if not ok:
        admin.custom_domain_status = STATUS_FAILED
        admin.custom_domain_last_error = err or "DNS check failed"
        await admin.save()
        return admin

    admin.custom_domain_status = STATUS_PROVISIONING
    admin.custom_domain_last_error = None
    await admin.save()

    # Enqueue the Celery task. We import lazily so that boot ordering
    # (workers module imports models which imports services which
    # could import workers...) stays acyclic.
    try:
        from app.workers.branding_tasks import provision_ssl

        provision_ssl.delay(str(admin.id))
    except Exception:  # pragma: no cover
        logger.exception("branding_provision_ssl_enqueue_failed admin_id=%s", admin.id)
        admin.custom_domain_status = STATUS_FAILED
        admin.custom_domain_last_error = (
            "Failed to enqueue SSL provisioning task. "
            "Check Celery worker is running and CELERY_BROKER_URL is set."
        )
        await admin.save()
    return admin


async def disconnect_domain(admin: User) -> User:
    """Clear ``custom_domain`` + status. Cert on disk is left alone
    (harmless until expiry) so re-connecting later is fast."""
    _ensure_enabled()
    _require_brand_owner(admin)
    admin.custom_domain = None
    admin.custom_domain_status = None
    admin.custom_domain_last_error = None
    admin.custom_domain_verified_at = None
    await admin.save()
    return admin


# ── Status mutators (used by the Celery worker) ──────────────────────
async def mark_domain_ready(admin_id: PydanticObjectId | str) -> None:
    user = await User.get(PydanticObjectId(str(admin_id)))
    if user is None:
        return
    user.custom_domain_status = STATUS_READY
    user.custom_domain_last_error = None
    user.custom_domain_verified_at = now_utc()
    await user.save()


async def mark_domain_failed(
    admin_id: PydanticObjectId | str, error: str
) -> None:
    user = await User.get(PydanticObjectId(str(admin_id)))
    if user is None:
        return
    user.custom_domain_status = STATUS_FAILED
    user.custom_domain_last_error = (error or "")[:500]
    user.custom_domain_verified_at = now_utc()
    await user.save()
