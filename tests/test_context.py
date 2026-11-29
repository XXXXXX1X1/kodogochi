import asyncio

import httpx
import pytest

from kodogochi import context as X
from kodogochi.github import GitHub, GitHubError

from .conftest import sha
from .support import LOG_ERROR, commit_json, pytest_log, register_failure


def test_log_is_cleaned_and_cut_to_failed_step():
    text = X.prepare_log(pytest_log())
    assert "\x1b" not in text and "2026-11-23T" not in text
    assert text.startswith("##[group]Run pytest")  # блок упавшего шага, а не checkout и не cleanup
    assert LOG_ERROR in text and "checkout ok" not in text and "cleanup" not in text


def test_long_log_keeps_tail_and_important_head_lines_within_limit():
    noise = [f"line {i} ok" for i in range(500)]
    lines = ["##[group]Run build"] + noise[:100] + ["old Error: first thing"] + noise[100:] + [
        "##[error]Process completed with exit code 2."]
    text = X.prepare_log("\n".join(lines))
    assert "old Error: first thing" in text and "line 499 ok" in text and "line 120 ok" not in text
    assert "пропущено строк" in text
    huge = X.prepare_log("##[group]Run x\n" + "\n".join("x" * 200 for _ in range(500)) + "\n##[error]boom")
    assert len(huge) <= X.LOG_CHARS + 40 and huge.endswith("##[error]boom")


def test_secrets_are_redacted():
    leaky = ("token=abc123SECRET password: 'hunter2' ghp_" + "a" * 36 + " github_pat_" + "b" * 30 + " sk-ant-api03-" + "c" * 20
             + " AKIAABCDEFGHIJKLMNOP Authorization: Bearer abcdefghijklmnop.qrs "
             + "-----BEGIN RSA PRIVATE KEY-----\nMIIE\n-----END RSA PRIVATE KEY-----")
    out = X.redact(leaky)
    for secret in ("abc123SECRET", "hunter2", "ghp_a", "github_pat_b", "sk-ant-api03", "AKIAABCDEF", "abcdefghijklmnop",
                   "MIIE"):
        assert secret not in out
    assert "token=[скрыто]" in out and "Bearer [скрыто]" in out
    assert X.redact("обычная строка без секретов") == "обычная строка без секретов"
    assert "hunter2" not in X.prepare_log(pytest_log(secret="hunter2"))


@pytest.mark.parametrize("leak,secret", [
    ('{"password": "hunter2"}', "hunter2"),
    ("{'api_key': 'x1y2z3secret'}", "x1y2z3secret"),
    ("postgres://app:p4ssw0rd@db.internal:5432/main", "p4ssw0rd"),
    ("SLACK=xoxb-1234567890-abcdefghij", "xoxb-1234567890"),
    ("stripe sk_live_" + "A1b2C3d4E5f6G7h8", "sk_live_A1b2"),
    ("key AIza" + "SyA1b2C3d4E5f6G7h8I9j0K1l2M3n4O5p6Q", "AIzaSyA1b2"),
    ("npm_" + "a1B2c3D4e5F6g7H8i9J0k1L2m3N4o5P6q7R8", "npm_a1B2"),
    ("Authorization: token ghp_" + "z" * 30, "ghp_zzz"),
    ("Authorization: Basic dXNlcjpwYXNzd29yZA==", "dXNlcjpwYXNz"),
    ("curl -H 'Authorization: Bearer abcdefghijklmnop123'", "abcdefghijklmnop123"),
])
def test_more_secret_formats_are_redacted(leak, secret):
    out = X.redact(f"before {leak} after")
    assert secret not in out and "[скрыто]" in out and out.startswith("before")


def test_private_key_body_is_masked_even_when_begin_line_is_trimmed():
    body = "\n".join("A" * 64 for _ in range(300))
    raw = ("##[group]Run deploy\n-----BEGIN OPENSSH PRIVATE KEY-----\n" + body
           + "\n-----END OPENSSH PRIVATE KEY-----\n##[error]boom\n")
    prepared = X.prepare_log(raw)
    assert "AAAAAAAAAAAAAAAAAAAAAAAA" not in prepared
    truncated = X.redact("tail of log\n" + body + "\n-----END OPENSSH PRIVATE KEY-----")
    assert "AAAAAAAAAAAAAAAAAAAAAAAA" not in truncated


def test_unterminated_private_key_is_masked_to_the_end():
    assert "MIIEvQ" not in X.redact("x\n-----BEGIN PRIVATE KEY-----\nMIIEvQIBADANBg")


@pytest.mark.parametrize("log,line,location", [
    (pytest_log(), "assert 100 == 90", "tests/test_pricing.py:18"),
    ("##[group]Run ruff\npricing.py:3:8: F401 [*] `decimal` imported but unused\n##[error]Process completed with exit code 1.",
     "pricing.py:3:8: F401 [*] `decimal` imported but unused", "pricing.py:3"),
    ("##[group]Run x\nTraceback (most recent call last):\n  File \"/usr/lib/python3/site.py\", line 1\nModuleNotFoundError: No module named 'pricng'\n##[error]Process completed with exit code 1.",
     "ModuleNotFoundError: No module named 'pricng'", None),
    ("##[group]Run x\nsome output\n##[error]Process completed with exit code 1.", "some output", None),
])
def test_first_error_and_location(log, line, location):
    cleaned = X.prepare_log(log)
    assert X.first_error(cleaned) == line
    assert X.find_location(cleaned, X.first_error(cleaned)) == location


def run(coro):
    return asyncio.run(coro)


def collect(gh, **kw):
    api = GitHub(transport=httpx.MockTransport(gh.handler))
    args = dict(run_id=201, head_sha=sha(2), workflow_id=555, branch="main", base_sha=sha(1))
    args.update(kw)
    return run(_collect(api, args))


async def _collect(api, args):
    try:
        return await X.collect(api, "ghs_token", "team", "project", **args)
    finally:
        await api.close()


def test_collect_gathers_job_step_log_annotations_and_commits(gh):
    register_failure(gh, 2, base=sha(1), commits=[commit_json(2)],
                     annotations=[{"annotation_level": "failure", "path": "pricing.py", "start_line": 42,
                                   "message": "bad value"},
                                  {"annotation_level": "failure", "path": ".github", "start_line": 1,
                                   "message": "Process completed with exit code 1."}])
    ictx = collect(gh)
    assert (ictx.job_name, ictx.failed_step, ictx.log_available) == ("test", "Run tests", True)
    assert LOG_ERROR in ictx.log
    assert [a["path"] for a in ictx.annotations] == ["pricing.py"] and ictx.location == "pricing.py:42"
    (commit,) = ictx.commits
    assert commit.short == sha(2)[:7] and commit.author == "alice" and commit.files[0].name == "pricing.py"
    assert ictx.base_sha == sha(1) and ictx.notes == []


def test_author_is_commit_author_not_actor_and_falls_back_to_git_name(gh):
    register_failure(gh, 2, base=sha(1), commits=[commit_json(2, login=None, name="Аня Смирнова")])
    assert collect(gh).commits[0].author == "Аня Смирнова"


def test_several_commits_are_fetched_individually_and_limited_to_eight(gh):
    commits = [commit_json(n, login=f"dev{n}") for n in range(10, 22)]
    register_failure(gh, 2, base=sha(1), commits=commits)
    ictx = collect(gh)
    assert [c.sha for c in ictx.commits] == [c["sha"] for c in commits[-8:]]
    assert all(c.files for c in ictx.commits)


def test_patch_budget_per_file_and_total_and_binary_skipped(gh):
    big = {"filename": "big.py", "status": "modified", "patch": "+" + "x" * 10_000}
    binary = {"filename": "logo.png", "status": "added"}
    lock = {"filename": "poetry.lock", "status": "modified", "patch": "+lock"}
    commits = [commit_json(n, files=[big, binary, lock, {**big, "filename": f"b{n}.py"}]) for n in (10, 11, 12, 13)]
    register_failure(gh, 2, base=sha(1), commits=commits)
    ictx = collect(gh)
    patches = [f.patch for c in ictx.commits for f in c.files]
    assert all(len(p) <= X.PATCH_FILE_CHARS + 40 for p in patches)
    assert sum(len(p) for p in patches) <= X.PATCH_TOTAL_CHARS + 40 * len(patches)
    names = {f.name for c in ictx.commits for f in c.files}
    assert "logo.png" not in names and "poetry.lock" not in names
    assert ictx.commits[-1].files  # свежим коммитам бюджет достаётся первым


def test_log_unavailable_gives_note_and_still_returns_commits(gh):
    register_failure(gh, 2, base=sha(1), commits=[commit_json(2)])
    gh.log_status[9000] = 410
    ictx = collect(gh)
    assert not ictx.log_available and ictx.log == "" and ictx.commits and "log: недоступен" in ictx.notes


def test_github_errors_are_recorded_not_raised(gh):
    register_failure(gh, 2, base=sha(1), commits=[commit_json(2)])
    gh.fail_paths["/repos/team/project/compare"] = 500
    ictx = collect(gh)
    assert ictx.commits == [] and any(n.startswith("commits") for n in ictx.notes) and ictx.log_available


def test_unknown_base_uses_rest_last_green_then_head_commit_only(gh):
    register_failure(gh, 2, base=sha(1), commits=[commit_json(2)])
    gh.green[555] = sha(1)
    assert collect(gh, base_sha=None).base_sha == sha(1)
    gh.green.clear()
    ictx = collect(gh, base_sha=None)
    assert ictx.base_sha is None and [c.sha for c in ictx.commits] == [sha(2)]


def test_download_log_follows_redirect_without_auth_and_keeps_tail():
    def handler(request):
        if request.url.host == "api.github.com":
            assert request.headers["authorization"] == "Bearer t"
            return httpx.Response(302, headers={"location": "https://logs.test/x"})
        assert "authorization" not in request.headers
        return httpx.Response(200, content=b"a" * 100 + b"END")

    api = GitHub(transport=httpx.MockTransport(handler))
    assert run(api.download("/x", "t", max_bytes=10)) == "aaaaaaaEND"


def test_download_raises_on_error():
    api = GitHub(transport=httpx.MockTransport(lambda r: httpx.Response(404, json={"message": "nope"})))
    with pytest.raises(GitHubError) as err:
        run(api.download("/x", "t"))
    assert err.value.status == 404


def test_post_job_cleanup_after_error_is_not_part_of_failed_step():
    raw = "\n".join(["##[group]Run pytest", "E   AssertionError: assert 1 == 2", "##[error]Process completed with exit code 1.",
                     "Post job cleanup.", "[command]/usr/bin/git version", "git version 2.56.1"])
    log = X.prepare_log(raw)
    assert log.endswith("##[error]Process completed with exit code 1.")
    assert "Post job cleanup" not in log and "git version" not in log
