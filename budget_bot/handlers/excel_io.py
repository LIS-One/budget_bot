"""📁 Excel: выгрузить свою таблицу и загрузить отредактированную обратно."""

from __future__ import annotations

import logging

from telegram import Update

from .. import fmt, mailer
from ..excel_store import WorkbookError, export_filename, read_workbook
from ..fmt import esc
from .common import Ctx, answer, kb, load, need_setup, show, svc

log = logging.getLogger(__name__)
MAX_UPLOAD = 5 * 1024 * 1024


async def export_excel(update: Update, context: Ctx) -> None:
    s = svc(context)
    data = load(context, update.effective_user.id)
    if data is None:
        await need_setup(update, context)
        return
    now = s.now()
    s.store.save(data, now)  # пересобрать «Сводку» на сегодня
    mail = s.cfg.email is not None and data.user_id in s.cfg.email.user_ids
    with s.store.path(data.user_id).open("rb") as fh:
        await context.bot.send_document(
            update.effective_chat.id, fh, filename=export_filename(data.profile.name, now),
            caption=("📁 Твоя таблица бюджета — открывается в Excel, Google Таблицах и Numbers.\n"
                     "✏️ Можно поправить данные и прислать файл обратно — я покажу, что изменилось, "
                     "и загружу после подтверждения."),
            reply_markup=kb([[("📧 Отправить на почту", "xm|send")]]) if mail else None,
        )


async def mail_export(update: Update, context: Ctx) -> None:
    """/mailexport и кнопка «📧 Отправить на почту»: то же письмо, что уходит раз в неделю."""
    s = svc(context)
    if update.callback_query:
        await answer(update)
    message = update.effective_message
    email = s.cfg.email
    if email is None:
        await message.reply_text("📧 Отправка на почту выключена: в .env на сервере не задан EXPORT_EMAIL.")
        return
    if update.effective_user.id not in email.user_ids:
        await message.reply_text("📧 Твоя таблица не входит в выгрузку на почту (EXPORT_USER_IDS на сервере).")
        return
    if load(context, update.effective_user.id) is None:
        await need_setup(update, context)
        return
    try:
        result = await mailer.export_to_email(s)
    except Exception as exc:  # noqa: BLE001 - показываем причину, чтобы было что чинить в .env
        log.exception("выгрузка на почту по команде не удалась")
        await message.reply_text(f"⚠️ Не получилось отправить письмо: <code>{esc(type(exc).__name__)}: "
                                 f"{esc(str(exc))[:300]}</code>\nПроверь SMTP_* в .env на сервере.")
        return
    files = "\n".join(f"• {esc(name)}" for name in result.files)
    await message.reply_text(f"📧 Отправил на {esc(mailer.mask(email.to))}\n"
                             f"Тема: <b>{esc(result.subject)}</b>\n{files}\n"
                             f"<i>Автоматически письмо уходит {s.cfg.summary_days} в {s.cfg.summary_time:%H:%M}.</i>")


async def on_document(update: Update, context: Ctx) -> None:
    s = svc(context)
    message = update.effective_message
    doc = message.document
    data = load(context, update.effective_user.id)
    if data is None:
        await need_setup(update, context)
        return
    if not (doc.file_name or "").lower().endswith(".xlsx"):
        await message.reply_text("Я принимаю только Excel-файлы .xlsx — например, таблицу, которую выгрузил через «📁 Excel».")
        return
    if (doc.file_size or 0) > MAX_UPLOAD:
        await message.reply_text("Файл слишком большой (больше 5 МБ).")
        return
    tmp = s.store.tmp_path(data.user_id)
    tg_file = await doc.get_file()
    await tg_file.download_to_drive(tmp)
    try:
        new, warnings = read_workbook(tmp, data.user_id, data.profile.currency)
    except WorkbookError as exc:
        tmp.unlink(missing_ok=True)
        await message.reply_text(f"⚠️ Не получилось загрузить: {esc(str(exc))}")
        return

    cur = new.profile.currency
    m = lambda x: fmt.money(x, cur)  # noqa: E731
    lines = [
        "📥 <b>Нашёл в файле:</b>",
        f"• Операций: {len(new.transactions)} (сейчас в боте {len(data.transactions)})",
        f"• Категорий: {len(new.categories)}, лимиты {m(new.limits_total)} (сейчас {fmt.money(data.limits_total, data.profile.currency)})",
        f"• Постоянных платежей: {len(new.fixed)} на {m(new.fixed_total)}",
        f"• Карт: {len(new.cards)}",
        f"• Доход {m(new.profile.income)}, цель накоплений {m(new.profile.savings_goal)}",
    ]
    if new.profile.name:
        lines.append(f"• Имя в профиле: {esc(new.profile.name)}")
    if warnings:
        lines.append("")
        lines.append(f"⚠️ Замечания ({len(warnings)}):")
        lines += [f"• {esc(w)}" for w in warnings[:6]]
        if len(warnings) > 6:
            lines.append(f"…и ещё {len(warnings) - 6}")
    lines += ["", "Заменить текущие данные данными из файла? Перед заменой я сохраню резервную копию."]
    context.user_data["import"] = str(tmp)
    await message.reply_text("\n".join(lines),
                             reply_markup=kb([[("✅ Загрузить", "xl|ok"), ("✖️ Отмена", "xl|no")]]))


async def on_import(update: Update, context: Ctx) -> None:
    s = svc(context)
    query = update.callback_query
    action = query.data.split("|")[1]
    path_str = context.user_data.pop("import", None)
    msg_id = query.message.message_id
    chat_id = update.effective_chat.id
    await answer(update)
    if not path_str or not s.store.tmp_path(update.effective_user.id).exists():
        await show(context, chat_id, msg_id, "Файл для загрузки не найден — пришли его ещё раз.")
        return
    tmp = s.store.tmp_path(update.effective_user.id)
    if action != "ok":
        tmp.unlink(missing_ok=True)
        await show(context, chat_id, msg_id, "Отменено — данные не менялись.")
        return
    old = load(context, update.effective_user.id)
    try:
        new, _ = read_workbook(tmp, update.effective_user.id, old.profile.currency if old else s.cfg.currency)
    except WorkbookError as exc:
        await show(context, chat_id, msg_id, f"⚠️ Не получилось загрузить: {esc(str(exc))}")
        return
    finally:
        tmp.unlink(missing_ok=True)
    now = s.now()
    s.store.backup(update.effective_user.id, f"before-import-{now:%Y%m%d-%H%M%S}")
    s.store.save(new, now)
    await show(context, chat_id, msg_id,
               f"✅ Данные из файла загружены: {len(new.transactions)} операций, {len(new.categories)} категорий. "
               "Прежняя версия сохранена в резервной копии.")
