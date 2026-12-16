"""토스 토큰 공유·401 재시도·429 재시도 테스트 — 실제 네트워크 없이 requests 를 가짜로 바꿔서 검사한다.
배경: 토스는 client 당 유효 토큰이 1개라, 프로세스마다 따로 토큰을 받으면 서로 무효화한다.
실행: python tests/test_toss_client_token.py"""
import os
import sys
import tempfile
import threading
import time

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

from app.config import Config
from app.core import toss_client as tc


class Res:
    def __init__(self, code, data=None, headers=None):
        self.status_code = code
        self._data = data or {}
        self.headers = headers or {}
        self.text = str(data)

    def json(self):
        return self._data


class FakeToss:
    """토스 서버 흉내 — 마지막으로 발급한 토큰만 유효(재발급하면 이전 토큰은 401)."""

    def __init__(self):
        self.issued = 0
        self.valid = None
        self.get_calls = []
        self.post_calls = []
        self.queue = []  # 다음 GET/POST 응답 상태코드를 강제로 넣을 때

    def post(self, url, data=None, json=None, headers=None, timeout=None):
        if url.endswith("/oauth2/token"):
            time.sleep(0.02)
            self.issued += 1
            self.valid = f"tok{self.issued}"
            return Res(200, {"access_token": self.valid, "expires_in": 3600})
        self.post_calls.append(headers["Authorization"])
        return self._answer(headers)

    def get(self, url, headers=None, params=None, timeout=None):
        self.get_calls.append(headers["Authorization"])
        return self._answer(headers)

    def _answer(self, headers):
        if self.queue:
            return Res(self.queue.pop(0), headers={"Retry-After": "0"})
        if headers["Authorization"] != f"Bearer {self.valid}":
            return Res(401)
        return Res(200, {"result": [{"accountSeq": 1}]})


def setup():
    fake = FakeToss()
    tc.requests.get = fake.get
    tc.requests.post = fake.post
    Config.TOSS_CLIENT_ID = "id"
    Config.TOSS_CLIENT_SECRET = "secret"
    tc._TOKEN_FILE = os.path.join(tempfile.mkdtemp(), ".toss_token.json")
    tc._token_cache.update(access_token=None, expires_at=0.0)
    tc._accounts_cache.clear()
    tc.last_error = None
    return fake


def test_401_refreshes_token_and_retries_once():
    fake = setup()
    assert tc._get("/x") is not None
    fake.issued += 1
    fake.valid = "other-process-token"   # 다른 프로세스가 재발급 → 우리 토큰 무효
    tc._write_shared_token("other-process-token", time.time() + 3600)
    assert tc._get("/x") is not None      # 공유 파일의 새 토큰으로 바꿔 성공
    assert fake.issued == 2                 # 새로 발급하지 않고 공유 토큰을 썼다
    assert tc._token_cache["access_token"] == "other-process-token"


def test_401_without_shared_token_issues_new():
    fake = setup()
    tc._get("/x")
    fake.valid = "gone"
    os.remove(tc._TOKEN_FILE)
    assert tc._get("/x") is not None
    assert fake.issued == 2
    assert tc._read_shared_token()["access_token"] == "tok2"


def test_uses_shared_token_from_other_process():
    fake = setup()
    fake.valid = "shared"
    tc._write_shared_token("shared", time.time() + 3600)
    assert tc._get("/x") is not None
    assert fake.issued == 0


def test_concurrent_requests_issue_one_token():
    fake = setup()
    results = []
    threads = [threading.Thread(target=lambda: results.append(tc._get("/x"))) for _ in range(5)]
    [t.start() for t in threads]
    [t.join() for t in threads]
    assert fake.issued == 1
    assert all(r is not None for r in results)


def test_429_get_retries_once_post_does_not():
    fake = setup()
    tc._get("/x")
    fake.queue = [429]
    assert tc._get("/x") is not None
    fake.queue = [429, 429]
    assert tc._get("/x") is None and "429" in tc.last_error
    fake.queue = [429]
    n = len(fake.post_calls)
    assert tc._post("/api/v1/orders", {}) is None
    assert len(fake.post_calls) == n + 1    # 주문은 429에 다시 보내지 않는다


def test_accounts_cached():
    fake = setup()
    assert tc.get_accounts() == [{"accountSeq": 1}]
    n = len(fake.get_calls)
    assert tc.get_accounts() == [{"accountSeq": 1}]
    assert len(fake.get_calls) == n


def test_403_reported_in_last_error():
    fake = setup()
    tc._get("/x")
    fake.queue = [403]
    assert tc.get_accounts() is None
    assert "403" in tc.last_error


if __name__ == "__main__":
    for name, fn in list(globals().items()):
        if name.startswith("test_") and callable(fn):
            fn()
            print(f"OK  {name}")
    print("all passed")
