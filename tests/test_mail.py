"""Выгрузка Excel на почту: настройки, письмо, еженедельная отправка, команда и кнопка."""

import email
import io
import smtplib
from dataclasses import replace
from datetime import datetime

import openpyxl
import pytest

from budget_bot import mailer
from budget_bot.app import build_application
from budget_bot.config import ConfigError, EmailExport, load_config
from budget_bot.jobs import run_weekly
from test_flow import A, AN, B, BN, onboard_quick
from tg_sim import FakeTelegram, Sim, button, texts

EMAIL = EmailExport(to="me@example.com", host="smtp.example.com", port=587, user="bot@example.com",
                    password="app-password", sender="bot@example.com", user_ids=frozenset({A}))

ENV_KEYS = ["BOT_TOKEN", "ALLOWED_USER_IDS", "EXPORT_EMAIL", "EXPORT_USER_IDS", "SMTP_HOST", "SMTP_PORT",
            "SMTP_USER", "SMTP_PASSWORD", "SMTP_FROM"]


class FakeSMTP:
    """Подменяет smtplib.SMTP / SMTP_SSL и запоминает, что бот делал с сервером."""

    sent: list = []
    calls: list = []
    fail: Exception | None = None

    def __init__(self, host, port, timeout=None, context=None):
        self.calls.append(("connect", host, port, "ssl" if context is not None else "plain"))

    def __enter__(self):
        return self

    def __exit__(self, *exc):
        self.calls.append(("quit",))

    def starttls(self, context=None):
        self.calls.append(("starttls",))

    def login(self, user, password):
        self.calls.append(("login", user, password))
        if self.fail:
            raise self.fail

    def send_message(self, msg):
        self.sent.append(msg)


@pytest.fixture
def smtp(monkeypatch):
    FakeSMTP.sent, FakeSMTP.calls, FakeSMTP.fail = [], [], None
    monkeypatch.setattr(mailer.smtplib, "SMTP", FakeSMTP)
    monkeypatch.setattr(mailer.smtplib, "SMTP_SSL", FakeSMTP)
    return FakeSMTP


async def make_sim(cfg):
    fake = FakeTelegram()
    state = Sim(None, fake, datetime(2026, 9, 27, 14, 30))
    app = build_application(cfg, clock=state.clock, request=fake, persistence=False)
    state.app = app
    await app.initialize()
    return state


@pytest.fixture
async def msim(cfg):
    state = await make_sim(replace(cfg, email=EMAIL))
    try:
        yield state
    finally:
        await state.app.shutdown()


async def ready(sim, uid=A, name=AN):
    s = await sim.text(uid, name, "/start")
    await onboard_quick(sim, uid, name, s)


def attachments(msg):
    parsed = email.message_from_bytes(msg.as_bytes())
    return {part.get_filename(): part.get_payload(decode=True) for part in parsed.walk() if part.get_filename()}


# --- настройки ------------------------------------------------------------------------------------------------
@pytest.fixture
def env(monkeypatch):
    for key in ENV_KEYS:
        monkeypatch.delenv(key, raising=False)
    monkeypatch.setenv("BOT_TOKEN", "1:x")
    return monkeypatch


def test_email_off_without_export_email(env):
    assert load_config(env_file=None).email is None


def test_email_config_defaults(env):
    env.setenv("ALLOWED_USER_IDS", "802978227")
    env.setenv("EXPORT_EMAIL", "me@gmail.com")
    env.setenv("SMTP_USER", "me@gmail.com")
    env.setenv("SMTP_PASSWORD", "abcd efgh ijkl mnop")
    cfg = load_config(env_file=None).email
    assert cfg == EmailExport(to="me@gmail.com", host="smtp.gmail.com", port=587, user="me@gmail.com",
                              password="abcdefghijklmnop", sender="me@gmail.com",
                              user_ids=frozenset({802978227}))


def test_email_config_errors(env):
    env.setenv("EXPORT_EMAIL", "me@gmail.com")
    with pytest.raises(ConfigError, match="SMTP_USER"):
        load_config(env_file=None)
    env.setenv("SMTP_USER", "me@gmail.com")
    env.setenv("SMTP_PASSWORD", "secret")
    env.setenv("ALLOWED_USER_IDS", "1,2")
    with pytest.raises(ConfigError, match="EXPORT_USER_IDS"):  # двое в боте — надо явно сказать, чьи таблицы
        load_config(env_file=None)
    env.setenv("EXPORT_USER_IDS", "1")
    env.setenv("SMTP_PORT", "465")
    cfg = load_config(env_file=None).email
    assert cfg.user_ids == frozenset({1}) and cfg.port == 465
    env.setenv("SMTP_PORT", "smtp")
    with pytest.raises(ConfigError, match="SMTP_PORT"):
        load_config(env_file=None)
    env.setenv("SMTP_PORT", "587")
    env.setenv("EXPORT_EMAIL", "not-an-address")
    with pytest.raises(ConfigError, match="EXPORT_EMAIL"):
        load_config(env_file=None)


# --- письмо и SMTP --------------------------------------------------------------------------------------------
def test_build_message():
    msg = mailer.build_message(EMAIL, datetime(2026, 9, 27, 9, 0), [("budget_Аня_2026-09-27.xlsx", b"PK\x03\x04")])
    assert msg["Subject"] == "Budget bot export 2026-09-27"
    assert msg["To"] == "me@example.com" and msg["From"] == "bot@example.com"
    assert attachments(msg) == {"budget_Аня_2026-09-27.xlsx": b"PK\x03\x04"}
    assert mailer.mask("fukbenn@gmail.com") == "f***@gmail.com"


def test_send_uses_starttls_or_ssl(smtp):
    msg = mailer.build_message(EMAIL, datetime(2026, 9, 27, 9, 0), [("a.xlsx", b"x")])
    mailer.send(EMAIL, msg)
    assert smtp.calls == [("connect", "smtp.example.com", 587, "plain"), ("starttls",),
                          ("login", "bot@example.com", "app-password"), ("quit",)]
    smtp.calls.clear()
    mailer.send(replace(EMAIL, port=465), msg)
    assert smtp.calls[0] == ("connect", "smtp.example.com", 465, "ssl") and ("starttls",) not in smtp.calls
    assert len(smtp.sent) == 2


# --- бот ------------------------------------------------------------------------------------------------------
async def test_weekly_job_mails_only_export_users(msim, smtp):
    await ready(msim)
    await ready(msim, B, BN)
    await msim.text(A, AN, "45 хлеб")
    msim._new()
    await run_weekly(msim.app)
    assert sum(1 for x in msim._new() if "Сводка" in x.text) == 2  # сводки как обычно
    assert len(smtp.sent) == 1
    files = attachments(smtp.sent[0])
    assert list(files) == ["budget_Аня_2026-09-27.xlsx"]  # таблица Бори в письмо не попала
    wb = openpyxl.load_workbook(io.BytesIO(files["budget_Аня_2026-09-27.xlsx"]), read_only=True)
    assert "Операции" in wb.sheetnames


async def test_weekly_job_survives_smtp_error(msim, smtp):
    await ready(msim)
    smtp.fail = smtplib.SMTPAuthenticationError(535, b"bad credentials")
    msim._new()
    await run_weekly(msim.app)  # не падает
    assert any("Сводка" in x.text for x in msim._new())
    assert not smtp.sent


async def test_mail_command_and_button(msim, smtp):
    await ready(msim)
    s = await msim.text(A, AN, "/mailexport")
    assert "Отправил на m***@example.com" in texts(s) and "Budget bot export 2026-09-27" in texts(s)
    assert len(smtp.sent) == 1
    s = await msim.text(A, AN, "📁 Excel")
    mid, cb = button(s, "Отправить на почту")
    s = await msim.press(A, AN, mid, cb)
    assert "Отправил на" in texts(s) and len(smtp.sent) == 2


async def test_mail_command_errors(msim, smtp):
    await ready(msim, B, BN)
    s = await msim.text(B, BN, "/mailexport")
    assert "не входит в выгрузку" in texts(s) and not smtp.sent
    s = await msim.text(B, BN, "📁 Excel")
    assert not any(b["text"].startswith("📧") for x in s for b in x.buttons)  # у Бори кнопки нет
    await ready(msim)
    smtp.fail = smtplib.SMTPAuthenticationError(535, b"bad credentials")
    s = await msim.text(A, AN, "/mailexport")
    assert "Не получилось отправить" in texts(s) and "SMTPAuthenticationError" in texts(s)
    assert "app-password" not in texts(s)


async def test_mail_command_when_disabled(sim, smtp):
    await ready(sim)
    s = await sim.text(A, AN, "/mailexport")
    assert "выключена" in texts(s) and not smtp.sent
    s = await sim.text(A, AN, "📁 Excel")
    assert not any(b["text"].startswith("📧") for x in s for b in x.buttons)
