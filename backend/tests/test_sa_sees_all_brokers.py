"""Super admin sees every admin's brokers in Broker Management.

Client, 17 Dec 2026: the page showed the super admin only the platform-pool
brokers. "All admins" now lists every pool; opening a broker is allowed for
any of them, while changing one stays with the admin who owns it.
"""

from __future__ import annotations

import inspect

from app.api.v1.admin import brokers as api
from app.core import dependencies as deps
from app.services import broker_management_service as svc

LIST = inspect.getsource(svc.list_brokers_for)


def test_all_admins_drops_the_pool_filter_for_the_super_admin():
    assert "all_admins: bool = False" in LIST
    assert "elif not all_admins:" in LIST
    # an explicit admin still narrows to that admin
    assert LIST.index('query["assigned_admin_id"] = admin_id') < LIST.index("elif not all_admins:")


def test_only_the_super_admin_can_ask_for_all_admins():
    src = inspect.getsource(api.list_brokers)
    assert "all_admins=all_admins and actor.role == UserRole.SUPER_ADMIN" in src


def test_reads_use_visible_writes_keep_scope():
    for fn in (api.get_broker, api.broker_report, api.list_broker_subtree_users):
        assert "assert_broker_visible(" in inspect.getsource(fn), fn.__name__
    # login-as: the super admin may enter any broker (client, 18 Dec 2026)
    assert "assert_broker_visible(" in inspect.getsource(api.impersonate_broker)
    for fn in (api.delete_broker, api.update_broker, api.block_broker):
        src = inspect.getsource(fn)
        assert "assert_broker_visible(" not in src, fn.__name__


def test_visible_falls_back_to_scope_for_other_roles():
    src = inspect.getsource(deps.assert_broker_visible)
    assert "UserRole.SUPER_ADMIN" in src
    assert "return await assert_broker_in_scope(actor, target_broker_id)" in src
