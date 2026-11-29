"""Тексты сообщений по правилам питомца: PR, пятница, спячка, смерть. Собирает код из фактов, без ИИ.

В каждом сообщении названо, что случилось, где (репозиторий, PR), чьё это и сколько времени прошло.
Подпись к фото ограничена 1024 символами, поэтому compose отдаёт столько событий, сколько влезает.
"""
from __future__ import annotations

from typing import Callable

from .render import CAPTION_LIMIT, E, duration, shorten
from .sim_scenarios import FEMALE

# Картинка по самому важному событию в пачке: порядок = приоритет.
AVATAR = {"died": "dead", "friday_push": "panic", "pr_overdue": "sad", "pr_reviewed": "proud",
          "pr_merged": "proud", "fell_asleep": "sleeping", "pr_opened": "thinking"}
Who = Callable[[str], str]  # логин -> готовый HTML (упоминание или имя)


def _pr(f: dict) -> str:
    number = f.get("pr_number")
    title = f" «{E(shorten(f['pr_title'], 70))}»" if f.get("pr_title") else ""
    repo = f" в {E(f['repo'])}" if f.get("repo") else ""
    label = f"PR #{number}" if number else "PR"
    link = f'<a href="{E(f["pr_url"], quote=True)}">{label}</a>' if f.get("pr_url") else label
    return f"{link}{title}{repo}"


def _wait(f: dict) -> str:
    return duration(f["pr_wait_hours"] * 60) if f.get("pr_wait_hours") is not None else ""


def line(kind: str, f: dict, pet: str, who: Who, memorial_url: str) -> str:
    person = who(f["person"]) if f.get("person") else None
    name = E(pet)
    if kind == "pr_overdue":
        author = who(f["pr_author"]) if f.get("pr_author") else person
        owner = f" Автор: {author}." if author else ""
        return (f"😔 <b>{name} грустит</b>: {_pr(f)} ждёт ревью уже {_wait(f)}.{owner} "
                "Посмотрите, пожалуйста, кому-нибудь из команды!")
    if kind == "pr_opened":
        verb = "открыла" if f["persona"] in FEMALE else "открыл"
        return f"👀 <b>{name}</b>: {E(f['persona'])} {verb} {_pr(f)}, жду ревью."
    if kind == "pr_reviewed":
        by = f" Ревью сделал {person}." if person else ""
        waited = f" Ждал {_wait(f)}." if _wait(f) else ""
        return f"🎉 <b>{name} радуется</b>: {_pr(f)} наконец проверили.{by}{waited} Спасибо!"
    if kind == "pr_merged":
        by = f" Принял {person}." if person else ""
        waited = f" Ждал ревью {_wait(f)}." if _wait(f) else ""
        return f"🎉 <b>{name} доволен</b>: {_pr(f)} приняли.{by}{waited} Спасибо!"
    if kind == "friday_push":
        repo = f" {E(f['repo'])}" if f.get("repo") else ""
        by = f" от {person}" if person else ""
        return (f"😱 <b>{name} в панике</b>: в пятницу вечером ({E(f['local_time'])}) в ветку {E(f['branch'])}{repo} "
                f"пришла правка <code>{E(f['sha'])}</code>{by}. Давайте проверим, что всё работает.")
    if kind == "fell_asleep":
        where = ", ".join(E(r) for r in f.get("repos", [])) or "репозиториях"
        return (f"😴 <b>{name} засыпает</b>: уже {f['days']} д. нет новых правок в {where}. "
                "Разбудите его коммитом!")
    if kind == "died":
        return (f"🪦 <b>Здесь покоится {name}.</b> Сборка была красной {duration(f['red_minutes'])}, и он не выдержал. "
                f'Почините CI, и питомец вернётся. <a href="{E(memorial_url, quote=True)}">Страница памяти</a>')
    raise ValueError(f"нет текста для события {kind}")


def compose(events: list[tuple[str, dict]], pet: str, who: Who, memorial_url: str) -> tuple[str, str, int]:
    """(подпись, аватар, сколько первых событий вошло). Первое событие входит всегда."""
    lines: list[str] = []
    for kind, facts in events:
        text = line(kind, facts, pet, who, memorial_url)
        if lines and len("\n\n".join([*lines, text])) > CAPTION_LIMIT:
            break
        lines.append(text)
    kinds = [k for k, _ in events[:len(lines)]]
    avatar = AVATAR[min(kinds, key=list(AVATAR).index)]
    return "\n\n".join(lines), avatar, len(lines)
