"""Domain move to stockex.live (8 Dec): CORS_ADMIN_ORIGIN lists both admin
domains while users move over. The Zerodha login used to send the admin back
to the whole comma-joined string; it now uses the first (canonical) origin."""

from app.api.v1.admin import zerodha


def test_the_zerodha_return_url_uses_the_first_admin_origin(monkeypatch):
    monkeypatch.setattr(zerodha.app_settings, "CORS_ADMIN_ORIGIN", "https://admin.stockex.in, https://admin.stockex.live")
    assert zerodha._admin_redirect("?success=true") == "https://admin.stockex.in/zerodha?success=true"


def test_a_single_origin_still_works(monkeypatch):
    monkeypatch.setattr(zerodha.app_settings, "CORS_ADMIN_ORIGIN", "https://admin.stockex.live/")
    assert zerodha._admin_redirect("") == "https://admin.stockex.live/zerodha"
