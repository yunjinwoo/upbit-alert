"""KIS 토큰 만료 처리(app/core/stock_monitor.kis_get) 테스트 — 네트워크·운영 DB 사용 없음.

    python tests/test_kis_token.py     (pytest 로도 실행 가능)
"""
import contextlib
import os
import sys
from unittest import mock

sys.path.append(os.path.abspath(os.path.join(os.path.dirname(__file__), '..')))

from app.core import stock_monitor as sm


class FakeRes:
    def __init__(self, status, body):
        self.status_code, self._body, self.headers, self.text = status, body, {}, str(body)

    def json(self):
        if self._body is None:
            raise ValueError('JSON 아님')
        return self._body


# 운영 서버 로그에서 확인한 실제 만료 응답(2026-12-16)
EXPIRED = FakeRes(500, {'rt_cd': '1', 'msg1': '기간이 만료된 token 입니다.', 'msg_cd': 'EGW00123'})
ROW = {'stck_shrn_iscd': '005930', 'prdy_ctrt': '1.0'}


@contextlib.contextmanager
def fake_kis(valid='new', issue='new', db=None, expired=EXPIRED):
    """valid 토큰만 받아주는 가짜 KIS. issue 는 새로 발급되는 토큰(None 이면 발급 실패), db 는 DB 에 있는 토큰."""
    calls = {'get': [], 'issue': 0}
    store = {'token': db}

    def get(url, headers=None, params=None, timeout=None):
        token = headers['authorization'].removeprefix('Bearer ')
        calls['get'].append(token)
        return FakeRes(200, {'rt_cd': '0', 'output': [dict(ROW)]}) if token == valid else expired

    def post(url, **kwargs):
        calls['issue'] += 1
        return FakeRes(200, {'access_token': issue}) if issue else FakeRes(403, {'error_code': 'EGW00133'})

    with mock.patch.object(sm.requests, 'get', get), mock.patch.object(sm.requests, 'post', post), \
            mock.patch.object(sm, 'get_api_token', lambda p: store['token']), \
            mock.patch.object(sm, 'save_api_token', lambda p, t: store.update(token=t)), \
            mock.patch.object(sm, 'ACCESS_TOKEN', 'old'), mock.patch.object(sm, '_last_reissue_at', None), \
            mock.patch.object(sm.time, 'sleep', lambda s: None):
        yield calls


def call():
    return sm.kis_get('http://kis', headers={'authorization': 'Bearer old'})


def test_expired_500_reissues_and_retries():
    with fake_kis() as calls:
        assert call().status_code == 200
        assert calls == {'get': ['old', 'new'], 'issue': 1} and sm.ACCESS_TOKEN == 'new'


def test_401_also_reissues_even_without_json():
    with fake_kis(expired=FakeRes(401, None)) as calls:
        assert call().status_code == 200 and calls['issue'] == 1


def test_expired_token_in_db_is_not_reused():
    """DB 발급일이 오늘이어도 방금 거절당한 토큰이면 새로 발급해야 한다."""
    with fake_kis(db='old') as calls:
        assert call().status_code == 200 and calls['issue'] == 1


def test_token_issued_by_other_process_is_used():
    with fake_kis(valid='other', db='other') as calls:
        assert call().status_code == 200 and calls['issue'] == 0


def test_other_errors_do_not_reissue():
    for res in (FakeRes(500, {'rt_cd': '1', 'msg_cd': 'EGW00201'}), FakeRes(502, None)):
        with fake_kis(expired=res) as calls:
            assert call() is res and calls == {'get': ['old'], 'issue': 0}


def test_issue_failure_returns_original_and_is_rate_limited():
    with fake_kis(issue=None) as calls:
        assert call() is EXPIRED and call() is EXPIRED
        assert calls['issue'] == 1


def test_top_gainers_recovers_from_expired_token():
    """이번 사고 재현 — 만료된 토큰으로 시작해도 코스피·코스닥을 모두 받아 저장한다."""
    saved = []
    with fake_kis() as calls, mock.patch.object(sm, 'save_top_gainers_snapshot', lambda *a: saved.append(a)), \
            mock.patch.object(sm, '_log_job_run', lambda *a, **k: None):
        assert sm.run_job_top_gainers(9) is True
    assert len(saved) == 1 and calls['issue'] == 1


def test_top_gainers_failure_reason_is_logged():
    logged = []
    with fake_kis(issue=None), mock.patch.object(sm, '_log_job_run', lambda *a, **k: logged.append((a, k))):
        assert sm.run_job_top_gainers(9) is False
    args, kwargs = logged[0]
    assert args[4] is False and '기간이 만료된 token' in kwargs['error_message']


if __name__ == '__main__':
    if hasattr(sys.stdout, 'reconfigure'):
        sys.stdout.reconfigure(encoding='utf-8')
    failed = []
    for name, fn in sorted(globals().items()):
        if name.startswith('test_') and callable(fn):
            try:
                fn()
                print(f'  통과  {name}')
            except Exception as e:  # noqa: BLE001 — 실패 내용을 모아 한 번에 보여준다
                failed.append(name)
                print(f'  실패  {name}: {e!r}')
    print()
    if failed:
        print(f'실패 {len(failed)}건: {failed}')
        sys.exit(1)
    print('모두 통과')
