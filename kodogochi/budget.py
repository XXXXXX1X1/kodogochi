"""Дневной бюджет на Claude: учёт токенов по ответам и потолок в долларах.

Цены Opus 5.5 за миллион токенов: вход 4, запись в кэш 5, чтение из кэша 0.2, выход 20.
На потолке все вызовы модели пропускаются и работают шаблоны; модель не понижаем.
"""
from __future__ import annotations

from .clock import Clock
from .db import Database

PRICE_IN, PRICE_CACHE_WRITE, PRICE_CACHE_READ, PRICE_OUT = 4.0, 5.0, 0.2, 20.0


class Budget:
    def __init__(self, db: Database, clock: Clock, daily_usd: float):
        self.db, self.clock, self.daily_usd = db, clock, daily_usd

    def _day(self) -> str:
        return self.clock.now().date().isoformat()

    def spent_today(self) -> float:
        row = self.db.one("SELECT COALESCE(SUM(usd), 0) AS usd FROM llm_usage WHERE day = ?", self._day())
        return float(row["usd"])

    def exhausted(self) -> bool:
        return self.spent_today() >= self.daily_usd

    def record(self, kind: str, usage) -> None:
        """usage — поле usage ответа Anthropic."""
        fresh = usage.input_tokens or 0
        write = getattr(usage, "cache_creation_input_tokens", None) or 0
        read = getattr(usage, "cache_read_input_tokens", None) or 0
        out = usage.output_tokens or 0
        usd = (fresh * PRICE_IN + write * PRICE_CACHE_WRITE + read * PRICE_CACHE_READ + out * PRICE_OUT) / 1e6
        with self.db.tx() as c:
            c.execute(
                "INSERT INTO llm_usage (day, kind, in_tok, out_tok, usd) VALUES (?, ?, ?, ?, ?)"
                " ON CONFLICT (day, kind) DO UPDATE SET in_tok = in_tok + excluded.in_tok,"
                " out_tok = out_tok + excluded.out_tok, usd = usd + excluded.usd",
                (self._day(), kind, fresh + write + read, out, usd))
