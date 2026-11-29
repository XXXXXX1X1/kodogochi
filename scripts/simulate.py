"""Подписанные события «как от GitHub App» — для проверки локально, без настоящего репозитория.

    python3 scripts/simulate.py URL SECRET INSTALLATION_ID REPO_ID fail
    python3 scripts/simulate.py URL SECRET INSTALLATION_ID REPO_ID fix
    python3 scripts/simulate.py URL SECRET INSTALLATION_ID REPO_ID pr 12
    python3 scripts/simulate.py URL SECRET INSTALLATION_ID REPO_ID review 12
    python3 scripts/simulate.py URL SECRET INSTALLATION_ID REPO_ID push

URL — адрес /gh/app (например, http://localhost:8000/gh/app), SECRET — webhook secret приложения.
Установка и репозиторий должны уже быть привязаны к чату (/connect или прямая запись в базу).
Переменные: WORKFLOW_ID (по умолчанию 1), BRANCH (main), ACTOR (octocat).
"""
from __future__ import annotations

import hashlib
import hmac
import json
import os
import secrets
import sys
import time
from datetime import datetime, timezone

import httpx


def main() -> None:
    url, secret, installation_id, repo_id, action = sys.argv[1:6]
    number = int(sys.argv[6]) if len(sys.argv) > 6 else 1
    workflow_id = int(os.environ.get("WORKFLOW_ID", "1"))
    branch = os.environ.get("BRANCH", "main")
    actor = {"login": os.environ.get("ACTOR", "octocat")}
    common = {"repository": {"id": int(repo_id), "pushed_at": int(time.time())},
              "installation": {"id": int(installation_id)}}
    run_number = int(time.time()) % 1_000_000
    now = datetime.now(timezone.utc).isoformat()

    def run(conclusion: str) -> dict:
        return {**common, "action": "completed", "workflow_run": {
            "id": run_number, "workflow_id": workflow_id, "name": "CI", "head_branch": branch,
            "head_sha": secrets.token_hex(20), "html_url": "https://github.com/",
            "head_commit": {"message": f"simulate: {conclusion}", "author": {"name": "Simulator"}},
            "run_number": run_number, "run_attempt": 1, "conclusion": conclusion, "actor": actor, "event": "push"}}

    pr = {"number": number, "user": actor, "draft": False, "created_at": now}
    events = {
        "fail": ("workflow_run", run("failure")),
        "fix": ("workflow_run", run("success")),
        "pr": ("pull_request", {**common, "action": "opened", "pull_request": pr}),
        "review": ("pull_request_review", {**common, "action": "submitted",
                                           "pull_request": {**pr, "user": {"login": "pr-author"}},
                                           "review": {"user": actor, "submitted_at": now}}),
        "push": ("push", {**common, "ref": f"refs/heads/{branch}", "after": secrets.token_hex(20),
                          "deleted": False, "sender": actor}),
    }
    event, payload = events[action]
    body = json.dumps(payload).encode()
    signature = "sha256=" + hmac.new(secret.encode(), body, hashlib.sha256).hexdigest()
    resp = httpx.post(url, content=body, timeout=10, headers={
        "Content-Type": "application/json", "X-GitHub-Event": event,
        "X-GitHub-Delivery": secrets.token_hex(8), "X-Hub-Signature-256": signature})
    print(resp.status_code, resp.text)


if __name__ == "__main__":
    main()
