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


def _play(settings, game=None):
    return asyncio.run(common.assert_can_play(settings, UID, game))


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


def test_one_game_off_for_this_user_blocks_only_that_game(monkeypatch):
    _wire(monkeypatch, {"games_enabled": True, "games_disabled": ["btcUpDown"]})
    with pytest.raises(GameDisabledError, match="This game is turned off"):
        _play(_settings(), "btcUpDown")
    assert _play(_settings(), "niftyUpDown") is None


def test_every_game_goes_through_the_one_gate_with_its_own_key():
    for svc, arg in ((bracket_service, "GAME_KEY"), (jackpot_service, "game_key"),
                     (number_service, "game_key"), (updown_service, "game_key")):
        src = inspect.getsource(svc)
        assert f"await assert_can_play(settings, user_id, {arg})" in src, svc.__name__
        assert "if not settings.games_enabled" not in src, svc.__name__


def test_the_app_shows_games_closed_for_a_switched_off_user():
    src = inspect.getsource(user_games.get_settings)
    assert 'getattr(user, "games_enabled", True) is False' in src
    assert 'cached["games_enabled"] = False' in src
    assert 'getattr(user, "games_disabled", None)' in src  # single games show as off


def test_the_admin_switches_are_super_admin_only_and_clients_only():
    for fn in (admin_games.set_user_access, admin_games.get_user_access):
        src = inspect.getsource(fn)
        assert "_: SuperAdmin" in src
        assert '"role": UserRole.CLIENT.value' in src


def test_one_game_is_switched_with_a_set_not_a_rewrite():
    src = inspect.getsource(admin_games.set_user_access)
    assert '{"$pull": {"games_disabled": key}}' in src
    assert '{"$addToSet": {"games_disabled": key}}' in src
    assert "if key not in GAME_KEYS" in src
