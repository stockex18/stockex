"""Leads from the /start landing page.

What has to hold:

  * a lead is saved only with the code texted to THAT mobile -- the form is
    public, so a row in the admin list must be a reachable phone;
  * the same mobile twice is one lead, not two calls;
  * a later visit without campaign tags does not wipe the first campaign;
  * the honeypot quietly drops bots without telling them so;
  * opening an account with that mobile marks the lead CONVERTED, and a
    failure there never fails the signup.
"""

from __future__ import annotations

import asyncio
import inspect
from types import SimpleNamespace

import pytest
from beanie import PydanticObjectId

from app.api.v1 import leads_public
from app.api.v1 import marketing_bot_public as bot
from app.api.v1.admin import leads as admin_leads
from app.core.exceptions import ValidationFailedError
from app.models.lead import LeadStatus
from app.services import lead_service as svc
from app.services import sms_service
from app.utils import otp as otp_mod


class FakeRedis:
    def __init__(self):
        self.d: dict = {}

    async def get(self, k):
        return self.d.get(k)

    async def setex(self, k, ttl, v):
        self.d[k] = v

    async def incr(self, k):
        self.d[k] = int(self.d.get(k, 0)) + 1
        return self.d[k]

    async def expire(self, k, s):
        return True

    async def delete(self, *ks):
        for k in ks:
            self.d.pop(k, None)

    def pipeline(self):
        r = self

        class P:
            def setex(self, k, ttl, v):
                r.d[k] = v

            def delete(self, k):
                r.d.pop(k, None)

            async def execute(self):
                return []

        return P()


class FakeLead(SimpleNamespace):
    store: dict = {}

    def __init__(self, **kw):
        base = dict(
            id=PydanticObjectId(), status=LeadStatus.NEW, note="", submissions=1,
            converted_user_id=None, converted_at=None, ref_code=None, utm_source=None,
            utm_medium=None, utm_campaign=None, utm_content=None, utm_term=None,
            question="", created_at=None, last_submitted_at=None,
        )
        base.update(kw)
        super().__init__(**base)

    @classmethod
    async def find_one(cls, q):
        return cls.store.get(q["mobile"])

    async def insert(self):
        FakeLead.store[self.mobile] = self

    async def save(self):
        FakeLead.store[self.mobile] = self


@pytest.fixture
def env(monkeypatch):
    r = FakeRedis()
    sent: list[tuple[str, str]] = []
    names: list = []
    FakeLead.store = {}
    users: dict = {}

    async def fake_send(mobile, code, name=None):
        sent.append((mobile, code))
        names.append(name)

    async def user_find_one(q):
        return users.get(q["mobile"])

    monkeypatch.setattr(otp_mod, "get_redis", lambda: r)
    monkeypatch.setattr(svc, "get_redis", lambda: r)
    monkeypatch.setattr(sms_service, "send_otp", fake_send)
    monkeypatch.setattr(svc, "Lead", FakeLead)
    import app.models.user as um

    monkeypatch.setattr(um.User, "find_one", user_find_one)
    return SimpleNamespace(sent=sent, users=users, names=names)


def _run(c):
    return asyncio.run(c)


def _submit(code, **over):
    kw = dict(full_name="Ravi Kumar", mobile="9876543210", city="Indore", otp=code,
              email="Ravi.Kumar@Example.com", experience="y1_3", enquiry_for="broker",
              question="What is the brokerage on MCX?",
              tags={"utm_source": "facebook", "utm_campaign": "diwali", "ref_code": "ab12"})
    kw.update(over)
    return _run(svc.submit(**kw))


def test_a_lead_needs_the_code_texted_to_that_mobile(env):
    _run(svc.send_code("+91 98765 43210"))
    assert env.sent and env.sent[0][0] == "9876543210"
    with pytest.raises(ValidationFailedError):
        _submit("0000" if env.sent[0][1] != "0000" else "1111")
    assert FakeLead.store == {}
    lead = _submit(env.sent[0][1])
    assert lead.mobile == "9876543210"
    assert lead.ref_code == "AB12"
    assert lead.utm_campaign == "diwali"
    assert lead.status == LeadStatus.NEW


def test_a_code_works_once(env):
    _run(svc.send_code("9876543210"))
    code = env.sent[-1][1]
    _submit(code)
    with pytest.raises(ValidationFailedError):
        _submit(code)


def test_a_code_for_another_number_is_refused(env):
    _run(svc.send_code("9876543210"))
    with pytest.raises(ValidationFailedError):
        _submit(env.sent[-1][1], mobile="9123456780")


def test_the_same_mobile_twice_is_one_lead(env):
    _run(svc.send_code("9876543210"))
    _submit(env.sent[-1][1])
    _run(svc.send_code("9876543210"))
    lead = _submit(env.sent[-1][1], city="Bhopal", tags={})
    assert len(FakeLead.store) == 1
    assert lead.submissions == 2
    assert lead.city == "Bhopal"
    # A bare later visit keeps the campaign that first brought them in.
    assert lead.utm_campaign == "diwali"
    assert lead.ref_code == "AB12"


def test_an_invalid_mobile_is_never_texted(env):
    with pytest.raises(ValidationFailedError):
        _run(svc.send_code("12345"))
    assert env.sent == []


def test_name_and_city_are_required(env):
    _run(svc.send_code("9876543210"))
    with pytest.raises(ValidationFailedError):
        _submit(env.sent[-1][1], full_name=" ")
    with pytest.raises(ValidationFailedError):
        _submit(env.sent[-1][1], city="")


def test_email_experience_and_question_are_saved(env):
    _run(svc.send_code("9876543210"))
    lead = _submit(env.sent[-1][1])
    assert lead.email == "ravi.kumar@example.com"
    assert lead.experience == svc.TradingExperience.Y1_3
    assert lead.question == "What is the brokerage on MCX?"
    out = svc.to_out(lead)
    assert out["experience_label"] == "1–3 years"
    assert out["email"] == "ravi.kumar@example.com"


def test_email_and_experience_are_required_question_is_not(env):
    _run(svc.send_code("9876543210"))
    code = env.sent[-1][1]
    for bad in (dict(email=""), dict(email="not-an-email"), dict(experience=""), dict(experience="EXPERT")):
        with pytest.raises(ValidationFailedError):
            _submit(code, **bad)
    # Bad fields are refused BEFORE the code is spent, so the visitor can fix
    # the field and submit again with the same code.
    lead = _submit(code, question="")
    assert lead.question == ""


def test_enquiry_for_is_saved_and_labelled(env):
    """Admin / Broker / User — asked on the landing page at the client's
    request so the team knows which account to pitch on the call."""
    _run(svc.send_code("9876543210"))
    lead = _submit(env.sent[-1][1])
    assert lead.enquiry_for == svc.EnquiryFor.BROKER
    out = svc.to_out(lead)
    assert out["enquiry_for"] == "BROKER"
    assert out["enquiry_for_label"] == "Broker"


def test_enquiry_for_is_required_and_must_be_one_of_three(env):
    _run(svc.send_code("9876543210"))
    code = env.sent[-1][1]
    for bad in ("", "SUPER_ADMIN", "client"):
        with pytest.raises(ValidationFailedError):
            _submit(code, enquiry_for=bad)
    # Refused before the code is spent: the same code still works.
    assert _submit(code, enquiry_for="admin").enquiry_for == svc.EnquiryFor.ADMIN


def test_a_repeat_visit_updates_enquiry_for(env):
    _run(svc.send_code("9876543210"))
    _submit(env.sent[-1][1], enquiry_for="user")
    _run(svc.send_code("9876543210"))
    assert _submit(env.sent[-1][1], enquiry_for="admin").enquiry_for == svc.EnquiryFor.ADMIN


def test_a_repeat_visit_keeps_the_earlier_question_when_left_blank(env):
    _run(svc.send_code("9876543210"))
    _submit(env.sent[-1][1])
    _run(svc.send_code("9876543210"))
    lead = _submit(env.sent[-1][1], question="  ")
    assert lead.question == "What is the brokerage on MCX?"


def test_a_long_question_is_trimmed():
    q = svc.clean_question("a" * 2000 + "\n\n\n\nb")
    assert len(q) == svc.QUESTION_MAX
    assert svc.clean_question("line one\r\n\r\n\r\n\r\nline two") == "line one\n\nline two"


def test_tracking_tags_are_cleaned():
    assert svc.clean_tag("<script>alert(1)</script>") == "scriptalert1script"
    assert svc.clean_tag("x" * 500) == "x" * 80
    assert svc.clean_tag("   ") is None


def test_an_existing_customer_is_marked_converted(env):
    uid = PydanticObjectId()
    env.users["9876543210"] = SimpleNamespace(id=uid)
    _run(svc.send_code("9876543210"))
    lead = _submit(env.sent[-1][1])
    assert lead.status == LeadStatus.CONVERTED
    assert lead.converted_user_id == uid


def test_signup_marks_the_lead_converted(env):
    _run(svc.send_code("9876543210"))
    _submit(env.sent[-1][1])
    uid = PydanticObjectId()
    _run(svc.mark_converted("+919876543210", uid))
    lead = FakeLead.store["9876543210"]
    assert lead.status == LeadStatus.CONVERTED
    assert lead.converted_user_id == uid


def test_a_lead_failure_never_fails_signup(monkeypatch):
    class Boom:
        @classmethod
        async def find_one(cls, q):
            raise RuntimeError("db down")

    monkeypatch.setattr(svc, "Lead", Boom)
    _run(svc.mark_converted("9876543210", PydanticObjectId()))  # must not raise


def test_signup_calls_mark_converted():
    from app.api.v1.user import auth

    assert "lead_service.mark_converted(" in inspect.getsource(auth._create_signup_user)


def test_the_honeypot_drops_bots_silently(env, monkeypatch):
    called = []

    async def no_submit(**kw):
        called.append(kw)

    monkeypatch.setattr(svc, "submit", no_submit)
    req = SimpleNamespace(headers={}, client=SimpleNamespace(host="1.2.3.4"))
    body = leads_public.LeadSubmit(
        full_name="Bot", mobile="9876543210", city="X", email="b@x.io", experience="NEW", otp="1234", website="http://spam"
    )
    res = _run(leads_public.submit_lead(body, req))
    assert res.data == {"ok": True}
    assert called == []


def test_public_routes_are_rate_limited():
    s = inspect.getsource(leads_public)
    assert s.count('dependencies=[rate_limit("auth")]') == 2


def test_admin_routes_are_super_admin_only():
    for fn in (admin_leads.list_leads, admin_leads.export_leads, admin_leads.update_lead):
        assert "admin: SuperAdmin" in inspect.getsource(fn)


def test_routes_are_mounted():
    import app.main as m

    paths = {getattr(r, "path", "") for r in m.app.routes}
    assert "/api/v1/leads" in paths
    assert "/api/v1/leads/otp" in paths
    assert "/api/v1/admin/leads" in paths
    assert "/api/v1/admin/leads/export.csv" in paths
    assert "/api/v1/admin/leads/{lead_id}" in paths
    assert "/api/v1/marketing-bot/lead" in paths


# ── StockEx Buddy: the same form inside the chat, after its own OTP ──────


def _chat_submit(token, **over):
    kw = dict(full_name="Ravi Kumar", mobile="9876543210", city="Indore",
              email="ravi@example.com", experience="NEW", enquiry_for="USER",
              question="", chat_token=token)
    kw.update(over)
    return _run(svc.submit_from_chat(**kw))


def test_a_chat_lead_needs_the_chat_token_for_that_mobile(env):
    token = _run(svc.issue_chat_token("9876543210"))
    with pytest.raises(ValidationFailedError):
        _chat_submit("wrong")
    with pytest.raises(ValidationFailedError):
        _chat_submit(token, mobile="9123456780")
    with pytest.raises(ValidationFailedError):
        _chat_submit("")
    assert FakeLead.store == {}
    lead = _chat_submit(token)
    assert lead.source == svc.LeadSource.CHATBOT
    assert svc.to_out(lead)["source_label"] == "Chatbot"
    assert env.sent == []  # no second SMS


def test_a_chat_token_works_once(env):
    token = _run(svc.issue_chat_token("9876543210"))
    _chat_submit(token)
    with pytest.raises(ValidationFailedError):
        _chat_submit(token)


def test_a_bad_chat_field_does_not_spend_the_token(env):
    token = _run(svc.issue_chat_token("9876543210"))
    with pytest.raises(ValidationFailedError):
        _chat_submit(token, enquiry_for="")
    assert _chat_submit(token).enquiry_for == svc.EnquiryFor.USER


def test_a_chat_lead_for_a_landing_lead_keeps_one_row_and_its_source(env):
    _run(svc.send_code("9876543210"))
    _submit(env.sent[-1][1])
    assert _run(svc.has_lead("9876543210"))
    lead = _chat_submit(_run(svc.issue_chat_token("9876543210")), city="Bhopal")
    assert len(FakeLead.store) == 1
    assert lead.submissions == 2
    assert lead.city == "Bhopal"
    assert lead.source == svc.LeadSource.LANDING  # where they first came from


def test_old_leads_without_a_source_show_as_landing(env):
    out = svc.to_out(FakeLead(full_name="A", mobile="9876543210", city="X", email=None,
                              experience=None, enquiry_for=None, source=None))
    assert out["source"] == "LANDING"
    assert out["source_label"] == "Landing page"


def test_the_chat_verify_hands_out_a_token_and_says_if_already_a_lead(env, monkeypatch):
    async def ok(purpose, m, code):
        return True

    monkeypatch.setattr(bot, "verify_otp", ok)
    res = _run(bot.verify_bot_otp(bot.BotOtpVerify(mobile="9876543210", otp="1234")))
    assert res.data["verified"] is True
    assert res.data["has_lead"] is False
    assert res.data["chat_token"]
    _chat_submit(res.data["chat_token"])
    res = _run(bot.verify_bot_otp(bot.BotOtpVerify(mobile="9876543210", otp="1234")))
    assert res.data["has_lead"] is True


def test_the_chat_lead_route_is_rate_limited():
    assert inspect.getsource(bot).count('dependencies=[rate_limit("auth")]') == 3


def test_the_lead_code_sms_greets_the_name_on_the_form(env):
    """ "Dear <name>," (client, 9 Dec 2026); no name -> the SMS says Customer."""
    _run(svc.send_code("9876543210", "Neha Singh"))
    _run(svc.send_code("9876543211"))
    assert env.names == ["Neha Singh", None]

