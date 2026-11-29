"""Дайджест за сутки: цифры считает SQL по таблице инцидентов, фразу-вывод пишет Claude, если ему можно."""
from __future__ import annotations

import html
import logging
from datetime import datetime, time, timedelta
from zoneinfo import ZoneInfo

from aiogram.exceptions import TelegramAPIError, TelegramForbiddenError

from .clock import iso
from .render import duration

log = logging.getLogger("kodogochi.digest")

WINDOW = timedelta(hours=24)
SEND_FROM, SEND_UNTIL = time(9, 0), time(13, 0)  # позже обеда утренняя сводка уже не нужна: пропускаем день
E = html.escape


def collect(db, chat_id: int, now: datetime) -> dict:
    since = iso(now - WINDOW)
    failures = db.one("SELECT COUNT(*) AS n FROM incident WHERE chat_id = ? AND opened_at >= ?", chat_id, since)["n"]
    fixed = db.one(
        "SELECT COUNT(*) AS n, COALESCE(SUM(fix_rerun), 0) AS reruns,"
        " COALESCE(AVG((julianday(resolved_at) - julianday(opened_at)) * 1440), 0) AS avg_min,"
        " COALESCE(MAX((julianday(resolved_at) - julianday(opened_at)) * 1440), 0) AS max_min"
        " FROM incident WHERE chat_id = ? AND status = 'resolved' AND resolved_at >= ?", chat_id, since)
    steps = db.all("SELECT failed_step AS name, COUNT(*) AS n FROM incident WHERE chat_id = ? AND opened_at >= ?"
                   " AND failed_step IS NOT NULL GROUP BY failed_step ORDER BY n DESC, name LIMIT 3", chat_id, since)
    fixers = db.all("SELECT fix_author AS name, COUNT(*) AS n FROM incident WHERE chat_id = ? AND status = 'resolved'"
                    " AND resolved_at >= ? AND fix_rerun = 0 AND fix_author IS NOT NULL AND fix_author != ''"
                    " GROUP BY fix_author ORDER BY n DESC, name LIMIT 3", chat_id, since)
    open_now = db.one("SELECT COUNT(*) AS n FROM incident WHERE chat_id = ? AND status = 'open'", chat_id)["n"]
    return {"failures": failures, "fixed": fixed["n"], "reruns": fixed["reruns"],
            "avg_minutes": round(fixed["avg_min"]), "max_minutes": round(fixed["max_min"]), "open_now": open_now,
            "top_steps": [{"step": r["name"], "times": r["n"]} for r in steps],
            "fixers": [{"name": r["name"], "times": r["n"]} for r in fixers]}


def avatar_for(s: dict) -> str:
    if s["open_now"]:
        return "worried"
    return "proud" if s["failures"] or s["fixed"] else "happy"


def text(pet: str, s: dict, phrase: str | None) -> str:
    lines = [f"📊 <b>{E(pet)}: итоги за сутки</b>"]
    if not (s["failures"] or s["fixed"]):
        lines.append("Новых падений нет." if s["open_now"] else "Сборки не падали и не чинились.")
    else:
        fixed = f"починено {s['fixed']}" + (f" (перезапуском {s['reruns']})" if s["reruns"] else "")
        lines.append(f"Упало: {s['failures']}, {fixed}.")
    if s["fixed"]:
        lines.append(f"Простой: в среднем {duration(s['avg_minutes'])}, дольше всего {duration(s['max_minutes'])}.")
    if s["top_steps"]:
        steps = ", ".join(f"«{E(t['step'])}» ({t['times']})" for t in s["top_steps"])
        lines.append(f"Чаще всего падал шаг: {steps}.")
    if s["fixers"]:
        lines.append("Чинили: " + ", ".join(f"{E(f['name'])} ({f['times']})" for f in s["fixers"]) + ".")
    lines.append(f"Красных сборок сейчас: {s['open_now']}." if s["open_now"] else "Сейчас всё зелёное.")
    if phrase:
        lines += ["", E(phrase)]
    return "\n".join(lines)


async def send_digest(ctx, chat) -> bool:
    chat_id, now = chat["chat_id"], ctx.clock.now()
    stats = collect(ctx.db, chat_id, now)
    phrase = None
    if stats["failures"] or stats["fixed"]:
        phrase = await ctx.analyst.summarize_digest(stats, allowed=chat["llm_mode"] == "full",
                                                   chat_id=chat_id)
    try:
        await ctx.avatars.send(ctx.bot, chat_id, avatar_for(stats), text(chat["name"], stats, phrase))
    except TelegramForbiddenError:
        log.warning("chat %s: bot has no access, digest paused", chat_id)
        with ctx.db.tx() as c:
            c.execute("UPDATE chat SET delivery_blocked = 1 WHERE chat_id = ?", (chat_id,))
        return False
    except TelegramAPIError:
        log.warning("chat %s: digest not delivered", chat_id, exc_info=True)
        return False
    return True


async def send_due(ctx) -> None:
    """Раз в сутки в 09:00 по часовому поясу чата, обычные чаты без демо-профиля; без событий молчим."""
    now = ctx.clock.now()
    for chat in ctx.db.all("SELECT * FROM chat WHERE status = 'active' AND demo = 0 AND delivery_blocked = 0"):
        local = now.astimezone(ZoneInfo(chat["tz"]))
        today = local.date().isoformat()
        if chat["digest_date"] == today or not SEND_FROM <= local.time() < SEND_UNTIL:
            continue
        with ctx.db.tx() as c:  # отметка до отправки: сводка уйдёт не больше раза в сутки
            c.execute("UPDATE chat SET digest_date = ? WHERE chat_id = ?", (today, chat["chat_id"]))
        stats = collect(ctx.db, chat["chat_id"], now)
        if stats["failures"] or stats["fixed"]:
            await send_digest(ctx, chat)
