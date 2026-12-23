"""New sign-ups can be closed for an admin's / broker's own domain and link.

Client request, 23 Dec 2026 (broker "RP Stocks"): no Register and no Try Demo on
their custom domain, the domain's home page goes straight to login, and their
own referral link opens no accounts either. They add clients themselves from
the panel. The server refuses those sign-ups, so hiding the buttons is not the
only thing standing in the way.

The owners are listed in `branding_service.SIGNUP_CLOSED_OWNER_CODES`.
"""

from __future__ import annotations

import asyncio
from types import SimpleNamespace

import pytest
from beanie import PydanticObjectId

from app.api.v1.user import auth as user_auth
from app.core.exceptions import ValidationFailedError
from app.models.user import UserRole, UserStatus
from app.services import branding_service as svc
from app.services import broker_search_service as bss

CODE = "BRKTEST0001"


def _owner(role=UserRole.BROKER, **kw):
    d = {
        "id": PydanticObjectId(),
        "role": role,
        "status": UserStatus.ACTIVE,
        "is_demo": False,
        "user_code": CODE,
        "full_name": "Rajesh",
        "brand_name": "RP Stocks",
        "logo_url": None,
        "custom_domain": "rpstocks.shop",
        "custom_domain_status": "READY",
        "custom_domain_last_error": None,
        "assigned_admin_id": PydanticObjectId(),
        "assigned_broker_id": None,
        "broker_ancestry": [],
    }
    d.update(kw)
    return SimpleNamespace(**d)


@pytest.fixture
def closed(monkeypatch):
    """Close sign-ups for CODE, the way an edit to the code list would."""
    monkeypatch.setattr(svc, "SIGNUP_CLOSED_OWNER_CODES", frozenset({CODE}))


# ── The list ─────────────────────────────────────────────────────────
def test_rajesh_is_on_the_list():
    assert "BRK68391460" in svc.SIGNUP_CLOSED_OWNER_CODES


def test_matching_is_by_user_code_case_insensitive(closed):
    assert svc.is_signup_closed(_owner())
    assert svc.is_signup_closed(_owner(user_code=CODE.lower()))
    assert not svc.is_signup_closed(_owner(user_code="BRKOTHER01"))
    assert not svc.is_signup_closed(None)
    assert not svc.is_signup_closed(_owner(user_code=None))


def test_payloads_carry_it(closed):
    assert svc.to_branding_payload(_owner())["signup_disabled"] is True
    assert svc.to_branding_payload(_owner(user_code="BRKOTHER01"))["signup_disabled"] is False


def test_the_signup_payload_reports_the_signup_owners_setting(monkeypatch, closed):
    # A broker with no brand of their own shows their admin's brand, but it is
    # THEIR setting that decides — it is their domain / link.
    admin = _owner(UserRole.ADMIN, user_code="ADMOTHER01", brand_name="Admin Brand")
    broker = _owner(brand_name=None, custom_domain=None)

    async def nearest(_u):
        return admin

    monkeypatch.setattr(svc, "resolve_brand_owner", nearest)
    out = asyncio.run(svc.signup_branding_payload(broker))
    assert out["brand_name"] == "Admin Brand"
    assert out["signup_owner_signup_disabled"] is True


# ── The server refuses ───────────────────────────────────────────────
def _payload(**kw):
    base = {"referral_code": None, "broker_id": None, "admin_id": None}
    base.update(kw)
    return SimpleNamespace(**base)


def _request(origin):
    return SimpleNamespace(headers={"origin": origin}, client=None)


@pytest.fixture
def owner_lookup(monkeypatch):
    state = {"owner": _owner()}

    async def by_domain(host):
        return state["owner"] if host == "rpstocks.shop" else None

    async def by_code(code):
        return state["owner"] if code == CODE else None

    async def no_referrer(_code):
        return None

    async def picker_off():
        return False

    monkeypatch.setattr(user_auth.settings, "BRANDING_ENABLED", True)
    monkeypatch.setattr(svc, "find_owner_by_domain", by_domain)
    monkeypatch.setattr(svc, "find_owner_by_user_code", by_code)
    monkeypatch.setattr(user_auth.referral_service, "resolve_referrer", no_referrer)
    monkeypatch.setattr(bss, "user_signup_admin_picker_enabled", picker_off)
    return state


def _place(payload, origin):
    return asyncio.run(user_auth._resolve_signup_placement(payload, _request(origin)))


def test_an_owner_not_on_the_list_signs_up_as_before(owner_lookup):
    _, broker_id, _, origin, _ = _place(_payload(), "https://rpstocks.shop")
    assert (broker_id, origin) == (owner_lookup["owner"].id, "CUSTOM_DOMAIN")


def test_closed_signup_is_refused_on_the_domain(owner_lookup, closed):
    with pytest.raises(ValidationFailedError, match="Sign-up isn't available here"):
        _place(_payload(), "https://rpstocks.shop")


def test_closed_signup_is_refused_on_the_owners_referral_link(owner_lookup, closed):
    with pytest.raises(ValidationFailedError, match="contact RP Stocks"):
        _place(_payload(referral_code=CODE), "https://stockex.live")


def test_the_refusal_does_not_reopen_the_signup_picker(owner_lookup, closed):
    # The form reopens its picker on errors that mention "broker" or "admin".
    with pytest.raises(ValidationFailedError) as e:
        _place(_payload(), "https://rpstocks.shop")
    msg = str(e.value).lower()
    assert "broker" not in msg and "admin" not in msg


def test_the_shared_demo_is_refused_on_a_closed_domain(owner_lookup, closed, monkeypatch):
    called = {}

    async def session(**_k):
        called["yes"] = True
        return {}

    monkeypatch.setattr(user_auth.auth_service, "create_demo_session", session)
    with pytest.raises(ValidationFailedError):
        asyncio.run(user_auth.demo_login(_request("https://rpstocks.shop")))
    assert "yes" not in called
    # stockex.live is untouched.
    asyncio.run(user_auth.demo_login(_request("https://stockex.live")))
    assert called.get("yes") is True
