"""Segment Settings → Games (operator, 22 Dec): a global ON/OFF and a per-user
ON/OFF. Off for everyone, or off for this user, and no game bet goes through;
a user who was never switched keeps playing."""

import asyncio
import inspect
import types

import pytest

from app.api.v1.admin import games_settings as admin_games
from app.api.v1.user.games import settings as user_games
from app.core.exceptions import GameDisabledError
from app.services.games import bracket_service, common, jackpot_service, number_service, updown_service

UID = "u1"


def _wire(monkeypatch, doc):
    class _C:
        async def find_one(self, *_a, **_k):
            return doc

    monkeypatch.setattr(common.User, "get_motor_collection", classmethod(lambda cls: _C()))


def _settings(on=True, maintenance=False):
    return types.SimpleNamespace(games_enabled=on, maintenance_mode=maintenance)


def _play(settings):
    return asyncio.run(common.assert_can_play(settings, UID))


def test_games_on_and_user_on_can_play(monkeypatch):
    _wire(monkeypatch, {"games_enabled": True})
    assert _play(_settings()) is None


def test_a_user_never_switched_keeps_playing(monkeypatch):
    _wire(monkeypatch, {})
    assert _play(_settings()) is None


def test_games_off_for_everyone_blocks_the_bet(monkeypatch):
    _wire(monkeypatch, {"games_enabled": True})
    with pytest.raises(GameDisabledError):
        _play(_settings(on=False))


def test_maintenance_blocks_the_bet(monkeypatch):
    _wire(monkeypatch, {"games_enabled": True})
    with pytest.raises(GameDisabledError):
        _play(_settings(maintenance=True))


def test_games_off_for_this_user_blocks_the_bet(monkeypatch):
    _wire(monkeypatch, {"games_enabled": False})
    with pytest.raises(GameDisabledError, match="turned off for your account"):
        _play(_settings())


def test_every_game_goes_through_the_one_gate():
    for svc in (bracket_service, jackpot_service, number_service, updown_service):
        src = inspect.getsource(svc)
        assert "await assert_can_play(settings, user_id)" in src, svc.__name__
        assert "if not settings.games_enabled" not in src, svc.__name__


def test_the_app_shows_games_closed_for_a_switched_off_user():
    src = inspect.getsource(user_games.get_settings)
    assert 'getattr(user, "games_enabled", True) is False' in src
    assert 'cached["games_enabled"] = False' in src


def test_the_admin_switch_is_super_admin_only_and_clients_only():
    src = inspect.getsource(admin_games.set_user_access)
    assert "_: SuperAdmin" in src
    assert '"role": UserRole.CLIENT.value' in src
    assert "_: SuperAdmin" in inspect.getsource(admin_games.list_user_access)
