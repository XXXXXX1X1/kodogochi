"""Сюжеты поломок демо-симулятора: неудачная починка, откат, поломка через PR, забытая поломка."""
import logging
import random
import sqlite3
from datetime import timedelta
from pathlib import Path

import pytest

from kodogochi.clock import iso
from kodogochi.db import Database
from kodogochi.sim import ARC_WEIGHTS, Refused, Sim
from kodogochi.sim_scenarios import PERSONAS, load

from .test_sim import DEMO, LIB, Rng, manual, run, seed, sim, state, tick  # noqa: F401  (sim - фикстура)

PLAIN, WRONG, REVERT, PR, FORGOTTEN = 0.1, 0.4, 0.6, 0.7, 0.9  # середины долей весов 35/20/10/20/15
WRONG_FIXABLE = [i for i, s in enumerate(LIB.scenarios) if s.wrong_fix]
DEMO_SIM_DIR = Path(__file__).resolve().parents[2] / "kodogochi-demo" / "sim"


def begin(ctx, gh, sim, roll, index):
    scenario = LIB.scenarios[index]
    original = seed(gh, scenario)
    sim.update(DEMO, scenario_cursor=index)
    sim.rng = Rng(0.0, roll)
    assert tick(ctx) in ("break", "open_break_pr")
    return scenario, original


# ---------- библиотека ----------

def test_library_has_arc_data():
    assert sum(bool(s.wrong_fix) for s in LIB.scenarios) >= 6
    assert sum(s.pr for s in LIB.scenarios) >= 8
    for s in LIB.scenarios:
        if s.wrong_fix:
            assert {s.author_break, s.author_fix, s.wrong_fix.author} <= set(PERSONAS)
            assert len({s.author_break, s.author_fix, s.wrong_fix.author}) == 3


@pytest.mark.skipif(not DEMO_SIM_DIR.exists(), reason="рядом нет репозитория kodogochi-demo")
def test_embedded_library_matches_the_demo_repository():
    config = Path(__file__).resolve().parent.parent / "config" / "sim"
    for name in ("scenarios.json", "chores.json", "prs.json"):
        assert (config / name).read_bytes() == (DEMO_SIM_DIR / name).read_bytes(), name
    assert [s.id for s in load(DEMO_SIM_DIR.parent).scenarios] == [s.id for s in LIB.scenarios]


def test_wrong_fix_by_the_breaker_or_the_fixer_is_rejected(tmp_path):
    import json
    (tmp_path / "sim").mkdir()
    (tmp_path / "sim" / "chores.json").write_text("[]")
    (tmp_path / "sim" / "prs.json").write_text("[]")
    base = {"id": "a", "title": "t", "kind": "test", "author_break": "Аня Смирнова", "author_fix": "Петя Волков",
            "message_break": "b", "message_fix": "f", "edits": [{"path": "p", "find": "1", "replace": "2"}]}
    for who in ("Аня Смирнова", "Петя Волков"):
        wrong = {"author": who, "message": "w", "edits": [{"path": "p", "find": "2", "replace": "3"}]}
        (tmp_path / "sim" / "scenarios.json").write_text(json.dumps([{**base, "wrong_fix": wrong}]))
        with pytest.raises(ValueError, match="третий персонаж"):
            load(tmp_path)


# ---------- веса сюжетов ----------

def test_seeded_rng_produces_every_arc_near_its_weight(ctx, gh, sim):
    sim.rng = random.Random(7)
    row = sim.row(DEMO)
    rolls = [sim._roll_arc(row) for _ in range(4000)]
    for arc, weight in ARC_WEIGHTS:
        share = rolls.count(arc) / len(rolls)
        assert abs(share - weight / 100) < 0.03, f"{arc}: {share:.3f}"


def test_pr_arc_is_not_rolled_while_the_pr_slot_is_busy(ctx, gh, sim):
    sim.update(DEMO, pr_number=101, pr_branch="docs/x", pr_path="docs/FAQ.md", pr_opened_at=iso(ctx.clock.now()))
    sim.rng = random.Random(3)
    assert "pr" not in {sim._roll_arc(sim.row(DEMO)) for _ in range(500)}


def test_break_never_overlaps_files_of_the_open_break_pr(ctx, gh, sim):
    target = next(i for i, s in enumerate(LIB.scenarios) if s.pr)
    sim.update(DEMO, scenario_cursor=target, pr_scenario_id=LIB.scenarios[target].id, pr_number=101)
    picked, index = sim._pick(sim.row(DEMO), "plain")
    assert index != target and not picked.paths & LIB.scenarios[target].paths


# ---------- plain и revert ----------

@pytest.mark.parametrize("index", range(len(LIB.scenarios)))
def test_plain_arc_each_scenario_is_fixed_by_its_fixer_with_its_message(ctx, gh, sim, index):
    scenario, original = begin(ctx, gh, sim, PLAIN, index)
    assert state(ctx)["arc"] == "plain" and gh.files != original
    ctx.clock.advance(minutes=30)
    assert tick(ctx) == "fix" and gh.files == original
    fix = gh.writes[-1]
    assert fix["message"] == scenario.message_fix and fix["author"]["name"] == scenario.author_fix


@pytest.mark.parametrize("index", range(len(LIB.scenarios)))
def test_revert_arc_message_is_revert_of_the_break_message(ctx, gh, sim, index):
    scenario, original = begin(ctx, gh, sim, REVERT, index)
    assert state(ctx)["arc"] == "revert"
    ctx.clock.advance(minutes=30)
    assert tick(ctx) == "fix" and gh.files == original
    fix = gh.writes[-1]
    assert fix["message"] == f'Revert "{scenario.message_break}"' and fix["author"]["name"] == scenario.author_fix


# ---------- неудачная починка ----------

@pytest.mark.parametrize("index", WRONG_FIXABLE)
def test_wrong_fix_arc_second_attempt_stays_red_then_real_fix_restores_everything(ctx, gh, sim, index):
    scenario, original = begin(ctx, gh, sim, WRONG, index)
    assert state(ctx)["arc"] == "wrong" and state(ctx)["scenario_id"] == scenario.id
    broken = dict(gh.files)
    ctx.clock.advance(minutes=10)
    sim.rng = Rng(0.1, 0.0)  # вероятность чинить выпала; настоящая починка через 7 минут
    assert tick(ctx) == "wrong_fix"
    row = state(ctx)
    assert row["phase"] == "broken" and row["wrong_at"] and gh.files != broken and gh.files != original
    wrong = gh.writes[-1]
    assert wrong["author"]["name"] == scenario.wrong_fix.author and wrong["message"] == scenario.wrong_fix.message
    ctx.clock.advance(minutes=6)
    assert tick(ctx) is None  # 6 минут из 7: ещё рано
    ctx.clock.advance(minutes=1)
    assert tick(ctx) == "fix" and gh.files == original and state(ctx)["phase"] == "green"
    real = gh.writes[-1]
    assert real["author"]["name"] == scenario.author_fix and real["message"] == scenario.message_fix
    assert [w["author"]["name"] for w in gh.writes if w["branch"] == "main"][:3] == [
        scenario.author_break, scenario.wrong_fix.author, scenario.author_fix]


def test_wrong_fix_is_forced_at_15_minutes_and_real_fix_at_25(ctx, gh, sim):
    index = WRONG_FIXABLE[0]
    scenario, original = begin(ctx, gh, sim, WRONG, index)
    ctx.clock.advance(minutes=9)
    sim.rng = Rng(0.0)
    assert tick(ctx) is None  # раньше 10 минут не чиним
    ctx.clock.advance(minutes=6)
    sim.rng = Rng(0.99, 0.99)  # кости не помогают, но 15 минут красного: неудачная попытка обязательна
    assert tick(ctx) == "wrong_fix"
    ctx.clock.advance(minutes=10)  # 25 минут красного: настоящая починка не ждёт срока в 15 минут
    assert tick(ctx) == "fix" and gh.files == original


def test_late_wrong_fix_is_skipped_so_the_pet_does_not_die(ctx, gh, sim):
    scenario, original = begin(ctx, gh, sim, WRONG, WRONG_FIXABLE[0])
    ctx.clock.advance(minutes=23)  # тик пропустили (пауза GitHub, перезапуск)
    assert tick(ctx) == "fix" and gh.files == original and len(gh.writes) == 2


@pytest.mark.parametrize("arc", ["plain", "wrong", "revert"])
@pytest.mark.parametrize("step", [timedelta(minutes=10), timedelta(minutes=9, seconds=50)])
def test_non_forgotten_break_is_always_fixed_before_death_at_35_minutes(ctx, gh, sim, arc, step):
    roll = {"plain": PLAIN, "wrong": WRONG, "revert": REVERT}[arc]
    for seed_number in range(40):
        scenario, original = begin(ctx, gh, sim, roll, WRONG_FIXABLE[seed_number % len(WRONG_FIXABLE)])
        sim.rng = random.Random(seed_number)
        started = ctx.clock.now()
        while state(ctx)["phase"] == "broken":
            ctx.clock.advance(seconds=step.total_seconds())
            sim.update(DEMO, last_cmd_at=None, ticks_since_pr=0)
            tick(ctx)
            assert ctx.clock.now() - started < timedelta(minutes=35), f"{arc}, зерно {seed_number}"
        assert gh.files == original
        ctx.clock.advance(minutes=40)  # дальше новые сутки не нужны, но разрыв между поломками да
        sim.update(DEMO, last_break_at=None, actions=0, breaks=0)
        gh.writes.clear()


def test_manual_fix_before_the_wrong_attempt_applies_only_the_real_fix(ctx, gh, sim):
    scenario, original = begin(ctx, gh, sim, WRONG, WRONG_FIXABLE[0])
    ctx.clock.advance(minutes=6)
    manual(ctx, "fix")
    assert gh.files == original and len(gh.writes) == 2 and state(ctx)["arc"] is None
    assert gh.writes[-1]["author"]["name"] == scenario.author_fix


def test_manual_fix_after_the_wrong_attempt_also_reverts_it(ctx, gh, sim):
    scenario, original = begin(ctx, gh, sim, WRONG, WRONG_FIXABLE[0])
    ctx.clock.advance(minutes=10)
    sim.rng = Rng(0.1, 0.99)
    assert tick(ctx) == "wrong_fix"
    ctx.clock.advance(minutes=6)
    manual(ctx, "fix")
    assert gh.files == original and state(ctx)["phase"] == "green" and state(ctx)["wrong_at"] is None
    assert gh.writes[-1]["message"] == scenario.message_fix


def test_wrong_fix_arc_survives_a_restart(ctx, gh, sim):
    scenario, original = begin(ctx, gh, sim, WRONG, WRONG_FIXABLE[0])
    ctx.clock.advance(minutes=10)
    sim.rng = Rng(0.1, 0.0)
    assert tick(ctx) == "wrong_fix"
    ctx.sim = Sim(ctx, LIB, Rng())  # процесс перезапущен: в памяти ничего нет
    ctx.clock.advance(minutes=7)
    assert tick(ctx) == "fix" and gh.files == original


# ---------- поломка через PR ----------

def main_files(gh):
    return {key: text for key, text in gh.files.items() if key[0] == "main"}


def pr_index():
    return next(i for i, s in enumerate(LIB.scenarios) if s.pr)


def test_pr_arc_opens_a_pr_with_the_break_and_main_stays_green_until_merge(ctx, gh, sim):
    index = pr_index()
    scenario = LIB.scenarios[index]
    original = seed(gh, scenario)
    sim.update(DEMO, scenario_cursor=index)
    sim.rng = Rng(0.0, PR)
    assert tick(ctx) == "open_break_pr"
    row = state(ctx)
    assert row["phase"] == "green" and row["breaks"] == 0 and main_files(gh) == original
    opened = gh.opened[0]
    assert opened["title"] == scenario.message_break and opened["base"] == "main"
    assert scenario.pr_body in opened["body"] and scenario.author_break in opened["body"]
    assert "вымышленный персонаж" in opened["body"]
    commit = gh.writes[-1]
    assert commit["branch"] == row["pr_branch"] != "main" and commit["message"] == scenario.message_break
    assert commit["author"]["name"] == scenario.author_break
    assert row["pr_scenario_id"] == scenario.id and ctx.db.one("SELECT name FROM sim_branch")["name"] == row["pr_branch"]


def test_pr_break_is_merged_after_review_wait_then_main_is_red_and_fixed_by_someone_else(ctx, gh, sim):
    index = pr_index()
    scenario = LIB.scenarios[index]
    original = seed(gh, scenario)
    sim.update(DEMO, scenario_cursor=index)
    sim.rng = Rng(0.0, PR)
    tick(ctx)
    ctx.clock.advance(minutes=79)
    sim.rng = Rng(0.99)
    assert tick(ctx) is None and gh.merged == [] and main_files(gh) == original
    ctx.clock.advance(minutes=1)
    assert tick(ctx) == "merge" and gh.merged == [101]
    row = state(ctx)
    assert row["phase"] == "broken" and row["arc"] == "pr" and row["scenario_id"] == scenario.id
    assert row["pr_number"] is None and row["pr_scenario_id"] is None and row["breaks"] == 1
    assert main_files(gh) != original, "после слияния main должен нести поломку"
    ctx.clock.advance(minutes=30)
    assert tick(ctx) == "fix" and main_files(gh) == original
    fix = gh.writes[-1]
    assert fix["branch"] == "main" and fix["message"] == scenario.message_fix
    assert fix["author"]["name"] == scenario.author_fix != scenario.author_break


def test_pr_break_waits_for_green_before_merging(ctx, gh, sim):
    index = pr_index()
    seed(gh, LIB.scenarios[index])
    sim.update(DEMO, scenario_cursor=index)
    sim.rng = Rng(0.0, PR)
    tick(ctx)
    ctx.clock.advance(minutes=80)
    sim.update(DEMO, phase="broken", scenario_id=LIB.scenarios[0].id, broken_at=iso(ctx.clock.now()), arc="plain")
    sim.rng = Rng(0.99)
    assert tick(ctx) is None and gh.merged == []
    sim.update(DEMO, phase="green", scenario_id=None, broken_at=None, arc=None)
    assert tick(ctx) == "merge"


def test_pr_arc_with_unknown_scenario_after_library_change_is_forgotten(ctx, gh, sim, caplog):
    sim.update(DEMO, pr_number=101, pr_branch="change/old", pr_path="shop/x.py", pr_scenario_id="gone",
               pr_opened_at=iso(ctx.clock.now() - timedelta(hours=3)))
    with caplog.at_level(logging.WARNING):
        assert tick(ctx) is None
    assert state(ctx)["pr_number"] is None and gh.merged == [] and "unknown scenario gone" in caplog.text


# ---------- забытая поломка ----------

def test_forgotten_arc_marks_the_break_and_is_fixed_by_the_plain_fix_after_45_minutes(ctx, gh, sim):
    scenario, original = begin(ctx, gh, sim, FORGOTTEN, 0)
    assert state(ctx)["forgotten"] == 1 and state(ctx)["arc"] == "plain"
    ctx.clock.advance(minutes=44)
    assert tick(ctx) is None
    ctx.clock.advance(minutes=1)
    assert tick(ctx) == "fix" and gh.files == original


def test_manual_break_is_always_plain(ctx, gh, sim):
    sim.rng = Rng(0.9)
    manual(ctx, "break")
    assert state(ctx)["arc"] == "plain" and state(ctx)["forgotten"] == 0


# ---------- миграция с прежней библиотеки ----------

def test_green_state_from_the_old_library_just_continues(ctx, gh, sim):
    seed(gh, LIB.scenarios[7])
    sim.update(DEMO, scenario_cursor=7, scenario_id=None)
    manual(ctx, "break")
    assert state(ctx)["scenario_id"] == LIB.scenarios[7].id


def test_broken_state_with_unknown_scenario_is_marked_green_without_writes(ctx, gh, sim, caplog):
    sim.update(DEMO, phase="broken", scenario_id="discount-not-subtracted-old", broken_at=iso(ctx.clock.now()))
    gh.writes.clear()
    ctx.clock.advance(minutes=30)
    with caplog.at_level(logging.WARNING):
        tick(ctx)
    assert state(ctx)["phase"] == "green" and state(ctx)["scenario_id"] is None
    assert [w for w in gh.writes if w["message"] in {s.message_fix for s in LIB.scenarios}] == []
    assert "unknown scenario discount-not-subtracted-old" in caplog.text


def test_manual_fix_with_unknown_scenario_refuses_instead_of_blind_revert(ctx, gh, sim):
    sim.update(DEMO, phase="broken", scenario_id="old-one", broken_at=iso(ctx.clock.now()))
    with pytest.raises(Refused, match="Чинить нечего"):
        manual(ctx, "fix")
    assert gh.writes == []


def test_arc_columns_are_added_to_an_old_database(tmp_path):
    path = tmp_path / "old.db"
    Database(path).close()
    raw = sqlite3.connect(path)
    for column in ("arc", "wrong_at", "fix_due_at", "pr_scenario_id"):
        raw.execute(f"ALTER TABLE sim_state DROP COLUMN {column}")
    raw.commit()
    raw.close()
    columns = {r["name"] for r in Database(path).conn.execute("PRAGMA table_info(sim_state)")}
    assert {"arc", "wrong_at", "fix_due_at", "pr_scenario_id"} <= columns
