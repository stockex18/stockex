"""Single brokers can be switched off in the signup broker-search.

Client request 22 Dec 2026: Platform settings → "Signup broker search" listed
only admins; the brokers under each admin must be listed too, each with its
own switch. The admin's switch still wins — a broker is searchable only when
neither their admin nor they themselves are hidden.
"""

from __future__ import annotations

import asyncio
import inspect
from types import SimpleNamespace

import pytest
from beanie import PydanticObjectId
from fastapi import HTTPException

from app.api.v1.admin import settings as admin_settings
from app.models.user import UserRole, UserStatus
from app.services import broker_search_service as svc

SA = SimpleNamespace(id="sa", role=UserRole.SUPER_ADMIN)


def test_the_broker_list_has_its_own_key():
    assert svc.HIDDEN_BROKERS_KEY == "broker_search.hidden_broker_ids"
    assert svc.HIDDEN_BROKERS_KEY not in (
        svc.HIDDEN_ADMINS_KEY,
        svc.HIDDEN_SIGNUP_ADMINS_KEY,
        svc.USER_SIGNUP_HIDDEN_ADMINS_KEY,
    )


def test_search_leaves_hidden_brokers_out_of_matches_and_nearby():
    # In `base`, which feeds both the real query and the nearby pool.
    src = inspect.getsource(svc.search_brokers)
    assert "_hidden_set(HIDDEN_BROKERS_KEY)" in src
    assert 'base["_id"] = {"$nin": list(hidden_brokers)}' in src
    # The admin-level list still applies.
    assert "_hidden_set()" in src


def test_the_switch_list_covers_exactly_who_the_search_could_list():
    for fn in (svc.search_brokers, svc.list_admin_brokers):
        assert "_listed_broker_filter()" in inspect.getsource(fn), fn.__name__


def _broker(**kw):
    d = {
        "id": PydanticObjectId(),
        "role": UserRole.BROKER,
        "status": UserStatus.ACTIVE,
        "is_demo": False,
        "assigned_admin_id": PydanticObjectId(),
    }
    d.update(kw)
    return SimpleNamespace(**d)


@pytest.fixture
def hidden_sets(monkeypatch):
    sets: dict[str, set] = {svc.HIDDEN_ADMINS_KEY: set(), svc.HIDDEN_BROKERS_KEY: set()}

    async def fake_hidden_set(key=svc.HIDDEN_ADMINS_KEY):
        return sets.get(key, set())

    monkeypatch.setattr(svc, "_hidden_set", fake_hidden_set)
    return sets


def _resolve(monkeypatch, b):
    async def fake_get(_oid):
        return b

    monkeypatch.setattr(svc.User, "get", fake_get)
    return asyncio.run(svc.resolve_active_visible_broker(str(b.id)))


def test_a_visible_broker_resolves(monkeypatch, hidden_sets):
    b = _broker()
    assert _resolve(monkeypatch, b) is b


def test_a_hidden_broker_cannot_be_named_by_hand(monkeypatch, hidden_sets):
    b = _broker()
    hidden_sets[svc.HIDDEN_BROKERS_KEY].add(b.id)
    assert _resolve(monkeypatch, b) is None


def test_the_admin_switch_still_wins(monkeypatch, hidden_sets):
    b = _broker()
    hidden_sets[svc.HIDDEN_ADMINS_KEY].add(b.assigned_admin_id)
    assert _resolve(monkeypatch, b) is None


def test_a_junk_admin_id_lists_nobody():
    assert asyncio.run(svc.list_admin_brokers("not-an-id")) == []


@pytest.fixture
def settings_store(monkeypatch):
    store: dict = {"lists": {}}

    async def get_list(key=svc.HIDDEN_ADMINS_KEY):
        return store["lists"].get(key, [])

    def setter(key):
        async def _set(ids):
            store["lists"][key] = ids
            return ids

        return _set

    async def picker_off():
        return False

    async def no_log(**_k):
        return None

    monkeypatch.setattr(svc, "get_hidden_admin_ids", get_list)
    monkeypatch.setattr(svc, "set_hidden_admin_ids", setter(svc.HIDDEN_ADMINS_KEY))
    monkeypatch.setattr(svc, "set_hidden_signup_admin_ids", setter(svc.HIDDEN_SIGNUP_ADMINS_KEY))
    monkeypatch.setattr(
        svc, "set_hidden_user_signup_admin_ids", setter(svc.USER_SIGNUP_HIDDEN_ADMINS_KEY)
    )
    monkeypatch.setattr(svc, "set_hidden_broker_ids", setter(svc.HIDDEN_BROKERS_KEY))
    monkeypatch.setattr(svc, "user_signup_admin_picker_enabled", picker_off)
    monkeypatch.setattr(admin_settings, "log_event", no_log)
    return store


def test_the_broker_list_is_saved_on_its_own(settings_store):
    settings_store["lists"][svc.HIDDEN_ADMINS_KEY] = ["a1"]
    res = asyncio.run(admin_settings.set_broker_search_hidden({"hidden_broker_ids": ["b1"]}, SA))
    assert res.data["hidden_broker_ids"] == ["b1"]
    # The admin list was not blanked by omission.
    assert res.data["hidden_admin_ids"] == ["a1"]
    assert settings_store["lists"] == {svc.HIDDEN_ADMINS_KEY: ["a1"], svc.HIDDEN_BROKERS_KEY: ["b1"]}


def test_the_broker_list_must_be_a_list(settings_store):
    with pytest.raises(HTTPException):
        asyncio.run(admin_settings.set_broker_search_hidden({"hidden_broker_ids": "b1"}, SA))


def test_only_the_super_admin_may_see_or_change_it():
    for fn in (
        admin_settings.get_broker_search_hidden,
        admin_settings.set_broker_search_hidden,
        admin_settings.list_broker_search_brokers,
    ):
        assert "_require_super_admin(admin)" in inspect.getsource(fn), fn.__name__
    assert "hidden_broker_ids" in inspect.getsource(admin_settings.get_broker_search_hidden)
