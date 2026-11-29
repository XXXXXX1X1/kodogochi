import asyncio
import json
from datetime import timedelta
from pathlib import Path
from types import SimpleNamespace

import httpx
import pytest
from aiogram.exceptions import TelegramForbiddenError

from kodogochi import bot as B
from kodogochi import demo
from kodogochi.clock import iso
from kodogochi.ghapp import save_creds
from kodogochi.sim import BREAK_GAP, apply_edits, MAX_ACTIONS_PER_DAY, MAX_BREAKS_PER_DAY, Refused
from kodogochi.sim_scenarios import PERSONAS, load

from .conftest import ADMIN_KEY, PEM, make_chat, repo_info, sha
from .test_install import Msg

DEMO, REPO_ID, DEMO_INST, MAIN_INST = -5005, 88, 700, 901
LIB = load(Path(__file__).resolve().parent.parent / "config")
FIRST = LIB.scenarios[0]


class Rng:
    """random() по списку (дальше 0.99: ничего не выпадает), choice() всегда первый."""

    def __init__(self, *values):
        self.values = list(values)

    def random(self):
        return self.values.pop(0) if self.values else 0.99

    def choice(self, seq):
        return seq[0]


def seed(gh, scenario=FIRST):
    """Файлы демо-репозитория в состоянии «до поломки» для сценария."""
    gh.files = {("main", c.path): "# docs\n" for c in (*LIB.chores, *LIB.prs)}
    for e in scenario.edits:
        gh.files[("main", e.path)] = gh.files.get(("main", e.path), "") + e.find + "\n"
    for e in scenario.wrong_fix.edits if scenario.wrong_fix else ():
        key = ("main", e.path)  # неудачная попытка правит текст уже после поломки: её фрагмент должен быть в файле
        broken = apply_edits(gh.files[key], [x for x in scenario.edits if x.path == e.path])
        if e.find not in broken:  # достраиваем файл, склеивая фрагмент с концом уже написанного текста
            head = gh.files[key].rstrip("\n")
            overlap = next((k for k in range(min(len(e.find), len(head)), 0, -1) if head.endswith(e.find[:k])), 0)
            gh.files[key] = head + e.find[overlap:] + "\n"
    return dict(gh.files)


@pytest.fixture
def sim(ctx, gh):
    save_creds(ctx.settings.secrets_dir, "demo", {"id": 77, "slug": "kodogochi-demo-team", "pem": PEM,
                                                  "webhook_secret": "x"})
    ctx.load_apps()
    make_chat(ctx, chat_id=DEMO, installation_id=MAIN_INST, repo_id=REPO_ID, name="kodogochi-demo", demo=True)
    ctx.sim.start(DEMO, REPO_ID, DEMO_INST)
    ctx.sim.rng = Rng()
    seed(gh)
    return ctx.sim


def run(coro):
    return asyncio.run(coro)


def tick(ctx):
    return run(ctx.sim.tick(DEMO))


def manual(ctx, name):
    return run(ctx.sim.manual(DEMO, name))


def state(ctx):
    return ctx.sim.row(DEMO)


def age(ctx, **delta):
    ctx.clock.advance(**delta)


def break_main(ctx):
    manual(ctx, "break")
    ctx.clock.advance(minutes=1)


# ---------- библиотека ----------

def test_library_is_copied_and_uses_known_personas():
    assert len(LIB.scenarios) >= 25 and LIB.chores and LIB.prs
    assert all(s.author_break in PERSONAS and s.author_fix in PERSONAS and s.author_break != s.author_fix
               for s in LIB.scenarios)


def test_library_rejects_unknown_persona_and_same_author(tmp_path):
    (tmp_path / "sim").mkdir()
    base = {"id": "a", "title": "t", "kind": "test", "author_break": "Аня Смирнова", "author_fix": "Петя Волков",
            "message_break": "b", "message_fix": "f", "edits": [{"path": "p", "find": "1", "replace": "2"}]}
    (tmp_path / "sim" / "chores.json").write_text("[]")
    (tmp_path / "sim" / "prs.json").write_text("[]")
    for bad, text in (({"author_break": "Вася"}, "неизвестный персонаж"), ({"author_fix": "Аня Смирнова"}, "тот же")):
        (tmp_path / "sim" / "scenarios.json").write_text(json.dumps([{**base, **bad}]))
        with pytest.raises(ValueError, match=text):
            load(tmp_path)


# ---------- поломка и починка ----------

@pytest.mark.parametrize("index", range(len(LIB.scenarios)))
def test_every_scenario_breaks_and_fix_restores_the_files_exactly(ctx, gh, sim, index):
    scenario = LIB.scenarios[index]
    original = seed(gh, scenario)
    sim.update(DEMO, scenario_cursor=index)
    manual(ctx, "break")
    assert gh.files != original and state(ctx)["phase"] == "broken" and state(ctx)["scenario_id"] == scenario.id
    ctx.clock.advance(minutes=6)
    manual(ctx, "fix")
    assert gh.files == original and state(ctx)["phase"] == "green"
    break_commit, fix_commit = gh.writes[0], gh.writes[-1]
    for commit, who, message in ((break_commit, scenario.author_break, scenario.message_break),
                                 (fix_commit, scenario.author_fix, scenario.message_fix)):
        assert commit["branch"] == "main" and commit["message"] == message
        assert commit["author"] == commit["committer"] == {"name": who, "email": PERSONAS[who]}


def test_break_commit_has_persona_and_next_break_takes_next_scenario(ctx, gh, sim):
    manual(ctx, "break")
    assert state(ctx)["scenario_cursor"] == 1 and gh.writes[0]["author"]["email"].endswith("@demo.kodogochi")
    assert ("PUT", f"/repos/team/kodogochi-demo/contents/{FIRST.edits[0].path}") in gh.calls


def test_diverged_repository_is_an_error_not_a_blind_write(ctx, gh, sim):
    gh.files[("main", FIRST.edits[0].path)] = "совсем другой файл\n"
    with pytest.raises(Refused, match="не принял"):
        manual(ctx, "break")
    assert gh.writes == [] and state(ctx)["errors"] == 1 and state(ctx)["phase"] == "green"


# ---------- ручные /break и /fix ----------

def test_manual_state_gates_and_cooldown(ctx, gh, sim):
    with pytest.raises(Refused, match="Чинить нечего"):
        manual(ctx, "fix")
    manual(ctx, "break")
    with pytest.raises(Refused, match="уже сломана"):
        manual(ctx, "break")
    with pytest.raises(Refused, match="Подождите ещё 5 мин"):
        manual(ctx, "fix")
    ctx.clock.advance(minutes=4)
    with pytest.raises(Refused, match="Подождите ещё 1 мин"):
        manual(ctx, "fix")
    ctx.clock.advance(minutes=1)
    assert "коммит-починка" in manual(ctx, "fix")
    assert len(gh.writes) == 2  # отказы ничего не писали в репозиторий


def test_failed_github_commit_does_not_lock_the_buttons(ctx, gh, sim):
    gh.fail_paths["/repos/team/kodogochi-demo/contents"] = 500
    with pytest.raises(Refused, match="не принял"):
        manual(ctx, "break")
    assert state(ctx)["last_cmd_at"] is None
    gh.fail_paths.clear()
    assert "Сборка покраснеет" in manual(ctx, "break")  # сразу, без пятиминутной паузы


def test_cooldown_message_explains_the_pause(ctx, gh, sim):
    manual(ctx, "break")
    with pytest.raises(Refused, match="Кнопки отдыхают.*пауза 5 минут"):
        manual(ctx, "fix")


def test_manual_break_respects_daily_limit(ctx, gh, sim):
    sim._rolled(sim.row(DEMO), ctx.clock.now())  # день открыт: счётчики не обнулятся при проверке
    sim.update(DEMO, breaks=MAX_BREAKS_PER_DAY)
    with pytest.raises(Refused, match="лимит поломок"):
        manual(ctx, "break")
    assert gh.writes == []


def test_refused_attempt_does_not_start_cooldown(ctx, sim):
    with pytest.raises(Refused):
        manual(ctx, "fix")
    assert "Сборка покраснеет" in manual(ctx, "break")


def test_manual_in_a_chat_without_simulator(ctx, sim):
    with pytest.raises(Refused, match="только в демо-чате"):
        run(ctx.sim.manual(-1001, "break"))


def test_off_and_paused_block_everything(ctx, gh, sim):
    sim.set_enabled(DEMO, False)
    with pytest.raises(Refused, match="выключен"):
        manual(ctx, "break")
    assert tick(ctx) is None and gh.writes == []
    sim.set_enabled(DEMO, True)
    sim.update(DEMO, paused=1)
    with pytest.raises(Refused, match="на паузе"):
        manual(ctx, "break")
    sim.set_enabled(DEMO, True)  # /sim on снимает и паузу
    assert state(ctx)["paused"] == 0 and state(ctx)["errors"] == 0


# ---------- тик: машина состояний ----------

def test_green_tick_breaks_only_with_probability_and_after_gap(ctx, gh, sim):
    sim.rng = Rng(0.9)  # не выпало
    assert tick(ctx) is None and gh.writes == []
    sim.rng = Rng(0.1)
    assert tick(ctx) == "break" and state(ctx)["phase"] == "broken" and state(ctx)["breaks"] == 1
    assert len(gh.writes) == 1


def test_no_new_break_within_half_an_hour_of_the_last_one(ctx, gh, sim):
    sim.update(DEMO, last_break_at=iso(ctx.clock.now() - timedelta(minutes=29)))
    sim.rng = Rng()  # разыгрывать поломку рано: первая же выпавшая монета ушла бы на безобидную правку
    assert tick(ctx) is None and gh.writes == []
    ctx.clock.advance(minutes=2)
    sim.rng = Rng(0.0)
    assert tick(ctx) == "break"


def test_denser_feed_constants():
    assert BREAK_GAP == timedelta(minutes=30) and MAX_BREAKS_PER_DAY == 40
    assert MAX_ACTIONS_PER_DAY >= 2 * MAX_BREAKS_PER_DAY  # каждая поломка требует и починки


def test_break_limit_per_day(ctx, gh, sim):
    sim.update(DEMO, day="2026-11-23", breaks=MAX_BREAKS_PER_DAY)
    sim.rng = Rng()
    assert tick(ctx) is None and gh.writes == []
    ctx.clock.advance(days=1)  # новые местные сутки обнуляют счётчики
    sim.rng = Rng(0.0)
    assert tick(ctx) == "break" and state(ctx)["breaks"] == 1


def test_broken_main_is_fixed_by_the_other_persona_after_10_minutes(ctx, gh, sim):
    break_main(ctx)
    ctx.clock.advance(minutes=8)  # 9 минут красного
    sim.rng = Rng(0.0)
    assert tick(ctx) is None
    ctx.clock.advance(minutes=2)
    sim.rng = Rng(0.9)  # вероятность чинить не выпала
    assert tick(ctx) is None and state(ctx)["phase"] == "broken"
    sim.rng = Rng(0.1)
    assert tick(ctx) == "fix" and state(ctx)["phase"] == "green"
    assert gh.writes[-1]["author"]["name"] == FIRST.author_fix != gh.writes[0]["author"]["name"]


def test_watchdog_fixes_after_30_minutes_whatever_the_dice_say(ctx, gh, sim):
    break_main(ctx)
    ctx.clock.advance(minutes=30)
    sim.rng = Rng(0.99)
    assert tick(ctx) == "fix"


def test_pr_opens_every_sixth_tick_and_is_merged_after_review_wait_and_lag(ctx, gh, sim):
    for _ in range(5):
        assert tick(ctx) is None
        assert state(ctx)["pr_number"] is None
    assert tick(ctx) == "open_pr"
    row = state(ctx)
    spec = LIB.prs[0]
    assert row["pr_number"] == 101 and row["pr_branch"].startswith(spec.branch + "-")
    opened = gh.opened[0]
    assert opened["head"] == row["pr_branch"] and opened["base"] == "main"
    assert "вымышленный персонаж" in opened["body"] and spec.author in opened["body"]
    assert gh.writes[-1]["branch"] == row["pr_branch"]  # правка ушла в ветку PR, не в main
    assert ctx.db.one("SELECT name FROM sim_branch")["name"] == row["pr_branch"]
    ctx.clock.advance(minutes=79)
    assert tick(ctx) is None and gh.merged == []
    ctx.clock.advance(minutes=1)  # review_wait демо-профиля 1 час + 20 минут, чтобы питомец успел загрустить
    assert tick(ctx) == "merge" and gh.merged == [101] and state(ctx)["pr_number"] is None


def test_chore_never_touches_the_file_of_the_open_pr(ctx, gh, sim):
    sim.update(DEMO, pr_number=101, pr_branch="x", pr_path=LIB.chores[0].path, pr_opened_at=iso(ctx.clock.now()))
    sim.rng = Rng(0.99, 0.1)
    assert tick(ctx) == "chore"
    assert gh.writes[-1]["path"] != LIB.chores[0].path and gh.writes[-1]["branch"] == "main"


def test_chore_commit_appends_text_with_persona(ctx, gh, sim):
    sim.rng = Rng(0.99, 0.1)
    assert tick(ctx) == "chore"
    chore = LIB.chores[0]
    assert gh.files[("main", chore.path)] == "# docs\n" + chore.append
    assert gh.writes[-1]["author"]["name"] == chore.author


def test_unmergeable_pr_is_forgotten_and_counted(ctx, gh, sim):
    sim.update(DEMO, pr_number=101, pr_branch="x", pr_path="docs/FAQ.md",
               pr_opened_at=iso(ctx.clock.now() - timedelta(hours=2)))
    gh.merge_status = 405
    assert tick(ctx) is None
    assert state(ctx)["pr_number"] is None and state(ctx)["errors"] == 1


def test_open_pr_branch_name_collision_is_an_error(ctx, gh, sim):
    sim.update(DEMO, ticks_since_pr=6)
    gh.refs[f"{LIB.prs[0].branch}-{ctx.clock.now():%m%d-%H%M}"] = sha(9)
    assert tick(ctx) is None and state(ctx)["errors"] == 1 and gh.opened == []


# ---------- предохранители ----------

def test_three_errors_in_a_row_pause_the_simulator_and_tell_the_owner(ctx, gh, sim):
    gh.fail_paths["/repos/team/kodogochi-demo/contents"] = 500
    for n in (1, 2):
        sim.rng = Rng(0.0)
        tick(ctx)
        assert state(ctx)["errors"] == n and not state(ctx)["paused"]
    sim.rng = Rng(0.0)
    tick(ctx)
    assert state(ctx)["paused"] == 1
    assert [chat for chat, text in ctx.bot.messages] == [7] and "на паузу" in ctx.bot.messages[0][1]
    gh.writes.clear()
    sim.rng = Rng(0.0)
    assert tick(ctx) is None and gh.writes == []  # на паузе тик ничего не делает


def test_owner_notice_falls_back_to_the_chat(ctx, gh, sim):
    gh.fail_paths["/repos/team/kodogochi-demo/contents"] = 500
    sim.update(DEMO, errors=2)
    ctx.bot.fail["send_message"] = TelegramForbiddenError(None, "blocked")
    sim.rng = Rng(0.0)
    tick(ctx)
    assert [chat for chat, _ in ctx.bot.messages] == [DEMO]


def test_success_resets_the_error_streak(ctx, gh, sim):
    sim.update(DEMO, errors=2)
    sim.rng = Rng(0.0)
    assert tick(ctx) == "break" and state(ctx)["errors"] == 0


def test_daily_action_limit(ctx, gh, sim):
    sim.update(DEMO, day="2026-11-23", actions=MAX_ACTIONS_PER_DAY)
    sim.rng = Rng(0.0)
    assert tick(ctx) is None and gh.writes == []
    with pytest.raises(Refused, match="лимит"):
        manual(ctx, "break")
    ctx.clock.advance(days=1)
    sim.rng = Rng(0.0)
    assert tick(ctx) == "break"


def test_low_rate_limit_holds_the_simulator(ctx, gh, sim):
    gh.rate_header = "150"
    sim.rng = Rng(0.0, 0.0)
    assert tick(ctx) == "break"  # действие уже сделано, дальше ждём
    assert state(ctx)["hold_until"] is not None
    gh.writes.clear()
    ctx.clock.advance(minutes=14)
    assert tick(ctx) is None and gh.writes == []
    with pytest.raises(Refused, match="подождать"):
        manual(ctx, "fix")
    gh.rate_header = None
    ctx.clock.advance(minutes=2)
    sim.rng = Rng(0.0)
    assert tick(ctx) == "fix"  # красный больше 15 минут, вероятность выпала


def test_rate_limited_response_is_not_an_error_and_holds(ctx, gh, sim):
    gh.fail_paths["/repos/team/kodogochi-demo/contents"] = 429
    sim.rng = Rng(0.0)
    assert tick(ctx) is None
    row = state(ctx)
    assert row["errors"] == 0 and row["hold_until"] is not None


def test_stale_branches_are_deleted_but_not_the_open_pr(ctx, gh, sim):
    old = iso(ctx.clock.now() - timedelta(days=1, minutes=1))
    with ctx.db.tx() as c:
        c.executemany("INSERT INTO sim_branch (chat_id, name, created_at) VALUES (?, ?, ?)",
                      [(DEMO, "docs/old", old), (DEMO, "docs/open", old), (DEMO, "docs/new", iso(ctx.clock.now()))])
    gh.refs["docs/old"] = sha(2)
    sim.update(DEMO, pr_number=101, pr_branch="docs/open", pr_path="docs/FAQ.md", pr_opened_at=iso(ctx.clock.now()))
    tick(ctx)
    assert gh.deleted == ["docs/old"]
    tick(ctx)  # одна ветка за тик, и больше удалять нечего
    assert gh.deleted == ["docs/old"]
    assert {r["name"] for r in ctx.db.all("SELECT name FROM sim_branch")} == {"docs/open", "docs/new"}


def test_branch_already_gone_is_forgotten(ctx, gh, sim):
    with ctx.db.tx() as c:
        c.execute("INSERT INTO sim_branch (chat_id, name, created_at) VALUES (?, 'docs/gone', ?)",
                  (DEMO, iso(ctx.clock.now() - timedelta(days=2))))
    tick(ctx)
    assert gh.deleted == ["docs/gone"] and ctx.db.all("SELECT * FROM sim_branch") == []


def test_branch_delete_failure_is_kept_for_next_time_and_not_an_error(ctx, gh, sim):
    with ctx.db.tx() as c:
        c.execute("INSERT INTO sim_branch (chat_id, name, created_at) VALUES (?, 'docs/x', ?)",
                  (DEMO, iso(ctx.clock.now() - timedelta(days=2))))
    gh.fail_paths["/repos/team/kodogochi-demo/git/refs"] = 500
    tick(ctx)
    assert len(ctx.db.all("SELECT * FROM sim_branch")) == 1 and state(ctx)["errors"] == 0


def test_network_failure_counts_as_error(ctx, gh, sim):
    ctx.api.http._transport = httpx.MockTransport(lambda request: (_ for _ in ()).throw(httpx.ConnectError("down")))
    sim.rng = Rng(0.0)
    assert tick(ctx) is None and state(ctx)["errors"] == 1


# ---------- /demo ----------

def demo_world(gh, main_repos=None):
    info = repo_info(REPO_ID, "team", "kodogochi-demo")
    gh.add_installation(DEMO_INST, created_at="2026-11-01T00:00:00Z", repos=[info])
    gh.app_installations = [{"id": DEMO_INST}]
    gh.add_installation(MAIN_INST + 1, created_at="2026-11-23T02:55:00Z",
                        repos=main_repos if main_repos is not None else [info])
    gh.repo_installation["team/kodogochi-demo"] = MAIN_INST + 1
    return info


NEW = -6006


def do_demo(ctx, code=None, chat_id=NEW, user_id=7):
    msg = Msg(ctx, chat_id, user_id)
    asyncio.run(B.group_demo(msg, SimpleNamespace(args=code if code is not None else demo.demo_code(ctx)), ctx))
    return msg.replies[0][0]


@pytest.fixture
def fresh(ctx, gh):
    save_creds(ctx.settings.secrets_dir, "demo", {"id": 77, "slug": "kodogochi-demo-team", "pem": PEM,
                                                  "webhook_secret": "x"})
    ctx.load_apps()
    ctx.sim.rng = Rng()
    return demo_world(gh)


def test_demo_command_turns_a_group_into_the_demo_chat(ctx, gh, fresh):
    code = demo.demo_code(ctx)
    reply = do_demo(ctx)
    assert reply.startswith("Готово") and "закреплено" in reply
    chat = ctx.db.one("SELECT demo, llm_mode FROM chat WHERE chat_id = ?", NEW)
    assert chat["demo"] == 1 and chat["llm_mode"] == "full"
    assert ctx.db.one("SELECT chat_id FROM repo WHERE github_repo_id = ?", REPO_ID)["chat_id"] == NEW
    sim = ctx.sim.row(NEW)
    assert sim["enabled"] == 1 and sim["phase"] == "green" and sim["installation_id"] == DEMO_INST
    (message_id, post), = ctx.bot.posted.items()
    assert ctx.bot.pinned == [(NEW, message_id)] and post["avatar"] == "happy"
    assert len(post["caption"]) <= 1024 and "вымышлены" in post["caption"] and "/break" in post["caption"]
    rows = post["markup"].inline_keyboard
    assert [b.callback_data for b in rows[0]] == ["sim:break", "sim:fix"]
    assert rows[1][0].url.startswith("https://pet.test/p/") and rows[1][1].url == "https://github.com/team/kodogochi-demo"
    assert ctx.db.meta("demo_code") is None and demo.demo_code(ctx) != code  # код одноразовый


def test_demo_rejects_wrong_code_and_limits_guesses(ctx, gh, fresh):
    for _ in range(5):
        assert "Код не подошёл" in do_demo(ctx, "nope")
    assert "Слишком много" in do_demo(ctx, "nope")
    assert "Слишком много" in do_demo(ctx)  # и верный код в блокировке не проходит
    assert ctx.db.one("SELECT 1 FROM chat WHERE chat_id = ?", NEW) is None  # чат из-за чужих кодов не заводится


def test_demo_needs_group_admin(ctx, gh, fresh):
    assert "администратор" in do_demo(ctx, user_id=99)
    assert ctx.db.one("SELECT 1 FROM sim_state") is None


def test_demo_needs_both_apps(ctx, gh, fresh):
    ctx.apps.pop("demo")
    code = demo.demo_code(ctx)
    assert "оба приложения" in do_demo(ctx, code)


def test_demo_explains_when_main_app_is_not_installed_on_the_demo_repo(ctx, gh, fresh):
    gh.repo_installation.clear()
    reply = do_demo(ctx)
    assert "https://github.com/apps/kodogochi/installations/new" in reply and ctx.sim.row(NEW) is None


def test_demo_refuses_an_installation_with_other_repositories(ctx, gh, fresh):
    gh.repos[MAIN_INST + 1] = [fresh, repo_info(5, "team", "private-stuff")]
    assert "один" in do_demo(ctx) and ctx.db.one("SELECT 1 FROM repo WHERE github_repo_id = 5") is None


def test_demo_refuses_a_chat_that_already_follows_other_repos(ctx, gh, fresh):
    reply = do_demo(ctx, chat_id=-1001)  # обычный чат из фикстуры ctx со своим репозиторием
    assert "чистая группа" in reply


def test_demo_refuses_installation_of_another_chat(ctx, gh, fresh):
    make_chat(ctx, chat_id=-7007, installation_id=MAIN_INST + 1, repo_id=999, name="other")
    assert "другому чату" in do_demo(ctx)


def test_demo_reports_when_pin_is_not_allowed(ctx, gh, fresh):
    ctx.bot.fail["pin_chat_message"] = TelegramForbiddenError(None, "no rights")
    reply = do_demo(ctx)
    assert "право закреплять" in reply and ctx.sim.row(NEW) is not None


def test_demo_when_demo_app_is_not_installed(ctx, gh, fresh):
    gh.app_installations = []
    assert "не установлено" in do_demo(ctx)


def test_admin_page_shows_the_demo_code(client, ctx, gh, fresh):
    code = demo.demo_code(ctx)
    client.post("/admin/login", data={"key": ADMIN_KEY})
    assert f"/demo {code}" in client.get("/admin").text
    ctx.apps.pop("demo")
    assert "/demo " not in client.get("/admin").text


# ---------- кнопки, /sim, тишина ----------

class Cb:
    def __init__(self, ctx, data, chat_id=DEMO):
        self.data, self.message = data, SimpleNamespace(chat=SimpleNamespace(id=chat_id))
        self.answers = []

    async def answer(self, text=None, show_alert=False):
        self.answers.append((text, show_alert))


def test_buttons_run_the_same_rules_as_commands(ctx, gh, sim):
    cb = Cb(ctx, "sim:break")
    run(B.sim_button(cb, ctx))
    assert "Сборка покраснеет" in cb.answers[0][0] and cb.answers[0][1] is False and state(ctx)["phase"] == "broken"
    again = Cb(ctx, "sim:fix")
    run(B.sim_button(again, ctx))
    assert "Подождите" in again.answers[0][0] and again.answers[0][1] is True  # пауза общая для кнопок и команд
    assert len(gh.writes) == 1


def test_break_and_fix_commands_reply_in_chat(ctx, gh, sim):
    msg = Msg(ctx, DEMO)
    run(B.group_break(msg, ctx))
    assert "Сборка покраснеет" in msg.replies[0][0]
    other = Msg(ctx, -1001)
    run(B.group_fix(other, ctx))
    assert "только в демо-чате" in other.replies[0][0]


def test_sim_command_toggles_for_admins_only(ctx, gh, sim):
    def sim_cmd(arg, user=7):
        msg = Msg(ctx, DEMO, user)
        run(B.group_sim(msg, SimpleNamespace(args=arg), ctx))
        return msg.replies[0][0]

    assert "включён" in sim_cmd("")
    assert "выключен" in sim_cmd("off") and state(ctx)["enabled"] == 0
    assert "администратор" in sim_cmd("on", user=99) and state(ctx)["enabled"] == 0
    assert "включён" in sim_cmd("on") and state(ctx)["enabled"] == 1
    other = Msg(ctx, -1001)
    run(B.group_sim(other, SimpleNamespace(args="on"), ctx))
    assert "Это не демо-чат" in other.replies[0][0]


def quiet_nudges(ctx):
    return [p for p in ctx.bot.posted.values() if p["avatar"] == "sad"]


def test_quiet_chat_gets_one_template_line_per_hour(ctx, gh, sim):
    ctx.clock.advance(minutes=59)
    assert run(demo.nudge_if_quiet(ctx, DEMO)) is False
    ctx.clock.advance(minutes=1)
    assert run(demo.nudge_if_quiet(ctx, DEMO)) is True
    (post,) = quiet_nudges(ctx)
    assert "Тишина" in post["caption"] and "/break" in post["caption"]
    assert [b.callback_data for b in post["markup"].inline_keyboard[0]] == ["sim:break", "sim:fix"]
    ctx.clock.advance(minutes=30)
    assert run(demo.nudge_if_quiet(ctx, DEMO)) is False  # реплика сама тоже «событие»
    ctx.clock.advance(minutes=30)
    assert run(demo.nudge_if_quiet(ctx, DEMO)) is True


def test_incident_message_counts_as_something_happening(ctx, gh, sim):
    ctx.clock.advance(minutes=50)
    with ctx.db.tx() as c:
        c.execute("INSERT INTO incident (chat_id, repo_id, workflow_id, workflow_name, branch, status, opened_at,"
                  " run_id, run_number, run_attempt, head_sha) VALUES (?, ?, 1, 'CI', 'main', 'open', ?, 1, 1, 1, ?)",
                  (DEMO, REPO_ID, iso(ctx.clock.now()), sha(1)))
    ctx.clock.advance(minutes=30)
    assert run(demo.nudge_if_quiet(ctx, DEMO)) is False
    ctx.clock.advance(minutes=30)
    assert run(demo.nudge_if_quiet(ctx, DEMO)) is True


def test_run_tick_drives_simulator_nudge_and_healthz(client, ctx, gh, sim):
    assert client.get("/healthz").json()["last_sim_tick_at"] is None
    ctx.clock.advance(minutes=61)
    sim.rng = Rng(0.0, 0.0)
    run(demo.run_tick(ctx))
    assert state(ctx)["phase"] == "broken" and len(quiet_nudges(ctx)) == 1
    assert client.get("/healthz").json()["last_sim_tick_at"] == iso(ctx.clock.now())
    sim.set_enabled(DEMO, False)
    ctx.clock.advance(minutes=61)
    run(demo.run_tick(ctx))
    assert len(quiet_nudges(ctx)) == 1  # выключенный симулятор молчит


def test_forgotten_break_waits_45_minutes_and_persists(ctx, gh, sim):
    sim.rng = Rng(0.0, 0.9)  # поломка выпала, сюжет «забыли» выпал
    assert tick(ctx) == "break" and state(ctx)["forgotten"] == 1
    ctx.clock.advance(minutes=44)
    sim.rng = Rng(0.0)  # даже удачный бросок чинить не заставляет
    assert tick(ctx) is None and state(ctx)["phase"] == "broken"
    ctx.clock.advance(minutes=1)
    assert tick(ctx) == "fix" and state(ctx)["phase"] == "green" and state(ctx)["forgotten"] == 0


def test_ordinary_break_is_not_forgotten(ctx, gh, sim):
    sim.rng = Rng(0.0, 0.1)
    assert tick(ctx) == "break" and state(ctx)["forgotten"] == 0
    ctx.clock.advance(minutes=30)
    assert tick(ctx) == "fix"


def test_manual_break_is_never_forgotten(ctx, gh, sim):
    sim.rng = Rng(0.0)
    manual(ctx, "break")
    assert state(ctx)["forgotten"] == 0


def test_quiet_nudge_does_not_fire_over_a_forgotten_break(ctx, gh, sim):
    sim.update(DEMO, phase="broken", forgotten=1)
    ctx.clock.advance(minutes=61)
    assert run(demo.nudge_if_quiet(ctx, DEMO)) is False and quiet_nudges(ctx) == []


def test_forgotten_column_is_added_to_an_old_database(tmp_path):
    import sqlite3
    from kodogochi.db import Database
    path = tmp_path / "old.db"
    Database(path).close()
    raw = sqlite3.connect(path)
    raw.execute("ALTER TABLE sim_state DROP COLUMN forgotten")
    raw.commit(), raw.close()
    db = Database(path)
    assert "forgotten" in {r["name"] for r in db.conn.execute("PRAGMA table_info(sim_state)")}


def test_demo_command_breaks_the_build_right_away(ctx, gh, fresh):
    seed(gh)
    reply = do_demo(ctx)
    assert "Первую поломку уже закоммитил" in reply
    assert ctx.sim.row(NEW)["phase"] == "broken" and gh.writes
