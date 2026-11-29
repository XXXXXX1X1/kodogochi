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


class FakeVoice:
    def __init__(self):
        self.calls = []

    async def compose(self, pet_name, events, health, mood):
        self.calls.append(events)
        return " + ".join(e["kind"] for e in events), "template"


class FakeSender:
    def __init__(self):
        self.sent = []
        self.error = None

    async def __call__(self, chat_id, text):
        if self.error is not None:
            raise self.error
        self.sent.append((chat_id, text))
        return len(self.sent)


class FakeBot:
    def __init__(self):
        self.messages: list[tuple[int, str]] = []
        self.admins: set[int] = {7}
        self.session = SimpleNamespace(close=self._close)

    async def _close(self):
        pass

    async def send_message(self, chat_id, text, **kwargs):
        self.messages.append((chat_id, text))
        return SimpleNamespace(message_id=len(self.messages))

    async def get_chat_member(self, chat_id, user_id):
        return SimpleNamespace(status="administrator" if user_id in self.admins else "member")


@pytest.fixture
def gh():
    return FakeGitHub()


@pytest.fixture
def ctx(tmp_path, gh):
    settings = load_settings({"DATA_DIR": str(tmp_path), "PUBLIC_URL": "https://pet.test", "ADMIN_KEY": "adm-key"})
    save_creds(settings.secrets_dir, "main", {"id": 1234, "slug": "kodogochi", "pem": PEM,
                                              "webhook_secret": WH_SECRET, "client_id": "Iv1.x"})
    clock = ManualClock(START)
    api = GitHub(transport=httpx.MockTransport(gh.handler))
    c = build_ctx(settings, bot=FakeBot(), api=api, clock=clock, voice=FakeVoice())
    c.sender = FakeSender()
    c.notifier.send = c.sender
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
    with TestClient(app) as tc:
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


def ci(conclusion, run_number, attempt=1, actor="octocat", branch="main", workflow_id=555, repo_id=REPO_ID,
       run_event="push"):
    return {**_base(repo_id), "action": "completed",
            "workflow_run": {"workflow_id": workflow_id, "name": f"wf{workflow_id}", "head_branch": branch,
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
