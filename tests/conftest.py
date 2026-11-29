import base64
import hashlib
import hmac
import json
import re
from datetime import datetime, timezone
from types import SimpleNamespace

import httpx
import jwt
import pytest
from cryptography.hazmat.primitives import serialization
from cryptography.hazmat.primitives.asymmetric import rsa
from fastapi.testclient import TestClient

from kodogochi.app import build_ctx, create_app
from kodogochi.clock import ManualClock, iso
from kodogochi.ghapp import save_creds
from kodogochi.github import GitHub
from kodogochi.settings import load_settings

CHAT = -1001
INSTALLATION = 900
REPO_ID = 42
WH_SECRET = "whsec-main"
ADMIN_KEY = "adm-key-" + "k" * 32
# понедельник, 10:00 по Новосибирску (UTC+7)
START = datetime(2026, 11, 23, 3, 0, tzinfo=timezone.utc)


def _make_key():
    key = rsa.generate_private_key(public_exponent=65537, key_size=2048)
    pem = key.private_bytes(serialization.Encoding.PEM, serialization.PrivateFormat.PKCS8,
                            serialization.NoEncryption()).decode()
    pub = key.public_key().public_bytes(serialization.Encoding.PEM,
                                        serialization.PublicFormat.SubjectPublicKeyInfo).decode()
    return pem, pub


PEM, PUB = _make_key()


def repo_info(repo_id=REPO_ID, owner="team", name="project", private=False, branch="main"):
    return {"id": repo_id, "name": name, "full_name": f"{owner}/{name}", "owner": {"login": owner},
            "private": private, "default_branch": branch, "pushed_at": "2026-11-22T10:00:00Z"}


class FakeGitHub:
    """Подмена api.github.com: проверяет JWT и токены, записывает вызовы."""

    def __init__(self):
        self.calls: list[tuple[str, str]] = []
        self.installations: dict[int, dict] = {}
        self.repos: dict[int, list[dict]] = {}
        self.pulls: dict[str, list[dict]] = {}
        self.reviews: dict[str, list[dict]] = {}
        self.conversions: dict[str, dict] = {}
        self.tokens_issued = 0
        self.fail_paths: dict[str, int] = {}
        self.jobs: dict[int, list[dict]] = {}          # run_id -> jobs
        self.logs: dict[int, str] = {}                 # job_id -> текст лога
        self.log_status: dict[int, int] = {}           # job_id -> код ошибки вместо лога
        self.annotations: dict[int, list[dict]] = {}   # job_id -> аннотации
        self.commits: dict[str, dict] = {}             # sha -> коммит целиком
        self.compares: dict[str, dict] = {}            # "base...head" -> ответ сравнения
        self.green: dict[int, str] = {}                # workflow_id -> head_sha последнего зелёного (запасной REST)
        # демо-репозиторий для симулятора
        self.app_installations: list[dict] = []        # ответ GET /app/installations
        self.repo_installation: dict[str, int] = {}    # "owner/name" -> установка основного приложения
        self.files: dict[tuple[str, str], str] = {}    # (ветка, путь) -> текст
        self.refs: dict[str, str] = {"main": sha(1)}   # ветка -> SHA
        self.writes: list[dict] = []                   # PUT contents: тело запроса + ветка и путь
        self.opened: list[dict] = []                   # открытые PR
        self.merged: list[int] = []
        self.deleted: list[str] = []
        self.merge_status = 200
        self.rate_header: str | None = None            # X-RateLimit-Remaining в ответах симулятору

    def add_installation(self, installation_id=INSTALLATION, created_at="2026-11-23T02:55:00Z", account="team",
                         repos=None):
        self.installations[installation_id] = {"id": installation_id, "account": {"login": account},
                                               "created_at": created_at}
        self.repos[installation_id] = repos if repos is not None else [repo_info()]

    def handler(self, request: httpx.Request) -> httpx.Response:
        path = request.url.path
        self.calls.append((request.method, path))
        for prefix, status in self.fail_paths.items():
            if path.startswith(prefix):
                return httpx.Response(status, json={"message": "boom"})
        auth = request.headers.get("authorization", "")
        token = auth.removeprefix("Bearer ")
        if m := re.fullmatch(r"/app/installations/(\d+)", path):
            claims = jwt.decode(token, PUB, algorithms=["RS256"], options={"verify_exp": False, "verify_iat": False})
            assert claims["iss"] == "1234"
            inst = self.installations.get(int(m.group(1)))
            return httpx.Response(200, json=inst) if inst else httpx.Response(404, json={"message": "Not Found"})
        if m := re.fullmatch(r"/app/installations/(\d+)/access_tokens", path):
            jwt.decode(token, PUB, algorithms=["RS256"], options={"verify_exp": False, "verify_iat": False})
            self.tokens_issued += 1
            return httpx.Response(201, json={"token": f"ghs_{m.group(1)}_{self.tokens_issued}"})
        if request.url.host == "logs.test":
            assert "authorization" not in request.headers  # ссылка на лог не должна получать токен GitHub
            return httpx.Response(200, text=self.logs[int(path.rsplit("/", 1)[1])])
        if m := re.fullmatch(r"/repos/[^/]+/[^/]+/actions/runs/(\d+)/jobs", path):
            return httpx.Response(200, json={"jobs": self.jobs.get(int(m.group(1)), [])})
        if m := re.fullmatch(r"/repos/[^/]+/[^/]+/actions/jobs/(\d+)/logs", path):
            job_id = int(m.group(1))
            if job_id in self.log_status:
                return httpx.Response(self.log_status[job_id], json={"message": "gone"})
            return httpx.Response(302, headers={"location": f"https://logs.test/job/{job_id}"})
        if m := re.fullmatch(r"/repos/[^/]+/[^/]+/check-runs/(\d+)/annotations", path):
            return httpx.Response(200, json=self.annotations.get(int(m.group(1)), []))
        if m := re.fullmatch(r"/repos/[^/]+/[^/]+/compare/(.+)", path):
            data = self.compares.get(m.group(1))
            return httpx.Response(200, json=data) if data else httpx.Response(404, json={"message": "Not Found"})
        if m := re.fullmatch(r"/repos/[^/]+/[^/]+/commits/(\w+)", path):
            data = self.commits.get(m.group(1))
            return httpx.Response(200, json=data) if data else httpx.Response(404, json={"message": "Not Found"})
        if m := re.fullmatch(r"/repos/[^/]+/[^/]+/actions/workflows/(\d+)/runs", path):
            sha_ = self.green.get(int(m.group(1)))
            return httpx.Response(200, json={"workflow_runs": [{"head_sha": sha_}] if sha_ else []})
        if path == "/app/installations":
            jwt.decode(token, PUB, algorithms=["RS256"], options={"verify_exp": False, "verify_iat": False})
            return httpx.Response(200, json=self.app_installations)
        if m := re.fullmatch(r"/repos/([^/]+/[^/]+)/installation", path):
            inst = self.repo_installation.get(m.group(1))
            return httpx.Response(200, json={"id": inst}) if inst else httpx.Response(404, json={"message": "Not Found"})
        if m := re.fullmatch(r"/repos/[^/]+/[^/]+/contents/(.+)", path):
            return self._contents(request, m.group(1))
        if m := re.fullmatch(r"/repos/[^/]+/[^/]+/git/ref/heads/(.+)", path):
            ref = self.refs.get(m.group(1))
            return httpx.Response(200, json={"object": {"sha": ref}}) if ref else httpx.Response(404, json={})
        if m := re.fullmatch(r"/repos/[^/]+/[^/]+/git/refs", path):
            body = json.loads(request.content)
            branch = body["ref"].removeprefix("refs/heads/")
            if branch in self.refs:
                return httpx.Response(422, json={"message": "Reference already exists"})
            self.refs[branch] = body["sha"]
            self.files.update({(branch, p): t for (b, p), t in list(self.files.items()) if b == "main"})
            return httpx.Response(201, json={})
        if m := re.fullmatch(r"/repos/[^/]+/[^/]+/git/refs/heads/(.+)", path):
            self.deleted.append(m.group(1))
            if self.refs.pop(m.group(1), None) is None:
                return httpx.Response(422, json={"message": "Reference does not exist"})
            return httpx.Response(204)
        if m := re.fullmatch(r"/repos/[^/]+/[^/]+/pulls/(\d+)/merge", path):
            if self.merge_status != 200:
                return httpx.Response(self.merge_status, json={"message": "not mergeable"})
            number = int(m.group(1))
            self.merged.append(number)
            if 0 <= number - 101 < len(self.opened):  # squash-слияние переносит файлы ветки в main
                head = self.opened[number - 101]["head"]
                self.files.update({("main", p): text for (b, p), text in list(self.files.items()) if b == head})
            return httpx.Response(200, json={"merged": True})
        if request.method == "POST" and re.fullmatch(r"/repos/[^/]+/[^/]+/pulls", path):
            self.opened.append(json.loads(request.content))
            return httpx.Response(201, json={"number": 100 + len(self.opened)})
        if path == "/installation/repositories":
            installation_id = int(token.split("_")[1])
            page, per_page = int(request.url.params["page"]), int(request.url.params["per_page"])
            chunk = self.repos[installation_id][(page - 1) * per_page:page * per_page]
            return httpx.Response(200, json={"repositories": chunk})
        if m := re.fullmatch(r"/repos/([^/]+/[^/]+)/pulls", path):
            assert token.startswith("ghs_")
            return httpx.Response(200, json=self.pulls.get(m.group(1), []))
        if m := re.fullmatch(r"/repos/([^/]+/[^/]+)/pulls/(\d+)/reviews", path):
            return httpx.Response(200, json=self.reviews.get(f"{m.group(1)}#{m.group(2)}", []))
        if m := re.fullmatch(r"/app-manifests/([\w-]+)/conversions", path):
            conv = self.conversions.get(m.group(1))
            return httpx.Response(201, json=conv) if conv else httpx.Response(404, json={"message": "Not Found"})
        return httpx.Response(404, json={"message": f"unexpected {path}"})


    def _contents(self, request: httpx.Request, path: str) -> httpx.Response:
        assert request.headers["authorization"].startswith("Bearer ghs_700_")  # токен установки демо-приложения
        headers = {"x-ratelimit-remaining": self.rate_header} if self.rate_header else {}
        if request.method == "GET":
            text = self.files.get((request.url.params["ref"], path))
            if text is None:
                return httpx.Response(404, json={"message": "Not Found"})
            return httpx.Response(200, json={"content": base64.b64encode(text.encode()).decode() + "\n",
                                             "sha": f"blob-{len(text)}"}, headers=headers)
        body = json.loads(request.content)
        key = (body["branch"], path)
        if body["sha"] != f"blob-{len(self.files[key])}":
            return httpx.Response(409, json={"message": "does not match"})
        self.files[key] = base64.b64decode(body["content"]).decode()
        self.writes.append({**body, "path": path, "text": self.files[key]})
        return httpx.Response(200, json={"commit": {"sha": sha(5000 + len(self.writes))}}, headers=headers)


class FakeSender:
    def __init__(self):
        self.sent = []      # (chat_id, подпись)
        self.avatars = []   # аватар каждого сообщения
        self.error = None

    async def __call__(self, chat_id, avatar, text):
        if self.error is not None:
            raise self.error
        self.sent.append((chat_id, text))
        self.avatars.append(avatar)
        return len(self.sent)


class FakeBot:
    """Telegram: простые сообщения в messages, фото и их правки в posted (message_id -> текущее состояние)."""

    def __init__(self):
        self.messages: list[tuple[int, str]] = []
        self.replies: list[dict] = []
        self.posted: dict[int, dict] = {}
        self.calls: list[str] = []
        self.history: list[tuple[str, int, str, str | None]] = []  # (метод, message_id, подпись, аватар)
        self.fail: dict[str, Exception] = {}  # имя метода -> ошибка при следующем вызове
        self.admins: set[int] = {7}
        self.pinned: list[tuple[int, int]] = []
        self.menus: list[tuple[list[str], str]] = []  # (команды, область) для каждого set_my_commands
        self.session = SimpleNamespace(close=self._close)
        self._ids = 100

    async def _close(self):
        pass

    def _maybe_fail(self, name):
        self.calls.append(name)
        if name in self.fail:
            raise self.fail.pop(name)

    def _next(self):
        self._ids += 1
        return self._ids

    async def send_message(self, chat_id, text, reply_to_message_id=None, **kwargs):
        self._maybe_fail("send_message")
        mid = self._next()
        self.messages.append((chat_id, text))
        if reply_to_message_id is not None:
            self.replies.append({"chat_id": chat_id, "text": text, "reply_to": reply_to_message_id})
        else:
            self.posted[mid] = {"caption": text, "avatar": None, "photo": False, "markup": kwargs.get("reply_markup")}
        return SimpleNamespace(message_id=mid)

    async def send_photo(self, chat_id, photo, caption=None, reply_markup=None, **kwargs):
        self._maybe_fail("send_photo")
        mid = self._next()
        name = getattr(photo, "path", None)
        avatar = name.stem if name is not None else photo
        self.posted[mid] = {"chat_id": chat_id, "caption": caption, "avatar": avatar, "photo": True,
                            "markup": reply_markup}
        self.history.append(("send_photo", mid, caption, avatar))
        return SimpleNamespace(message_id=mid, photo=[SimpleNamespace(file_id=f"fid-{avatar}")])

    async def edit_message_media(self, media, chat_id, message_id, reply_markup=None, **kwargs):
        self._maybe_fail("edit_message_media")
        name = getattr(media.media, "path", None)
        avatar = name.stem if name is not None else media.media.removeprefix("fid-")
        self.posted[message_id].update(caption=media.caption, avatar=avatar, markup=reply_markup)
        self.history.append(("edit_message_media", message_id, media.caption, avatar))
        return SimpleNamespace(message_id=message_id, photo=[SimpleNamespace(file_id=f"fid-{avatar}")])

    async def edit_message_caption(self, chat_id, message_id, caption, reply_markup=None, **kwargs):
        self._maybe_fail("edit_message_caption")
        self.posted[message_id].update(caption=caption, markup=reply_markup)
        self.history.append(("edit_message_caption", message_id, caption, None))

    async def edit_message_text(self, text, chat_id, message_id, reply_markup=None, **kwargs):
        self._maybe_fail("edit_message_text")
        self.posted[message_id].update(caption=text, markup=reply_markup)
        self.history.append(("edit_message_text", message_id, text, None))

    async def pin_chat_message(self, chat_id, message_id, disable_notification=False):
        self._maybe_fail("pin_chat_message")
        self.pinned.append((chat_id, message_id))

    async def set_my_commands(self, commands, scope=None):
        self.menus.append(([c.command for c in commands], type(scope).__name__))

    async def get_chat_member(self, chat_id, user_id):
        return SimpleNamespace(status="administrator" if user_id in self.admins else "member")


@pytest.fixture
def gh():
    return FakeGitHub()


@pytest.fixture
def ctx(tmp_path, gh):
    settings = load_settings({"DATA_DIR": str(tmp_path), "PUBLIC_URL": "https://pet.test", "ADMIN_KEY": ADMIN_KEY})
    save_creds(settings.secrets_dir, "main", {"id": 1234, "slug": "kodogochi", "pem": PEM,
                                              "webhook_secret": WH_SECRET, "client_id": "Iv1.x"})
    clock = ManualClock(START)
    api = GitHub(transport=httpx.MockTransport(gh.handler))
    c = build_ctx(settings, bot=FakeBot(), api=api, clock=clock)
    c.sender = FakeSender()
    c.notifier.send = c.sender
    c.slept = []

    async def nap(seconds):  # пауза между правками: время тестов идёт по ManualClock
        c.slept.append(seconds)
        clock.advance(seconds=seconds)

    c.incidents.sleep = nap
    make_chat(c)
    yield c
    c.db.close()


def make_chat(ctx, chat_id=CHAT, installation_id=INSTALLATION, repo_id=REPO_ID, private=False, status="active",
              demo=False, name="project", bound=True):
    now = iso(ctx.clock.now())
    with ctx.db.tx() as c:
        c.execute("INSERT INTO chat (chat_id, owner_tg_id, name, tz, public_slug, status, demo, created_at)"
                  " VALUES (?, 7, 'Бублик', 'Asia/Novosibirsk', ?, ?, ?, ?)",
                  (chat_id, f"slug{abs(chat_id)}", status, int(demo), now))
        c.execute("INSERT INTO pet (chat_id, health, mood, ci_state, updated_at) VALUES (?, 100, 100, 'green', ?)",
                  (chat_id, now))
        c.execute("INSERT OR IGNORE INTO installation (installation_id, chat_id, account, created_at)"
                  " VALUES (?, ?, 'team', ?)", (installation_id, chat_id if bound else None, now))
        if bound:
            c.execute("INSERT INTO repo (github_repo_id, chat_id, installation_id, owner, name, private,"
                      " default_branch, connected_at, last_push_at) VALUES (?, ?, ?, 'team', ?, ?, 'main', ?, ?)",
                      (repo_id, chat_id, installation_id, name, int(private), now, now))


@pytest.fixture
def client(ctx):
    app = create_app(ctx.settings, ctx=ctx, background=False)
    with TestClient(app, base_url=ctx.settings.public_url) as tc:
        yield tc


def sign(body: bytes, secret=WH_SECRET) -> str:
    return "sha256=" + hmac.new(secret.encode(), body, hashlib.sha256).hexdigest()


_delivery = [0]


def post_event(client, event, payload, delivery=None, secret=WH_SECRET, raw=None):
    body = raw if raw is not None else json.dumps(payload).encode()
    _delivery[0] += 1
    return client.post("/gh/app", content=body, headers={
        "X-GitHub-Event": event, "X-GitHub-Delivery": delivery or f"d-{_delivery[0]}",
        "X-Hub-Signature-256": sign(body, secret), "Content-Type": "application/json"})


def _base(repo_id=REPO_ID, installation_id=INSTALLATION):
    return {"repository": {"id": repo_id}, "installation": {"id": installation_id}}


def push(after="a" * 40, branch="main", deleted=False, sender="octocat", repo_id=REPO_ID, pushed_at=None):
    p = {**_base(repo_id), "ref": f"refs/heads/{branch}", "after": after, "deleted": deleted,
         "sender": {"login": sender}}
    if pushed_at is not None:
        p["repository"]["pushed_at"] = pushed_at
    return p


def sha(n) -> str:
    return f"{n:x}".rjust(40, "0")


def ci(conclusion, run_number, attempt=1, actor="octocat", branch="main", workflow_id=555, repo_id=REPO_ID,
       run_event="push", head_sha=None, subject="msg", author="Octo Cat"):
    return {**_base(repo_id), "action": "completed",
            "workflow_run": {"id": run_number * 100 + attempt, "workflow_id": workflow_id, "name": f"wf{workflow_id}",
                             "head_branch": branch, "head_sha": head_sha or sha(run_number),
                             "html_url": f"https://github.com/team/project/actions/runs/{run_number * 100 + attempt}",
                             "head_commit": {"message": subject + "\n\nbody", "author": {"name": author}},
                             "run_number": run_number, "run_attempt": attempt, "conclusion": conclusion,
                             "actor": {"login": actor}, "event": run_event}}


def pr_event(action, number=7, author="alice", draft=False, merged=False, merger=None, created_at=None):
    return {**_base(), "action": action,
            "pull_request": {"number": number, "user": {"login": author}, "draft": draft, "merged": merged,
                             "merged_by": {"login": merger} if merger else None,
                             "created_at": created_at or "2026-11-23T03:00:00Z"}}


def review(number=7, reviewer="bob", author="alice"):
    return {**_base(), "action": "submitted",
            "pull_request": {"number": number, "user": {"login": author}, "created_at": "2026-11-23T03:00:00Z"},
            "review": {"user": {"login": reviewer}, "state": "approved", "submitted_at": "2026-11-23T05:00:00Z"}}
