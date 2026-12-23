"""Email and mobile can be changed — for users, brokers and admins.

Client request, 23 Dec 2026: by whoever manages the account AND by the person
themselves from their own profile, with no confirmation step. Both are login
IDs, so the signup rules still apply: a valid address / Indian mobile, unique
within the account's role, and every change is audit-logged. An admin can't
change the contact of a broker's client (it is hidden from them).
"""

from __future__ import annotations

import asyncio
import inspect
from types import SimpleNamespace

import pytest
from beanie import PydanticObjectId
from fastapi import HTTPException

from app.api.v1.admin import brokers as admin_brokers
from app.api.v1.admin import management as admin_management
from app.api.v1.admin import me as admin_me
from app.api.v1.admin import users as admin_users
from app.api.v1.user import profile as user_profile
from app.core.exceptions import ConflictError, ValidationFailedError
from app.models.user import UserRole, UserStatus
from app.services import admin_management_service, broker_management_service
from app.services import user_service as us


def _user(role=UserRole.CLIENT, **kw):
    d = {
        "id": PydanticObjectId(),
        "role": role,
        "status": UserStatus.ACTIVE,
        "email": "old@example.com",
        "mobile": "9876543210",
        "assigned_broker_id": None,
    }
    d.update(kw)
    u = SimpleNamespace(**d)

    async def save():
        u.saved = True

    u.save = save
    return u


@pytest.fixture
def db(monkeypatch):
    """Fake lookups: `taken` holds (field, value, role) already in use."""
    state = {"taken": set(), "queries": [], "audit": []}

    async def find_one(q):
        state["queries"].append(q)
        for field in ("email", "mobile"):
            if field in q and (field, q[field], q["role"]) in state["taken"]:
                return SimpleNamespace(id=PydanticObjectId())
        return None

    async def log_event(**kw):
        state["audit"].append(kw)

    monkeypatch.setattr(us.User, "find_one", find_one)
    monkeypatch.setattr("app.services.audit_service.log_event", log_event)
    return state


def _change(u, **kw):
    return asyncio.run(us.change_contact(u, **kw))


# ── The shared rules ─────────────────────────────────────────────────
def test_changes_email_and_mobile_and_audits(db):
    u = _user()
    actor = PydanticObjectId()
    out = _change(u, email="New@Example.com ", mobile="+91 98765 00001", actor_id=actor)
    assert out == {"email": "new@example.com", "mobile": "9876500001"}
    assert (u.email, u.mobile, getattr(u, "saved", False)) == ("new@example.com", "9876500001", True)
    entry = db["audit"][0]
    assert entry["old_values"] == {"email": "old@example.com", "mobile": "9876543210"}
    assert entry["new_values"] == out and entry["actor_id"] == actor and entry["metadata"] == {"self": False}


def test_a_self_change_is_marked_as_such(db):
    u = _user()
    _change(u, mobile="9876500002", actor_id=u.id)
    assert db["audit"][0]["metadata"] == {"self": True}


def test_nothing_changed_saves_nothing(db):
    u = _user()
    assert _change(u, email="OLD@example.com", mobile="9876543210") == {}
    assert not getattr(u, "saved", False) and not db["audit"]


@pytest.mark.parametrize("bad", ["", "not-an-email", "a@b"])
def test_a_bad_email_is_refused(db, bad):
    with pytest.raises(ValidationFailedError):
        _change(_user(), email=bad)


@pytest.mark.parametrize("bad", ["12345", "1234567890", "98765abcde"])
def test_a_bad_mobile_is_refused(db, bad):
    with pytest.raises(ValidationFailedError):
        _change(_user(), mobile=bad)


def test_a_value_taken_in_the_same_role_is_refused(db):
    db["taken"].add(("email", "used@example.com", "CLIENT"))
    u = _user()
    with pytest.raises(ConflictError):
        _change(u, email="used@example.com")
    assert u.email == "old@example.com" and not getattr(u, "saved", False)


def test_the_same_value_in_another_role_is_fine(db):
    # One person may be both a broker and a client on one number.
    db["taken"].add(("mobile", "9876500003", "CLIENT"))
    out = _change(_user(UserRole.BROKER), mobile="9876500003")
    assert out == {"mobile": "9876500003"}


def test_closed_accounts_and_the_user_themselves_dont_count(db):
    u = _user()
    _change(u, email="fresh@example.com")
    q = db["queries"][0]
    assert q["status"] == {"$ne": "CLOSED"} and q["_id"] == {"$ne": u.id} and q["role"] == "CLIENT"


# ── Every place that edits an account uses it ────────────────────────
def test_every_edit_path_goes_through_change_contact():
    for fn in (
        admin_users.update_user,  # manager → user
        broker_management_service.update_broker,  # manager → broker
        admin_management_service.update_sub_admin,  # super admin → admin
        admin_me.update_my_profile,  # admin / broker / super admin → self
        user_profile.update_me,  # client → self
    ):
        assert "change_contact(" in inspect.getsource(fn), fn.__name__


def test_the_endpoints_pass_email_and_mobile_on():
    for fn in (admin_brokers.update_broker, admin_management.update_sub_admin):
        src = inspect.getsource(fn)
        assert "email=payload.email" in src and "mobile=payload.mobile" in src, fn.__name__


def test_an_admin_cant_change_a_brokers_clients_contact(monkeypatch):
    client = _user(assigned_broker_id=PydanticObjectId())
    admin = SimpleNamespace(id=PydanticObjectId(), role=UserRole.ADMIN, is_demo=False)

    async def in_scope(_a, _id):
        return client

    monkeypatch.setattr(admin_users, "assert_user_in_scope", in_scope)
    with pytest.raises(HTTPException) as e:
        asyncio.run(admin_users.update_user(str(client.id), {"email": "x@example.com"}, admin, None))
    assert e.value.status_code == 403
    assert client.email == "old@example.com"
