"""Clients of an owner with sign-ups closed can't switch broker themselves.

Client request, 23 Dec 2026 (broker "RP Stocks"): that owner adds and manages
their clients from the panel, so a client can't move to another broker from
their profile. The profile hides "Switch broker" (`can_change_broker`) and the
server refuses the change.
"""

from __future__ import annotations

import asyncio
from types import SimpleNamespace

import pytest
from beanie import PydanticObjectId
from fastapi import HTTPException

from app.api.v1.user import profile
from app.models.user import UserRole, UserStatus
from app.services import branding_service as svc
from app.services import broker_search_service as bss

CODE = "BRKTEST0001"


def _u(code, **kw):
    d = {
        "id": PydanticObjectId(),
        "user_code": code,
        "full_name": f"Name {code}",
        "brand_name": None,
        "assigned_broker_id": None,
        "assigned_admin_id": None,
        "broker_ancestry": [],
    }
    d.update(kw)
    return SimpleNamespace(**d)


@pytest.fixture
def world(monkeypatch):
    """Rajesh (closed), another broker (open), their admin, and a stub
    `User.find` that serves them by id."""
    monkeypatch.setattr(svc, "SIGNUP_CLOSED_OWNER_CODES", frozenset({CODE}))
    admin = _u("ADMTEST0001")
    rajesh = _u(CODE, brand_name="RP Stocks", assigned_admin_id=admin.id)
    other = _u("BRKOTHER01", assigned_admin_id=admin.id)
    by_id = {u.id: u for u in (admin, rajesh, other)}
    seen = {}

    class _Q:
        def __init__(self, ids):
            self.ids = ids

        async def to_list(self):
            return [by_id[i] for i in self.ids if i in by_id]

    class _User:
        @staticmethod
        def find(q):
            seen["ids"] = q["_id"]["$in"]
            return _Q(q["_id"]["$in"])

    monkeypatch.setattr(svc, "User", _User)
    return SimpleNamespace(admin=admin, rajesh=rajesh, other=other, seen=seen)


def _client(**kw):
    return _u("CLTEST0001", **kw)


def _locked(user):
    return asyncio.run(svc.broker_switch_locked_by(user))


# ── Who is locked ────────────────────────────────────────────────────
def test_rajesh_client_is_locked(world):
    c = _client(assigned_broker_id=world.rajesh.id, assigned_admin_id=world.admin.id,
                broker_ancestry=[world.rajesh.id])
    assert _locked(c) is world.rajesh


def test_client_of_a_sub_broker_under_rajesh_is_locked(world):
    sub = _u("BRKSUB0001")
    c = _client(assigned_broker_id=sub.id, broker_ancestry=[world.rajesh.id, sub.id])
    assert _locked(c) is world.rajesh


def test_client_of_an_open_broker_is_not_locked(world):
    c = _client(assigned_broker_id=world.other.id, assigned_admin_id=world.admin.id,
                broker_ancestry=[world.other.id])
    assert _locked(c) is None
    # Each owner looked up once, in one query.
    assert len(world.seen["ids"]) == 2


def test_client_with_nobody_above_is_not_locked(world):
    assert _locked(_client()) is None


def test_no_lookup_when_the_list_is_empty(world, monkeypatch):
    monkeypatch.setattr(svc, "SIGNUP_CLOSED_OWNER_CODES", frozenset())
    assert _locked(_client(assigned_broker_id=world.rajesh.id)) is None
    assert "ids" not in world.seen


# ── The server refuses the switch ────────────────────────────────────
def test_switch_is_refused_for_rajesh_client(world, monkeypatch):
    resolved = {}

    async def resolve(broker_id):
        resolved["yes"] = broker_id
        return world.other

    monkeypatch.setattr(bss, "resolve_active_visible_broker", resolve)
    c = _client(assigned_broker_id=world.rajesh.id, broker_ancestry=[world.rajesh.id])
    with pytest.raises(HTTPException) as e:
        asyncio.run(profile.change_my_broker({"broker_id": str(world.other.id)}, c))
    assert e.value.status_code == 403
    assert "RP Stocks" in e.value.detail
    assert "yes" not in resolved  # refused before anything else
    assert c.assigned_broker_id == world.rajesh.id  # nothing changed


def test_switch_still_works_for_other_clients(world, monkeypatch):
    async def resolve(_broker_id):
        return world.rajesh  # moving TO any visible broker is unchanged

    async def no_audit(**_k):
        return None

    async def me_out(u):
        return u

    saved = {}

    async def save():
        saved["yes"] = True

    monkeypatch.setattr(bss, "resolve_active_visible_broker", resolve)
    monkeypatch.setattr(profile, "log_event", no_audit)
    monkeypatch.setattr(profile, "_me_out", me_out)
    c = _client(assigned_broker_id=world.other.id, broker_ancestry=[world.other.id])
    c.save = save
    asyncio.run(profile.change_my_broker({"broker_id": str(world.rajesh.id)}, c))
    assert c.assigned_broker_id == world.rajesh.id and saved["yes"]


# ── Nobody joins Rajesh by picking him (switch or sign-up) ───────────
def test_rajesh_and_brokers_under_him_count_as_closed(world):
    ids = [world.rajesh.id]
    sub = _u("BRKSUB0001", broker_ancestry=[world.rajesh.id])
    assert svc.is_under_closed_owner(world.rajesh, ids)
    assert svc.is_under_closed_owner(sub, ids)
    assert not svc.is_under_closed_owner(world.other, ids)
    assert not svc.is_under_closed_owner(world.rajesh, [])


def _picker_env(monkeypatch, closed_ids):
    async def ids():
        return closed_ids

    async def no_hidden(_key=None):
        return set()

    monkeypatch.setattr(svc, "signup_closed_owner_ids", ids)
    monkeypatch.setattr(bss, "_hidden_set", no_hidden)


def test_switch_to_rajesh_is_refused(world, monkeypatch):
    _picker_env(monkeypatch, [world.rajesh.id])
    for b in (world.rajesh, world.other):
        b.role, b.status, b.is_demo = UserRole.BROKER, UserStatus.ACTIVE, False
    found = {world.rajesh.id: world.rajesh, world.other.id: world.other}

    class _User:
        @staticmethod
        async def get(oid):
            return found.get(oid)

    monkeypatch.setattr(bss, "User", _User)
    assert asyncio.run(bss.resolve_active_visible_broker(str(world.rajesh.id))) is None
    assert asyncio.run(bss.resolve_active_visible_broker(str(world.other.id))) is world.other


def test_the_picker_leaves_out_rajesh_and_his_brokers(world, monkeypatch):
    _picker_env(monkeypatch, [world.rajesh.id])
    seen = {}

    class _Q:
        def limit(self, _n):
            return self

        async def to_list(self):
            return []

    class _User:
        @staticmethod
        def find(q):
            seen["q"] = q
            return _Q()

    monkeypatch.setattr(bss, "User", _User)
    asyncio.run(bss.search_brokers())
    assert seen["q"]["$nor"] == [
        {"_id": {"$in": [world.rajesh.id]}},
        {"assigned_admin_id": {"$in": [world.rajesh.id]}},
        {"broker_ancestry": {"$in": [world.rajesh.id]}},
    ]


def test_the_picker_is_unchanged_when_nobody_is_closed(world, monkeypatch):
    _picker_env(monkeypatch, [])
    seen = {}

    class _Q:
        def limit(self, _n):
            return self

        async def to_list(self):
            return []

    class _User:
        @staticmethod
        def find(q):
            seen["q"] = q
            return _Q()

    monkeypatch.setattr(bss, "User", _User)
    asyncio.run(bss.search_brokers())
    assert "$nor" not in seen["q"]
