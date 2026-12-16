"""순위분석 미리보기의 EGW00123 재발급·재시도, 날짜가 바뀐 메모리 토큰 재로드 검증
(kis_get 자체는 tests/test_kis_token.py).

실제 KIS 는 부르지 않는다 — requests.get/post 를 가짜로 바꾸고, DB 는 임시 파일을 쓴다.
"""
import os
import sys
import tempfile
from unittest import mock

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

from app.utils import db_manager

_tmp = tempfile.NamedTemporaryFile(suffix='.db', delete=False)
_tmp.close()
db_manager.DB_PATH = _tmp.name
db_manager.init_db()

from app.core import stock_monitor as sm  # noqa: E402


class FakeRes:
    def __init__(self, status, body):
        self.status_code = status
        self._body = body
        self.text = str(body)

    def json(self):
        return self._body


EXPIRED = FakeRes(500, {"rt_cd": "1", "msg1": "기간이 만료된 token 입니다.", "msg_cd": "EGW00123"})
OK = FakeRes(200, {"rt_cd": "0", "output": [{"a": 1}]})


def _reset(token='OLD', date=None):
    sm.ACCESS_TOKEN = token
    sm.ACCESS_TOKEN_DATE = date or sm._today()


def test_ranking_preview_reissues_on_egw00123():
    # DB 에도 같은 만료 토큰이 들어 있는 상황 — DB 를 다시 읽기만 하면 안 고쳐진다.
    db_manager.save_api_token('KIS', 'OLD')
    _reset('OLD')
    sm._last_reissue_at = None
    seen = []

    def fake_get(url, headers=None, params=None, timeout=None):
        seen.append(headers['authorization'])
        return EXPIRED if headers['authorization'] == 'Bearer OLD' else OK

    with mock.patch.object(sm.requests, 'get', side_effect=fake_get), \
            mock.patch.object(sm.requests, 'post', return_value=FakeRes(200, {"access_token": "NEW"})) as post, \
            mock.patch.object(sm.time, 'sleep'):
        result = sm.fetch_ranking_preview('/x', 'TR', {})
    assert result == {"output": [{"a": 1}]}, result
    assert seen == ['Bearer OLD', 'Bearer NEW']
    assert post.call_count == 1
    assert db_manager.get_api_token('KIS') == 'NEW'


def test_ensure_reloads_when_day_changed():
    db_manager.save_api_token('KIS', 'TODAY')
    _reset('YESTERDAY', date='2000-01-01')
    with mock.patch.object(sm.requests, 'post') as post:
        sm.ensure_access_token()
    assert sm.ACCESS_TOKEN == 'TODAY'
    post.assert_not_called()


if __name__ == '__main__':
    try:
        for name, fn in list(globals().items()):
            if name.startswith('test_') and callable(fn):
                fn()
                print(f'✅ {name}')
    finally:
        os.unlink(_tmp.name)
