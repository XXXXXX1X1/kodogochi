"""Сообщения об инцидентах: текст собирает код из полей разбора, модель текста не пишет.

Подпись к фото ограничена 1024 символами; считаем длину готового HTML (с запасом) и при нехватке места
по шагам убираем второстепенное: цитату, пояснение к коммиту, подсказку.
"""
from __future__ import annotations

import html
from dataclasses import dataclass, field

from aiogram.types import InlineKeyboardButton, InlineKeyboardMarkup

from .art import avatar_for_incident

CAPTION_LIMIT = 1024
LOG_LIMIT = 3500
CONFIDENCE = {"high": "высокая", "medium": "средняя", "low": "низкая, это догадка"}
CULPRIT_LEAD = {"high": "Причина в коммите", "medium": "Похоже, причина в коммите",
                "low": "Возможно, причина в коммите"}
NOTES = {
    "private": "код приватного репозитория не уходит в Claude, включить можно командой /deep on",
    "budget": "дневной лимит ИИ исчерпан, завтра вернусь к полным разборам",
    "unavailable": "Claude сейчас недоступен",
    "rejected": "ответ Claude не прошёл проверку",
    "nodata": "GitHub не отдал ни лог, ни коммиты",
}
LOG_UNAVAILABLE = "⚠️ GitHub не отдал лог шага, смотрю по аннотациям и коммитам."
REPLY_HINT = "Можно ответить на это сообщение, чтобы уточнить."

E = html.escape


def person(name: str, member) -> str:
    """Логин или имя автора; участник чата с привязанным логином становится упоминанием."""
    if member is None:
        return E(name)
    return f'<a href="tg://user?id={member["tg_user_id"]}">{E(member["alias"] or name)}</a>'


@dataclass
class Ref:
    sha: str
    author: str  # уже готовый HTML (person)
    subject: str
    url: str

    def link(self) -> str:
        short = E(self.sha[:7])
        return f'<a href="{E(self.url, quote=True)}">{short}</a>' if self.url else f"<code>{short}</code>"

    def titled(self, with_author: bool = True) -> str:
        subject = f" «{E(shorten(self.subject, 60))}»" if self.subject else ""
        return f"{self.link()}{subject}" + (f" ({self.author})" if with_author else "")


@dataclass
class View:
    id: int
    pet: str
    health: int
    dead: bool
    repo: str
    workflow: str
    branch: str
    attempts: int
    job: str | None = None
    step: str | None = None
    analysis: dict | None = None
    note: str | None = None
    error_line: str = ""
    location: str | None = None
    log_available: bool = True
    has_log: bool = False
    recent: list[Ref] = field(default_factory=list)
    culprit: Ref | None = None
    fixing_by: str | None = None  # готовый HTML
    flaky_marked: bool = False
    run_url: str | None = None
    diff_url: str | None = None
    minutes: int = 0
    fix: Ref | None = None
    rerun: bool = False
    rerun_attempt: int | None = None
    revived: bool = False
    still_red: int = 0


@dataclass
class Card:
    caption: str
    avatar: str
    markup: InlineKeyboardMarkup | None


def shorten(text: str, limit: int) -> str:
    return text if len(text) <= limit else text[:limit - 3].rstrip() + "..."


def duration(minutes: int) -> str:
    if minutes < 1:
        return "меньше минуты"
    if minutes < 60:
        return f"{minutes} мин"
    hours, rest = divmod(minutes, 60)
    if hours < 24:
        return f"{hours} ч {rest} мин" if rest else f"{hours} ч"
    days, hours = divmod(hours, 24)
    return f"{days} д {hours} ч" if hours else f"{days} д"


def thinking(pet: str) -> str:
    return f"🤒 <b>{E(pet)} заболел</b>, смотрю лог..."


def unplugged(pet: str, repo: str) -> str:
    return f"🔌 <b>{E(pet)} больше не следит за {E(repo)}</b>\nРепозиторий отключили, поэтому это сообщение не обновится."


def _header(v: View) -> str:
    if v.dead:
        return f"🪦 <b>{E(v.pet)} не с нами</b>, а сборка опять упала" + (f" · попытка {v.attempts}"
                                                                         if v.attempts > 1 else "")
    if v.attempts > 1:
        return f"🤒 <b>{E(v.pet)} всё ещё болеет</b> · попытка {v.attempts} · здоровье {v.health}/100"
    return f"🤒 <b>{E(v.pet)} заболел</b> · здоровье {v.health}/100"


def _meta(v: View) -> str:
    return f"<i>{E(v.repo)} · {E(v.workflow)} · {E(v.branch)}</i>"


def _where(v: View, location: str | None) -> str | None:
    parts = []
    if v.step:
        parts.append(f"шаг «{E(v.step)}»")
    if location:
        parts.append(f"<code>{E(location)}</code>")
    return "Где: " + ", ".join(parts) if parts else None


def _analysis_body(v: View, level: int) -> list[str]:
    a = v.analysis
    lines = [f"<b>{E(a['headline'])}</b>", E(shorten(a["what_broke"], 200 if level >= 4 else 300))]
    lines.append(_where(v, a.get("where")) or "")
    lines.append("")
    why = shorten(a["why"], 160 if level >= 3 else 300)
    lines.append(f"Почему: {E(why)}")
    if v.culprit is not None:
        reason = "" if level >= 3 or not a["culprit_reason"] else f": {E(a['culprit_reason'])}"
        lines.append(f"{CULPRIT_LEAD[a['confidence']]} {v.culprit.titled()}{reason}")
    elif v.recent and a["confidence"] != "low":
        lines.append("Среди последних коммитов причины нет: похоже, дело не в свежих правках.")
    if a["flaky_suspected"]:
        lines.append("🎲 Похоже на флак: сначала просто перезапустите сборку.")
    lines.append(f"Что делать: {E(shorten(a['fix'], 180 if level >= 4 else 300))}")
    if a["verify"]:
        lines.append(f"Проверить: <code>{E(a['verify'])}</code>")
    if a["evidence"] and level < 2:
        lines.append(f"В логе: <code>{E(shorten(a['evidence'], 90 if level >= 1 else 200))}</code>")
    lines.append(f"Уверенность: {CONFIDENCE[a['confidence']]}")
    return lines


def _template_body(v: View, level: int) -> list[str]:
    lines = [f"<i>Разбор без ИИ: {E(NOTES.get(v.note or '', 'ИИ недоступен'))}.</i>"]
    if v.step:
        lines.append(f"Упал шаг «{E(v.step)}»" + (f" в job {E(v.job)}" if v.job else "") + ".")
    else:
        lines.append("Сборка упала." if not v.job else f"Упал job {E(v.job)}.")
    if v.location:
        lines.append(f"Где: <code>{E(v.location)}</code>")
    if v.error_line:
        lines.append(f"Первая ошибка в логе: <code>{E(shorten(v.error_line, 90 if level >= 1 else 200))}</code>")
    if v.recent and level < 3:
        lines.append("Последние коммиты: " + ", ".join(r.titled() for r in v.recent[-3:]))
    return lines


def _status(v: View) -> list[str]:
    lines = []
    if v.fixing_by:
        lines.append(f"🔧 Чинит: {v.fixing_by}")
    if v.flaky_marked:
        lines.append("🎲 Отмечено как флак, здоровье не трогаю.")
    return lines


def open_text(v: View, level: int) -> str:
    body = _analysis_body(v, level) if v.analysis else _template_body(v, level)
    lines = [_header(v), _meta(v), ""]
    lines += [line for line in body if line is not None]
    if not v.log_available:
        lines.append(LOG_UNAVAILABLE)
    lines += _status(v)
    if level < 2:
        lines += ["", REPLY_HINT]
    return "\n".join(lines).replace("\n\n\n", "\n\n").strip()


def open_card(v: View) -> Card:
    text = ""
    for level in range(5):
        text = open_text(v, level)
        if len(text) <= CAPTION_LIMIT:
            break
    else:
        text = "\n".join([_header(v), _meta(v), "",
                          f"<b>{E(shorten((v.analysis or {}).get('headline') or v.error_line or 'Сборка упала', 120))}</b>"])
    unsure = v.analysis is None or v.analysis["confidence"] == "low" or v.analysis["flaky_suspected"]
    avatar = avatar_for_incident(dead=v.dead, health=v.health, attempts=v.attempts, unsure=unsure)
    return Card(text, avatar, keyboard(v))


def resolved_card(v: View) -> Card:
    if v.revived:
        head = f"✨ <b>{E(v.pet)} воскрес!</b> · здоровье {v.health}/100"
    elif v.still_red:
        head = f"💊 <b>{E(v.workflow)} снова зелёный</b>"
    else:
        head = f"💊 <b>{E(v.pet)} выздоровел</b> · здоровье {v.health}/100"
    lines = [head, _meta(v), ""]
    if v.rerun:
        again = f" с попытки {v.rerun_attempt}" if v.rerun_attempt and v.rerun_attempt > 1 else ""
        lines.append(f"Коммит тот же, а сборка прошла{again}: перезапуск помог, похоже на флак.")
        if v.analysis:
            lines.append(f"Падало: {E(v.analysis['headline'])}. Стоит присмотреться к этому месту.")
    else:
        lines.append(f"Починил {v.fix.author} коммитом {v.fix.titled(with_author=False)}." if v.fix else
                     "Сборка снова зелёная.")
        if v.culprit is not None and (v.fix is None or v.culprit.sha != v.fix.sha):
            lines.append(f"Причиной был {v.culprit.titled()}.")
        elif v.analysis and v.culprit is None:
            lines.append(f"Падало: {E(v.analysis['headline'])}.")
    lines.append(f"Простой: {duration(v.minutes)}.")
    if v.still_red:
        lines.append(f"Но питомец ещё болеет: красных workflow осталось {v.still_red}.")
    avatar = ("sick" if v.health > 40 else "very_sick") if v.still_red else "revived" if v.revived else "proud"
    markup = None
    if v.fix and v.fix.url:
        markup = InlineKeyboardMarkup(inline_keyboard=[[InlineKeyboardButton(text="Дифф починки", url=v.fix.url)]])
    return Card("\n".join(lines), avatar, markup)


def keyboard(v: View) -> InlineKeyboardMarkup:
    first = []
    if v.has_log:
        first.append(InlineKeyboardButton(text="Лог", callback_data=f"inc:log:{v.id}"))
    elif v.run_url:
        first.append(InlineKeyboardButton(text="Открыть прогон", url=v.run_url))
    if v.diff_url:
        first.append(InlineKeyboardButton(text="Дифф", url=v.diff_url))
    second = [InlineKeyboardButton(text="Я чиню", callback_data=f"inc:fix:{v.id}"),
              InlineKeyboardButton(text="Не флак" if v.flaky_marked else "Флак", callback_data=f"inc:flaky:{v.id}")]
    return InlineKeyboardMarkup(inline_keyboard=[row for row in (first, second) if row])


def log_message(tail: str, run_url: str | None) -> str:
    """Хвост лога в <pre>; лимит считается по экранированному тексту, резать надо до экранирования."""
    keep = len(tail)
    while len(E(tail[-keep:])) > LOG_LIMIT:
        keep = int(keep * 0.9)
    body = tail[-keep:]
    if keep < len(tail):
        body = body[body.find("\n") + 1:]
    link = f'\n<a href="{E(run_url, quote=True)}">Прогон на GitHub</a>' if run_url else ""
    return f"<pre>{E(body)}</pre>{link}"


def changed_reply(text: str, from_commit: bool) -> str:
    suffix = " (по сообщению коммита)" if from_commit else ""
    return f"Что изменилось: {E(text)}{suffix}"
