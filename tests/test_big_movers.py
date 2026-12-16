"""급등·급락(±20% 이상) 종목 추리기 검증 — /top-gainers 의 "급등·급락" 탭.

실제 KIS 는 부르지 않는다 — fetch_fluctuation_ranking 을 가짜로 바꾸고, DB 는 임시 파일을 쓴다.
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


def _row(code, name, rate):
    return {'stck_shrn_iscd': code, 'hts_kor_isnm': name, 'prdy_ctrt': str(rate),
            'stck_prpr': '10000', 'acml_vol': '12345'}


# 시장·정렬별 가짜 순위 응답 (등락률순 정렬된 상태로 온다고 가정)
FAKE = {
    ('0001', '0'): [_row('000001', '코스피급등A', 29.9), _row('000002', '코스피급등B', 20.0), _row('000003', '코스피보통', 12.1)],
    ('1001', '0'): [_row('100001', '코스닥급등', 25.5), _row('100002', '코스닥보통', 19.99)],
    ('0001', '1'): [_row('000009', '코스피급락', -21.3), _row('000008', '코스피약세', -8.0)],
    ('1001', '1'): [_row('100009', '코스닥급락A', -29.8), _row('100008', '코스닥급락B', -20.0)],  # 끝까지 기준 넘음
}


def fake_fetch(input_iscd='0000', rank_sort_cls_code='0', max_count=100, max_retries=2):
    assert max_count == 100, "급등·급락은 시장별 최대 100건까지 받아야 한다"
    return {'output': [dict(r) for r in FAKE[(input_iscd, rank_sort_cls_code)]]}


def test_filter_threshold_and_truncated():
    hit, truncated = sm.filter_big_movers(FAKE[('0001', '0')], 20, 'up')
    assert [r['stck_shrn_iscd'] for r in hit] == ['000001', '000002']  # 정확히 20.0 은 포함
    assert truncated is False
    hit, truncated = sm.filter_big_movers(FAKE[('1001', '1')], 20, 'down')
    assert [r['stck_shrn_iscd'] for r in hit] == ['100009', '100008']
    assert truncated is True  # 받아 온 순위 끝까지 기준을 넘음 → 더 있을 수 있음
    hit, truncated = sm.filter_big_movers([], 20, 'up')
    assert hit == [] and truncated is False


def test_fetch_big_movers_merges_markets():
    with mock.patch.object(sm, 'fetch_fluctuation_ranking', side_effect=fake_fetch):
        res = sm.fetch_big_movers(min_rate=20)
    assert [r['hts_kor_isnm'] for r in res['up']] == ['코스피급등A', '코스닥급등', '코스피급등B']
    assert [r['hts_kor_isnm'] for r in res['down']] == ['코스닥급락A', '코스피급락', '코스닥급락B']
    assert [r['data_rank'] for r in res['up']] == ['1', '2', '3']
    assert res['up'][1]['market'] == '코스닥'
    assert res['truncated'] == {'up': False, 'down': True}
    assert res['errors'] == []


def test_partial_and_total_failure():
    def half(input_iscd='0000', rank_sort_cls_code='0', **kw):
        if input_iscd == '1001':
            return {'error': '기간이 만료된 token 입니다.'}
        return fake_fetch(input_iscd, rank_sort_cls_code, **kw)

    with mock.patch.object(sm, 'fetch_fluctuation_ranking', side_effect=half):
        res = sm.fetch_big_movers(min_rate=20)
    assert len(res['up']) == 2 and len(res['down']) == 1
    assert len(res['errors']) == 2 and all('코스닥' in e for e in res['errors'])

    with mock.patch.object(sm, 'fetch_fluctuation_ranking', return_value={'error': '네트워크'}):
        res = sm.fetch_big_movers(min_rate=20)
    assert 'error' in res


def test_api_endpoint():
    from app.api import server
    client = server.app.test_client()
    with client.session_transaction() as s:  # 잠금이 켜져 있어도 통과하도록 로그인 세션을 심는다
        s['logged_in'] = True
    with mock.patch.object(server, 'fetch_big_movers') as m:
        m.return_value = {'up': [], 'down': [], 'truncated': {'up': False, 'down': False}, 'errors': []}
        r = client.get('/api/top-gainers/big-movers?min_rate=50')
    assert r.status_code == 200, r.status_code
    body = r.get_json()
    assert body['min_rate'] == 30.0  # 가격제한폭 ±30% 로 잘린다
    m.assert_called_with(min_rate=30.0)


if __name__ == '__main__':
    for name, fn in list(globals().items()):
        if name.startswith('test_') and callable(fn):
            fn()
            print(f'✅ {name}')
    print('모두 통과')
