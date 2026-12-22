"""Brokers and sub-brokers can brand too — logo, name and their own domain.

Client request, 22 Dec 2026. The client's three decisions are pinned here:

* every broker and sub-broker may connect a domain (no permission switch);
* a user sees the NEAREST brand: their broker's, else a parent broker's,
  … else their admin's;
* "the domain decides" at signup: on a broker's own domain or link the user
  goes straight under that broker; on an admin's, they pick one of that
  admin's brokers. stockex.live and ordinary referrals are unchanged.
"""

from __future__ import annotations

import asyncio
import inspect
from types import SimpleNamespace

import pytest
from beanie import PydanticObjectId

from app.api.v1.user import auth as user_auth
from app.core.exceptions import ValidationFailedError
from app.models.user import UserRole, UserStatus
from app.services import branding_service as svc
from app.services import broker_search_service as bss


def _user(role, **kw):
    d = {
        "id": PydanticObjectId(),
        "role": role,
        "status": UserStatus.ACTIVE,
        "is_demo": False,
        "user_code": f"{role.value[:3]}{PydanticObjectId()}"[:11],
        "full_name": None,
        "brand_name": None,
        "logo_url": None,
        "custom_domain": None,
        "custom_domain_status": None,
        "custom_domain_last_error": None,
        "assigned_admin_id": None,
        "assigned_broker_id": None,
        "broker_ancestry": [],
    }
    d.update(kw)
    return SimpleNamespace(**d)


@pytest.fixture
def tree():
    """admin → broker → sub-broker → client."""
    admin = _user(UserRole.ADMIN)
    broker = _user(UserRole.BROKER, assigned_admin_id=admin.id)
    sub = _user(
        UserRole.BROKER,
        assigned_admin_id=admin.id,
        assigned_broker_id=broker.id,
        broker_ancestry=[broker.id],
    )
    client = _user(
        UserRole.CLIENT,
        assigned_admin_id=admin.id,
        assigned_broker_id=sub.id,
        broker_ancestry=[broker.id, sub.id],
    )
    return SimpleNamespace(admin=admin, broker=broker, sub=sub, client=client)


# ── Who may own a brand ──────────────────────────────────────────────
def test_admins_and_brokers_may_own_a_brand():
    assert svc.BRAND_OWNER_ROLES == {UserRole.ADMIN, UserRole.BROKER}


def test_a_client_still_may_not():
    with pytest.raises(ValidationFailedError):
        svc._require_brand_owner(_user(UserRole.CLIENT))


def test_a_demo_or_blocked_broker_owns_nothing():
    assert not svc._is_active_brand_owner(_user(UserRole.BROKER, is_demo=True))
    assert not svc._is_active_brand_owner(_user(UserRole.BROKER, status=UserStatus.BLOCKED))
    assert svc._is_active_brand_owner(_user(UserRole.BROKER))


def test_save_logo_verify_and_disconnect_accept_a_broker():
    for fn in (svc.update_branding, svc.save_logo, svc.begin_domain_verification, svc.disconnect_domain):
        src = inspect.getsource(fn)
        assert "_require_brand_owner(admin)" in src, fn.__name__
        assert "UserRole.ADMIN" not in src, fn.__name__


def test_cors_allows_brokers_domains_too():
    assert "BRAND_OWNER_ROLES" in inspect.getsource(svc.all_active_custom_domains)


def test_only_white_label_fields_count_as_branding():
    assert not svc.has_branding(_user(UserRole.BROKER))
    assert svc.has_branding(_user(UserRole.BROKER, logo_url="/x.png"))
    assert svc.has_branding(_user(UserRole.BROKER, brand_name="RP"))
    # A domain counts only once it is live.
    assert not svc.has_branding(_user(UserRole.BROKER, custom_domain="a.shop", custom_domain_status="PENDING_DNS"))
    assert svc.has_branding(_user(UserRole.BROKER, custom_domain="a.shop", custom_domain_status="READY"))


# ── Nearest wins ─────────────────────────────────────────────────────
def test_the_chain_is_nearest_first(tree):
    t = tree
    assert svc._chain_ids(t.client) == [t.sub.id, t.broker.id, t.admin.id]
    assert svc._chain_ids(t.sub) == [t.sub.id, t.broker.id, t.admin.id]
    assert svc._chain_ids(t.broker) == [t.broker.id, t.admin.id]
    assert svc._chain_ids(t.admin) == [t.admin.id]


def _resolve(monkeypatch, tree, who):
    everyone = [tree.admin, tree.broker, tree.sub, tree.client]

    class _Q:
        def __init__(self, ids):
            self.ids = ids

        async def to_list(self):
            return [u for u in everyone if u.id in self.ids]

    monkeypatch.setattr(svc.User, "find", lambda q: _Q(set(q["_id"]["$in"])))
    return asyncio.run(svc.resolve_brand_owner(who))


def test_nobody_branded_means_platform_brand(monkeypatch, tree):
    assert _resolve(monkeypatch, tree, tree.client) is None


def test_the_admins_brand_reaches_everyone_below(monkeypatch, tree):
    tree.admin.logo_url = "/a.png"
    for who in (tree.client, tree.sub, tree.broker, tree.admin):
        assert _resolve(monkeypatch, tree, who) is tree.admin


def test_a_parent_broker_beats_the_admin(monkeypatch, tree):
    tree.admin.logo_url = "/a.png"
    tree.broker.brand_name = "Parent"
    assert _resolve(monkeypatch, tree, tree.client) is tree.broker
    assert _resolve(monkeypatch, tree, tree.sub) is tree.broker


def test_the_users_own_broker_beats_everyone(monkeypatch, tree):
    tree.admin.logo_url = "/a.png"
    tree.broker.brand_name = "Parent"
    tree.sub.custom_domain, tree.sub.custom_domain_status = "rpstocks.shop", "READY"
    assert _resolve(monkeypatch, tree, tree.client) is tree.sub


def test_a_blocked_broker_is_skipped(monkeypatch, tree):
    tree.admin.logo_url = "/a.png"
    tree.sub.brand_name = "Sub"
    tree.sub.status = UserStatus.BLOCKED
    assert _resolve(monkeypatch, tree, tree.client) is tree.admin


# ── Signup: the domain decides ───────────────────────────────────────
def _payload(**kw):
    base = {"referral_code": None, "broker_id": None, "admin_id": None}
    base.update(kw)
    return SimpleNamespace(**base)


def _request(origin="https://rpstocks.shop"):
    return SimpleNamespace(headers={"origin": origin}, client=None)


@pytest.fixture
def signup(monkeypatch, tree):
    state = {"domain_owner": None, "code_owner": None, "picker_on": False, "referrer": None}
    other_admin = _user(UserRole.ADMIN)
    brokers = {
        "own": _user(UserRole.BROKER, assigned_admin_id=tree.admin.id, broker_ancestry=[]),
        "other": _user(UserRole.BROKER, assigned_admin_id=other_admin.id),
    }

    async def by_domain(host):
        return state["domain_owner"] if host == "rpstocks.shop" else None

    async def by_code(code):
        return state["code_owner"] if code == "OWNERCODE" else None

    async def picker_on():
        return state["picker_on"]

    async def visible_broker(bid):
        return brokers.get(bid)

    async def referrer(_code):
        return state["referrer"]

    monkeypatch.setattr(user_auth.settings, "BRANDING_ENABLED", True)
    monkeypatch.setattr(svc, "find_owner_by_domain", by_domain)
    monkeypatch.setattr(svc, "find_owner_by_user_code", by_code)
    monkeypatch.setattr(bss, "user_signup_admin_picker_enabled", picker_on)
    monkeypatch.setattr(bss, "resolve_active_visible_broker", visible_broker)
    monkeypatch.setattr(user_auth.referral_service, "resolve_referrer", referrer)
    state["brokers"] = brokers
    return state


def _place(payload, request=None):
    return asyncio.run(user_auth._resolve_signup_placement(payload, request or _request()))


def test_on_a_brokers_domain_the_user_joins_that_broker_with_no_pick(signup, tree):
    signup["domain_owner"] = tree.sub
    admin_id, broker_id, ancestry, origin, _ = _place(_payload())
    assert (admin_id, broker_id, ancestry, origin) == (
        tree.admin.id, tree.sub.id, [tree.broker.id, tree.sub.id], "CUSTOM_DOMAIN",
    )


def test_a_broker_picked_by_hand_on_a_brokers_domain_is_ignored(signup, tree):
    signup["domain_owner"] = tree.broker
    _, broker_id, *_ = _place(_payload(broker_id="other"))
    assert broker_id == tree.broker.id


def test_on_an_admins_domain_one_of_their_brokers_is_required(signup, tree):
    signup["domain_owner"] = tree.admin
    own = signup["brokers"]["own"]
    admin_id, broker_id, ancestry, origin, _ = _place(_payload(broker_id="own"))
    assert (admin_id, broker_id, ancestry, origin) == (tree.admin.id, own.id, [own.id], "CUSTOM_DOMAIN")
    with pytest.raises(ValidationFailedError, match="brokers to sign up"):
        _place(_payload(broker_id="other"))  # another admin's broker
    with pytest.raises(ValidationFailedError, match="brokers to sign up"):
        _place(_payload())  # none picked


def test_on_an_admins_domain_with_choose_your_admin_on_the_admin_itself_is_fine(signup, tree):
    signup["domain_owner"] = tree.admin
    signup["picker_on"] = True
    admin_id, broker_id, ancestry, origin, _ = _place(_payload(admin_id=str(tree.admin.id)))
    assert (admin_id, broker_id, ancestry, origin) == (tree.admin.id, None, [], "CUSTOM_DOMAIN")


def test_a_brokers_own_referral_code_places_under_them_on_any_host(signup, tree):
    signup["code_owner"] = tree.broker
    _, broker_id, _, origin, _ = _place(
        _payload(referral_code="OWNERCODE"), _request("https://stockex.live")
    )
    assert (broker_id, origin) == (tree.broker.id, "BRANDED_REFERRAL")


def test_an_ordinary_users_referral_still_wins(signup, tree):
    signup["domain_owner"] = tree.sub
    signup["referrer"] = SimpleNamespace(
        assigned_admin_id="z9", assigned_broker_id="zb", broker_ancestry=["zb"]
    )
    admin_id, broker_id, _, origin, _ = _place(_payload())
    assert (admin_id, broker_id, origin) == ("z9", "zb", "REFERRAL")


def test_the_platform_host_is_unchanged(signup, tree):
    own = signup["brokers"]["own"]
    _, broker_id, _, origin, _ = _place(_payload(broker_id="own"), _request("https://stockex.live"))
    assert (broker_id, origin) == (own.id, "BROKER_PICK")
    with pytest.raises(ValidationFailedError, match="valid broker"):
        _place(_payload(), _request("https://stockex.live"))


def test_with_the_feature_off_a_domain_means_nothing(signup, tree, monkeypatch):
    monkeypatch.setattr(user_auth.settings, "BRANDING_ENABLED", False)
    signup["domain_owner"] = tree.sub
    with pytest.raises(ValidationFailedError, match="valid broker"):
        _place(_payload())
