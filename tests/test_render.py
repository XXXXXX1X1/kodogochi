import pytest
from aiogram.exceptions import TelegramForbiddenError, TelegramRetryAfter
from aiogram.methods import SendPhoto

from kodogochi import art
from kodogochi import render as R

from .conftest import CHAT, sha
from .support import GOOD


def ref(n=2, author="alice", subject="refactor: вынес расчёт цены"):
    return R.Ref(sha(n), author, subject, f"https://github.com/team/project/commit/{sha(n)}")


def view(**kw):
    base = dict(id=1, pet="Бублик", health=80, dead=False, repo="team/project", workflow="CI", branch="main",
                attempts=1, job="test", step="Run tests", analysis=dict(GOOD), culprit=ref(), has_log=True,
                diff_url=ref().url, location="tests/test_pricing.py:18")
    base.update(kw)
    return R.View(**base)


def test_open_caption_reads_like_an_explanation():
    text = R.open_card(view()).caption
    lines = text.split("\n")
    assert lines[0] == "🤒 <b>Бублик заболел</b> · здоровье 80/100"
    assert lines[1] == "<i>team/project · CI · main</i>"
    assert "<b>Тест test_total_with_discount получает 100 вместо 90</b>" in text
    assert "Почему: " in text and "Причина в коммите" in text and "Что делать: " in text
    assert "Проверить: <code>pytest tests/test_pricing.py</code>" in text and "Уверенность: высокая" in text


def test_repeated_failure_header_shows_how_long_it_is_red():
    header = R.open_card(view(attempts=4, minutes=185, health=55)).caption.split("\n")[0]
    assert header == "🤒 <b>Бублик всё ещё болеет</b> · красная уже 3 ч 5 мин · попытка 4 · здоровье 55/100"
    dead = R.open_card(view(attempts=2, minutes=60, dead=True, health=0)).caption.split("\n")[0]
    assert "не с нами" in dead and "красная уже 1 ч" in dead


def test_first_message_does_not_mix_pet_and_first_person():
    assert "смотрю" not in R.thinking("Бублик") and "Бублик заболел" in R.thinking("Бублик")


def test_low_confidence_is_said_plainly():
    text = R.open_card(view(analysis={**GOOD, "confidence": "low"})).caption
    assert "Возможно, причина в коммите" in text and "Уверенность: низкая, это догадка" in text


def test_no_culprit_among_recent_commits_is_stated():
    text = R.open_card(view(culprit=None, recent=[ref()], analysis={**GOOD, "culprit_sha": None})).caption
    assert "Среди последних коммитов причины нет" in text


def test_flaky_hint_and_status_lines():
    text = R.open_card(view(analysis={**GOOD, "flaky_suspected": True}, fixing_by="Саша", flaky_marked=True)).caption
    assert "перезапустите сборку" in text and "🔧 Чинит: Саша" in text and "Отмечено как флак" in text


def test_html_in_every_dynamic_field_is_escaped():
    evil = "<script>&\"'"
    a = {**GOOD, "headline": "заголовок <b>", "what_broke": "a & b", "evidence": evil, "verify": "pytest <x>",
         "where": "a.py:1"}
    text = R.open_card(view(analysis=a, step=evil, pet="<i>Бублик</i>", workflow=evil,
                            culprit=ref(subject=evil, author=R.E(evil)))).caption
    assert "<script>" not in text and "&lt;script&gt;" in text and "<i>Бублик</i>" not in text


def test_caption_always_fits_telegram_limit():
    long = "очень длинное предложение про сломанный расчёт " * 8
    a = {**GOOD, "headline": long[:80], "what_broke": long[:300], "why": long[:300], "culprit_reason": long[:250],
         "evidence": "x" * 300, "fix": long[:300], "verify": "pytest " + "t" * 100}
    for n in (1, 3, 20):
        card = R.open_card(view(analysis=a, attempts=n, fixing_by="Саша" * 8, flaky_marked=True,
                                recent=[ref(i) for i in range(3)], log_available=False))
        assert len(card.caption) <= R.CAPTION_LIMIT
    nasty = {**a, "headline": "<" * 80, "what_broke": "&" * 300, "why": "<" * 300, "fix": "&" * 300, "evidence": "<" * 90}
    assert len(R.open_card(view(analysis=nasty)).caption) <= R.CAPTION_LIMIT


def test_template_card_names_the_reason_and_facts():
    card = R.open_card(view(analysis=None, note="private", error_line="assert 100 == 90", recent=[ref(2), ref(3)]))
    assert "Разбор без ИИ: код приватного репозитория не уходит в Claude" in card.caption
    assert "Первая ошибка в логе: <code>assert 100 == 90</code>" in card.caption and "Последние коммиты" in card.caption
    assert card.avatar == "worried"


def test_avatar_follows_state():
    assert R.open_card(view()).avatar == "sick"
    assert R.open_card(view(health=40)).avatar == "very_sick"
    assert R.open_card(view(attempts=3)).avatar == "very_sick"
    assert R.open_card(view(dead=True)).avatar == "dead"
    assert R.open_card(view(analysis={**GOOD, "confidence": "low"})).avatar == "worried"
    assert art.avatar_for_view("sick", 100) == "sick" and art.avatar_for_view("ok", 100) == "happy"
    assert all(name in art.AVATARS for name in ("thinking", "proud", "revived", "panic", "sleeping", "sad"))


def test_keyboard_variants():
    rows = R.keyboard(view()).inline_keyboard
    assert [b.callback_data or b.url for b in rows[0]] == ["inc:log:1", ref().url]
    assert [b.callback_data for b in rows[1]] == ["inc:fix:1", "inc:flaky:1"]
    no_log = R.keyboard(view(has_log=False, run_url="https://github.com/run/1", diff_url=None)).inline_keyboard
    assert no_log[0][0].text == "Открыть прогон" and len(no_log[0]) == 1
    assert R.keyboard(view(has_log=False, diff_url=None)).inline_keyboard[0][0].callback_data == "inc:fix:1"
    assert R.keyboard(view(flaky_marked=True)).inline_keyboard[1][1].text == "Не флак"


def test_resolved_card_variants():
    done = R.resolved_card(view(fix=ref(3, "bob", "fix: вернул скидку"), minutes=34)).caption
    assert "Бублик выздоровел" in done and "Починил bob коммитом" in done and "Причиной был" in done
    assert done.endswith("Простой: 34 мин.")
    assert "воскрес" in R.resolved_card(view(revived=True, fix=ref(3))).caption
    flaky = R.resolved_card(view(rerun=True, rerun_attempt=2, minutes=5))
    assert "перезапуск помог, похоже на флак" in flaky.caption and "Падало: Тест" in flaky.caption
    assert flaky.markup is None
    same = R.resolved_card(view(fix=ref(2), culprit=ref(2)))
    assert "Причиной был" not in same.caption


@pytest.mark.parametrize("minutes,text", [(0, "меньше минуты"), (34, "34 мин"), (60, "1 ч"), (95, "1 ч 35 мин"),
                                          (24 * 60, "1 д"), (50 * 60, "2 д 2 ч")])
def test_duration(minutes, text):
    assert R.duration(minutes) == text


def test_log_message_escapes_and_fits():
    msg = R.log_message("line <1> & co\n" * 1000, "https://github.com/run/1")
    assert msg.startswith("<pre>") and "&lt;1&gt;" in msg and "Прогон на GitHub" in msg
    assert len(msg[:msg.index("</pre>")]) <= R.LOG_LIMIT + 10
    assert R.log_message("коротко", None) == "<pre>коротко</pre>"


def test_changed_reply_marks_commit_message_source():
    assert R.changed_reply("Починили", False) == "Что изменилось: Починили"
    assert R.changed_reply("fix <x>", True) == "Что изменилось: fix &lt;x&gt; (по сообщению коммита)"


# ---------- отправка фото ----------

def test_cached_file_id_rejected_by_telegram_reuploads(ctx):
    import asyncio
    from aiogram.exceptions import TelegramBadRequest
    ctx.db.set_meta("file_id:sick", "stale")
    calls = []

    class Bot:
        async def send_photo(self, chat_id, photo, **kw):
            calls.append(photo)
            if isinstance(photo, str):
                raise TelegramBadRequest(method=None, message="wrong file identifier")
            from types import SimpleNamespace
            return SimpleNamespace(message_id=5, photo=[SimpleNamespace(file_id="fresh")])

    mid, photo = asyncio.run(ctx.avatars.send(Bot(), CHAT, "sick", "caption"))
    assert (mid, photo) == (5, True) and isinstance(calls[0], str) and not isinstance(calls[1], str)
    assert ctx.db.meta("file_id:sick") == "fresh"


def test_unknown_avatar_name_is_text_only(ctx):
    assert ctx.avatars.path("../../etc/passwd") is None and ctx.avatars.path("nonexistent") is None
    assert all(ctx.avatars.path(name) for name in art.AVATARS)  # все 11 картинок на месте


# ---------- ошибки Telegram в инцидентах ----------

def test_retry_after_waits_then_repeats_and_forbidden_blocks_chat(ctx):
    import asyncio
    svc, slept, attempts = ctx.incidents, [], []

    async def op():
        attempts.append(1)
        if len(attempts) == 1:
            raise TelegramRetryAfter(SendPhoto(chat_id=1, photo="x"), "slow down", 7)
        return "sent"

    assert asyncio.run(svc._tg(CHAT, op)) == ("ok", "sent") and ctx.slept == [7]

    async def forbidden():
        raise TelegramForbiddenError(SendPhoto(chat_id=1, photo="x"), "kicked")

    assert asyncio.run(svc._tg(CHAT, forbidden)) == ("skip", None)
    assert ctx.db.one("SELECT delivery_blocked FROM chat")["delivery_blocked"] == 1


def test_short_outages_are_shown_in_minutes():
    assert (R.duration(40), R.duration(130), R.duration(3 * 1440)) == ("40 мин", "2 ч 10 мин", "3 д")
