"""Сценарии демо-симулятора: поломки с обратной правкой, безобидные правки и PR.

Файлы config/sim/*.json скопированы из репозитория kodogochi-demo (папка sim): там их проверяет
sim/check_scenarios.py, здесь ими пользуется симулятор. Персонажи вымышлены: это подписи коммитов, не люди.
"""
from __future__ import annotations

import json
import re
from dataclasses import dataclass
from pathlib import Path

PERSONAS = {"Аня Смирнова": "anya@demo.kodogochi", "Петя Волков": "petya@demo.kodogochi",
            "Вика Лебедева": "vika@demo.kodogochi"}
FEMALE = frozenset({"Аня Смирнова", "Вика Лебедева"})  # для родов в шаблонных сообщениях
DEFAULT_PR_BODY = "Небольшая правка, посмотрите, пожалуйста."
AUTHOR_RE = re.compile(r"Автор: ([^,\n]+), вымышленный персонаж демо-команды\.")


def author_line(persona: str) -> str:
    return f"Автор: {persona}, вымышленный персонаж демо-команды."


def reviewer_for(persona: str) -> str:
    """Кто из демо-команды «принимает» PR персонажа: всегда другой и всегда один и тот же."""
    return next(p for p in PERSONAS if p != persona)


def persona_of(pr_body: str) -> str | None:
    """Персонаж из тела PR симулятора; у PR настоящих команд такой строки нет."""
    m = AUTHOR_RE.search(pr_body)
    return m.group(1) if m and m.group(1) in PERSONAS else None


@dataclass(frozen=True)
class Edit:
    path: str
    find: str
    replace: str


def inverse(edits: tuple[Edit, ...]) -> tuple[Edit, ...]:
    """Откат правок: обратный порядок, find и replace меняются местами."""
    return tuple(Edit(e.path, e.replace, e.find) for e in reversed(edits))


@dataclass(frozen=True)
class WrongFix:
    """Неудачная первая попытка починки: третий персонаж, сборка остаётся красной."""
    author: str
    message: str
    edits: tuple[Edit, ...]


@dataclass(frozen=True)
class Scenario:
    id: str
    title: str
    kind: str
    author_break: str
    author_fix: str
    message_break: str
    message_fix: str
    edits: tuple[Edit, ...]
    wrong_fix: WrongFix | None = None
    pr: bool = False  # поломку можно доставить через PR
    pr_body: str = DEFAULT_PR_BODY

    @property
    def paths(self) -> frozenset[str]:
        """Файлы, которых касается любой шаг сюжета: в них нельзя вести два сюжета разом."""
        extra = self.wrong_fix.edits if self.wrong_fix else ()
        return frozenset(e.path for e in self.edits + extra)

    def fix_edits(self, wrong_applied: bool) -> tuple[Edit, ...]:
        """Что откатывает настоящая починка: поломку и, если она была, неудачную попытку (сначала её)."""
        edits = self.edits + self.wrong_fix.edits if wrong_applied and self.wrong_fix else self.edits
        return inverse(edits)


@dataclass(frozen=True)
class Chore:
    author: str
    message: str
    path: str
    append: str


@dataclass(frozen=True)
class PrSpec:
    author: str
    branch: str
    title: str
    body: str
    path: str
    append: str


@dataclass(frozen=True)
class Library:
    scenarios: tuple[Scenario, ...]
    chores: tuple[Chore, ...]
    prs: tuple[PrSpec, ...]


def _persona(name: str, where: str) -> str:
    if name not in PERSONAS:
        raise ValueError(f"{where}: неизвестный персонаж {name!r}")
    return name


def _wrong_fix(s: dict) -> WrongFix | None:
    raw = s.get("wrong_fix")
    if raw is None:
        return None
    author = _persona(raw["author"], s["id"])
    if author in (s["author_break"], s["author_fix"]):
        raise ValueError(f"{s['id']}: неудачную попытку делает третий персонаж")
    if not raw["edits"]:
        raise ValueError(f"{s['id']}: в wrong_fix нет правок")
    return WrongFix(author, raw["message"], tuple(Edit(**e) for e in raw["edits"]))


def load(directory: Path) -> Library:
    def read(name: str) -> list[dict]:
        return json.loads((directory / "sim" / name).read_text(encoding="utf-8"))

    scenarios = []
    for s in read("scenarios.json"):
        if not s["edits"]:
            raise ValueError(f"{s['id']}: нет правок")
        if s["author_break"] == s["author_fix"]:
            raise ValueError(f"{s['id']}: чинит тот же, кто сломал")
        scenarios.append(Scenario(
            id=s["id"], title=s["title"], kind=s["kind"], message_break=s["message_break"],
            message_fix=s["message_fix"], author_break=_persona(s["author_break"], s["id"]),
            author_fix=_persona(s["author_fix"], s["id"]), edits=tuple(Edit(**e) for e in s["edits"]),
            wrong_fix=_wrong_fix(s), pr=bool(s.get("pr")), pr_body=s.get("pr_body", DEFAULT_PR_BODY)))
    if len({s.id for s in scenarios}) != len(scenarios):
        raise ValueError("id сценариев должны быть уникальны")
    chores = [Chore(**{**c, "author": _persona(c["author"], c["message"])}) for c in read("chores.json")]
    prs = [PrSpec(**{**p, "author": _persona(p["author"], p["branch"])}) for p in read("prs.json")]
    if not (scenarios and chores and prs):
        raise ValueError("в config/sim пустая библиотека")
    return Library(tuple(scenarios), tuple(chores), tuple(prs))
