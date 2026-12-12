"""Выгрузка Excel-таблиц на почту по SMTP (раз в неделю и по команде /mailexport)."""

from __future__ import annotations

import asyncio
import logging
import smtplib
import ssl
from dataclasses import dataclass, field
from datetime import date, datetime
from email.message import EmailMessage
from email.utils import formatdate, make_msgid

from .config import EmailExport
from .excel_store import export_filename
from .services import Services

log = logging.getLogger(__name__)

SUBJECT = "Budget bot export"  # постоянная часть темы — по ней письма легко найти поиском
XLSX_TYPE = ("application", "vnd.openxmlformats-officedocument.spreadsheetml.sheet")
SMTP_TIMEOUT = 30


@dataclass
class ExportResult:
    files: list[str] = field(default_factory=list)  # имена вложений
    subject: str = ""


def subject_for(day: date) -> str:
    return f"{SUBJECT} {day:%Y-%m-%d}"


def mask(address: str) -> str:
    """f***@gmail.com — чтобы не светить адрес целиком в чате."""
    local, _, domain = address.partition("@")
    return f"{local[:1]}***@{domain}"


def build_message(cfg: EmailExport, now: datetime, attachments: list[tuple[str, bytes]]) -> EmailMessage:
    msg = EmailMessage()
    msg["Subject"] = subject_for(now.date())
    msg["From"] = cfg.sender
    msg["To"] = cfg.to
    msg["Date"] = formatdate(localtime=True)
    msg["Message-ID"] = make_msgid(domain=cfg.sender.partition("@")[2] or None)
    names = "\n".join(f"• {name}" for name, _ in attachments)
    msg.set_content(
        f"Выгрузка таблиц бюджета из Telegram-бота на {now:%d.%m.%Y %H:%M}.\n\n"
        f"Во вложении:\n{names}\n\n"
        "Листы: Сводка, Операции, Бюджет, Постоянные, Карты, По месяцам, Анкета, Профиль.\n"
    )
    for name, content in attachments:
        msg.add_attachment(content, maintype=XLSX_TYPE[0], subtype=XLSX_TYPE[1], filename=name)
    return msg


def send(cfg: EmailExport, msg: EmailMessage) -> None:
    """Отправляет письмо: порт 465 — сразу SSL, иначе (587) — STARTTLS."""
    context = ssl.create_default_context()
    if cfg.port == 465:
        server = smtplib.SMTP_SSL(cfg.host, cfg.port, timeout=SMTP_TIMEOUT, context=context)
    else:
        server = smtplib.SMTP(cfg.host, cfg.port, timeout=SMTP_TIMEOUT)
    with server:
        if cfg.port != 465:
            server.starttls(context=context)
        server.login(cfg.user, cfg.password)
        server.send_message(msg)


async def export_to_email(s: Services) -> ExportResult:
    """Собирает таблицы пользователей из EXPORT_USER_IDS в одно письмо и отправляет его.

    Бросает исключение, если отправка не удалась; пользователей без таблицы пропускает.
    """
    cfg = s.cfg.email
    if cfg is None:
        raise RuntimeError("выгрузка на почту выключена (не задан EXPORT_EMAIL)")
    now = s.now()
    attachments: list[tuple[str, bytes]] = []
    for user_id in sorted(cfg.user_ids):
        data = s.store.load(user_id)
        if data is None:
            continue
        s.store.save(data, now)  # пересобрать «Сводку» на сегодня
        name = export_filename(data.profile.name or str(user_id), now)
        attachments.append((name, s.store.path(user_id).read_bytes()))
    result = ExportResult(files=[name for name, _ in attachments], subject=subject_for(now.date()))
    if not attachments:
        log.info("выгрузка на почту: у пользователей из EXPORT_USER_IDS ещё нет таблиц")
        return result
    await asyncio.to_thread(send, cfg, build_message(cfg, now, attachments))
    log.info("выгрузка на почту: отправлено %d файл(ов) на %s", len(attachments), mask(cfg.to))
    return result
