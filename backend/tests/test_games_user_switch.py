"""Games ON/OFF (operator, 22 Dec): the super admin for everyone, an admin
for their pool, a broker for their pool, and anyone of them for one user —
all games or one game. A bet goes through only while every switch above the
user is ON; a user nobody switched keeps playing."""

import asyncio
import inspect
import types

import pytest
from fastapi import HTTPException

from app.api.v1.admin import brokers
from app.api.v1.admin import games_settings as admin_games
from app.api.v1.user.games import settings as user_games
from app.core.exceptions import GameDisabledError, InsufficientPermissionsError
from app.models.user import UserRole
from app.services import broker_management_service as bms
from app.services.games import bracket_service, common, jackpot_service, number_service, updown_service

ADMIN, BROKER, SUB, USER, OTHER = "admin", "broker", "subbroker", "user", "other"


def _wire(monkeypatch, docs: dict):
    """docs: {_id: document}; the user sits under ADMIN → BROKER → SUB."""
    tree = {
        USER: {"_id": USER, "assigned_admin_id": ADMIN, "broker_ancestry": [BROKER, SUB]},
        OTHER: {"_id": OTHER, "assigned_admin_id": "another-admin", "broker_ancestry": []},
    }
    for k, d in docs.items():
        tree.setdefault(k, {"_id": k}).update(d)

    class _Cur:
        def __init__(self, rows):
            self.rows = rows

        def __aiter__(self):
            async def gen():
                for r in self.rows:
                    yield r
            return gen()

    class _C:
        async def find_one(self, flt, *_a, **_k):
            return tree.get(flt["_id"])

        def find(self, flt, *_a, **_k):
            return _Cur([tree[i] for i in flt["_id"]["$in"] if i in tree])

    monkeypatch.setattr(common.User, "get_motor_collection", classmethod(lambda cls: _C()))


def _settings(on=True, maintenance=False):
    return types.SimpleNamespace(games_enabled=on, maintenance_mode=maintenance)


def _play(settings, game=None, who=USER):
    return asyncio.run(common.assert_can_play(settings, who, game))


def test_nobody_switched_anything_so_the_user_plays(monkeypatch):
    _wire(monkeypatch, {})
    assert _play(_settings()) is None


def test_games_off_for_everyone_or_in_maintenance_blocks(monkeypatch):
    _wire(monkeypatch, {})
    with pytest.raises(GameDisabledError):
        _play(_settings(on=False))
    with pytest.raises(GameDisabledError):
        _play(_settings(maintenance=True))


@pytest.mark.parametrize("who", [USER, ADMIN, BROKER, SUB])
def test_all_games_off_at_any_level_blocks_the_user(monkeypatch, who):
    _wire(monkeypatch, {who: {"games_enabled": False}})
    with pytest.raises(GameDisabledError, match="turned off for your account"):
        _play(_settings())


@pytest.mark.parametrize("who", [USER, ADMIN, BROKER, SUB])
def test_one_game_off_at_any_level_blocks_only_that_game(monkeypatch, who):
    _wire(monkeypatch, {who: {"games_disabled": ["btcUpDown"]}})
    with pytest.raises(GameDisabledError, match="This game is turned off"):
        _play(_settings(), "btcUpDown")
    assert _play(_settings(), "niftyUpDown") is None


def test_an_admins_switch_does_not_reach_another_admins_users(monkeypatch):
    _wire(monkeypatch, {ADMIN: {"games_enabled": False}})
    assert _play(_settings(), who=OTHER) is None


def test_the_super_admins_switch_on_an_admin_blocks_that_pool_even_with_the_admins_own_on(monkeypatch):
    _wire(monkeypatch, {ADMIN: {"games_allowed": False, "games_enabled": True}})
    with pytest.raises(GameDisabledError, match="turned off for your account"):
        _play(_settings())
    assert _play(_settings(), who=OTHER) is None
    all_off, _ = asyncio.run(common.games_off_for(USER))
    assert all_off is True


@pytest.mark.parametrize("who", [BROKER, SUB])
def test_a_switch_from_above_on_a_broker_or_sub_broker_blocks_its_users(monkeypatch, who):
    _wire(monkeypatch, {who: {"games_allowed": False}})
    with pytest.raises(GameDisabledError, match="turned off for your account"):
        _play(_settings())
    assert _play(_settings(), who=OTHER) is None


def _broker_switch(monkeypatch, actor_role, off_by, allowed):

    saved = {}

    class _B:
        id = "b1"
        games_allowed = off_by is None
        games_off_by = off_by

        async def save(self):
            saved["games_allowed"], saved["games_off_by"] = self.games_allowed, self.games_off_by

    async def _scope(actor, broker_id):
        return _B()

    async def _log(**_k):
        return None

    monkeypatch.setattr(bms, "assert_broker_in_scope", _scope)
    monkeypatch.setattr(bms, "log_event", _log)
    actor = types.SimpleNamespace(id="a", role=UserRole(actor_role))
    asyncio.run(bms.set_broker_games_allowed(actor, "b1", allowed))
    return saved


def test_a_lower_role_cannot_undo_a_higher_roles_off(monkeypatch):
    with pytest.raises(InsufficientPermissionsError, match="super admin"):
        _broker_switch(monkeypatch, "ADMIN", "SUPER_ADMIN", True)
    with pytest.raises(InsufficientPermissionsError, match="the admin"):
        _broker_switch(monkeypatch, "BROKER", "ADMIN", True)
    assert _broker_switch(monkeypatch, "SUPER_ADMIN", "ADMIN", True) == {
        "games_allowed": True, "games_off_by": None}
    assert _broker_switch(monkeypatch, "BROKER", "BROKER", True)["games_allowed"] is True
    assert _broker_switch(monkeypatch, "ADMIN", None, False) == {
        "games_allowed": False, "games_off_by": "ADMIN"}


def test_the_broker_switch_is_scoped_to_whoever_is_above_it():

    assert "await assert_broker_in_scope(actor, broker_id)" in inspect.getsource(bms.set_broker_games_allowed)
    assert "actor: CurrentAdmin" in inspect.getsource(brokers.set_broker_games_allowed)


def test_the_admins_pool_panel_shows_the_super_admins_switch(monkeypatch):
    _wire(monkeypatch, {})
    s = types.SimpleNamespace(games_enabled=True, games={})
    view = asyncio.run(admin_games._games_view(s, {"games_allowed": False}, []))
    assert view["above_enabled"] is False and view["enabled"] is True
    view = asyncio.run(admin_games._games_view(s, {}, []))
    assert view["above_enabled"] is True


def test_the_app_is_told_to_hide_games_when_the_account_is_off():
    assert 'cached["account_games_off"] = all_off' in inspect.getsource(user_games.get_settings)


def test_every_game_goes_through_the_one_gate_with_its_own_key():
    for svc, arg in ((bracket_service, "GAME_KEY"), (jackpot_service, "game_key"),
                     (number_service, "game_key"), (updown_service, "game_key")):
        src = inspect.getsource(svc)
        assert f"await assert_can_play(settings, user_id, {arg})" in src, svc.__name__
        assert "if not settings.games_enabled" not in src, svc.__name__


def test_the_app_shows_what_the_pools_switched_off():
    src = inspect.getsource(user_games.get_settings)
    assert "await games_off_for(user.id)" in src
    assert 'cached["games_enabled"] = False' in src


def test_one_game_is_switched_with_a_set_not_a_rewrite():
    src = inspect.getsource(admin_games._switch_update)
    assert '{"$pull": {"games_disabled": key}}' in src
    assert '{"$addToSet": {"games_disabled": key}}' in src
    assert "if key not in GAME_KEYS" in src


def test_admins_and_brokers_only_reach_their_own_users():
    for fn in (admin_games.get_user_access, admin_games.set_user_access):
        src = inspect.getsource(fn)
        assert 'require_perm("segment_settings"' in src
        assert "await assert_user_in_scope(admin, user_id)" in src


def test_only_an_admin_or_a_broker_has_a_pool():
    with pytest.raises(HTTPException):
        admin_games._pool_owner(types.SimpleNamespace(role=admin_games.UserRole.SUPER_ADMIN))
    for role in (admin_games.UserRole.ADMIN, admin_games.UserRole.BROKER):
        me = types.SimpleNamespace(role=role)
        assert admin_games._pool_owner(me) is me
    assert '"write"' in inspect.getsource(admin_games.set_pool)
