"""Дневной бюджет на Claude: учёт токенов по ответам и потолок в долларах.

Цены Opus 5.5 за миллион токенов: вход 4, запись в кэш 5, чтение из кэша 0.2, выход 20.
На потолке все вызовы модели пропускаются и работают шаблоны; модель не понижаем.
"""
from __future__ import annotations

from .clock import Clock
from .db import Database

PRICE_IN, PRICE_CACHE_WRITE, PRICE_CACHE_READ, PRICE_OUT = 4.0, 5.0, 0.2, 20.0
CHAT_SHARE = 0.2   # доля суточного потолка, которую может потратить один чат
CHAT_KINDS = ("qa", "digest")  # вопросы и дайджесты идут из отдельного пула: разборы падений они не вытесняют
CHAT_KINDS_SHARE = 0.4


class Budget:
    def __init__(self, db: Database, clock: Clock, daily_usd: float):
        self.db, self.clock, self.daily_usd = db, clock, daily_usd

    def _day(self) -> str:
        return self.clock.now().date().isoformat()

    def spent_today(self) -> float:
        row = self.db.one("SELECT COALESCE(SUM(usd), 0) AS usd FROM llm_usage WHERE day = ?", self._day())
        return float(row["usd"])

    def exhausted(self, kind: str | None = None, chat_id: int | None = None) -> bool:
        """Общий потолок; для вопросов и дайджестов ещё их пул, для чата ещё его доля."""
        if self.spent_today() >= self.daily_usd:
            return True
        if kind in CHAT_KINDS:
            marks = ", ".join("?" * len(CHAT_KINDS))
            row = self.db.one(f"SELECT COALESCE(SUM(usd), 0) AS usd FROM llm_usage WHERE day = ? AND kind IN ({marks})",
                              self._day(), *CHAT_KINDS)
            if row["usd"] >= self.daily_usd * CHAT_KINDS_SHARE:
                return True
        if chat_id is not None:
            row = self.db.one("SELECT usd FROM llm_chat_usage WHERE day = ? AND chat_id = ?", self._day(), chat_id)
            return row is not None and row["usd"] >= self.daily_usd * CHAT_SHARE
        return False

    def record(self, kind: str, usage, chat_id: int | None = None) -> None:
        """usage — поле usage ответа Anthropic."""
        fresh = usage.input_tokens or 0
        write = getattr(usage, "cache_creation_input_tokens", None) or 0
        read = getattr(usage, "cache_read_input_tokens", None) or 0
        out = usage.output_tokens or 0
        usd = (fresh * PRICE_IN + write * PRICE_CACHE_WRITE + read * PRICE_CACHE_READ + out * PRICE_OUT) / 1e6
        self._store(kind, fresh + write + read, out, usd, chat_id)

    def record_cli(self, kind: str, usage: dict, usd: float, chat_id: int | None = None) -> None:
        """Ответ Claude Code CLI: токены и стоимость он считает сам. Потолок защищает лимиты подписки."""
        self._store(kind, usage["input"], usage["output"], usd, chat_id)

    def _store(self, kind: str, in_tok: int, out_tok: int, usd: float, chat_id: int | None) -> None:
        with self.db.tx() as c:
            c.execute(
                "INSERT INTO llm_usage (day, kind, in_tok, out_tok, usd) VALUES (?, ?, ?, ?, ?)"
                " ON CONFLICT (day, kind) DO UPDATE SET in_tok = in_tok + excluded.in_tok,"
                " out_tok = out_tok + excluded.out_tok, usd = usd + excluded.usd",
                (self._day(), kind, in_tok, out_tok, usd))
            if chat_id is not None:
                c.execute("INSERT INTO llm_chat_usage (day, chat_id, usd) VALUES (?, ?, ?)"
                          " ON CONFLICT (day, chat_id) DO UPDATE SET usd = usd + excluded.usd",
                          (self._day(), chat_id, usd))
