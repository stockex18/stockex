"""Broker Management gets the Admin Management features (client, 18 Dec 2026).

The super admin manages every broker the way it manages admins: full control
(edit, segment settings, block, reset password, delete) over brokers in any
admin's pool, plus Create sub-broker, Set ID count, Trading referral ON/OFF and
a Sub-brokers count. Admins and brokers keep exactly their own scope.
"""

from __future__ import annotations

import inspect

from app.api.v1.admin import brokers as api
from app.core import dependencies as deps
from app.services import admin_management_service as mgmt
from app.services import broker_management_service as svc
from app.services import referral_service as ref

SCOPE = inspect.getsource(deps.assert_broker_in_scope)


# ── full control for the super admin only ───────────────────────────────────

def test_super_admin_may_change_any_broker():
    i = SCOPE.index("if actor.role == UserRole.SUPER_ADMIN:")
    assert SCOPE[i : i + 120].split("\n")[1].strip() == "return target"
    assert "Broker is under a sub-admin's pool" not in SCOPE


def test_admins_and_brokers_keep_their_scope():
    assert "if target.assigned_admin_id != actor.id:" in SCOPE
    assert "if actor.id not in (target.broker_ancestry or []):" in SCOPE


# ── create sub-broker ───────────────────────────────────────────────────────

def test_sub_broker_is_built_as_if_its_parent_created_it():
    src = inspect.getsource(api.create_broker)
    assert "payload.parent_broker_id" in src
    assert "creator = await assert_broker_in_scope(actor, payload.parent_broker_id)" in src
    assert "audit_actor=actor" in src
    # only the super admin may pick a parent
    assert "Only the super admin can pick a parent broker" in src


def test_the_audit_names_the_super_admin():
    assert "actor_id=(audit_actor or creator).id" in inspect.getsource(svc.create_broker)


# ── set ID count + trading referral ─────────────────────────────────────────

def test_switches_are_super_admin_only_and_audited():
    for fn in (api.set_broker_real_id_limit, api.set_broker_trading_referral):
        assert "admin: SuperAdmin" in inspect.getsource(fn), fn.__name__
    flag = inspect.getsource(svc.set_broker_flag)
    assert '("real_id_limit", "trading_referral_enabled")' in flag
    assert "old_values={field: old}" in flag


def test_new_real_ids_check_the_broker_chain():
    src = inspect.getsource(mgmt.assert_real_id_room)
    assert "broker_id: PydanticObjectId | None = None" in src
    assert "_assert_broker_id_room(broker_id" in src
    chain = inspect.getsource(mgmt._assert_broker_id_room)
    assert "broker.broker_ancestry" in chain
    assert "count_broker_subtree_real_clients" in chain


def test_every_real_id_door_passes_the_broker():
    from app.api.v1.admin import users as admin_users
    from app.api.v1.user import profile

    assert "broker_id=assigned_broker_id" in inspect.getsource(admin_users)
    assert "broker_id=u.assigned_broker_id" in inspect.getsource(admin_users)
    assert "broker_id=user.assigned_broker_id" in inspect.getsource(profile)


def test_referral_off_on_any_broker_above_stops_it():
    src = inspect.getsource(ref)
    assert 'for _bid in getattr(referred, "broker_ancestry", None) or []:' in src
    assert 'not getattr(_b, "trading_referral_enabled", True)' in src


# ── sub-broker count ────────────────────────────────────────────────────────

def test_broker_rows_carry_the_new_fields():
    src = inspect.getsource(api._ser_broker)
    for f in ("sub_broker_count=", "real_id_limit=", "real_user_count=", "trading_referral_enabled="):
        assert f in src, f
    assert '"role": UserRole.BROKER.value' in inspect.getsource(deps.count_broker_sub_brokers)
