"""종목 시장·업종 표(app/core/stock_class.py) 검증 — 토스 API 는 부르지 않고 가짜 응답을 쓴다. DB 는 임시 파일."""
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

from app.core import stock_class as sc  # noqa: E402

SECTORS = [
    {'sectorId': '1', 'name': 'IT', 'depth': 0, 'parentSectorId': None},
    {'sectorId': '2', 'name': '헬스케어', 'depth': 0, 'parentSectorId': None},
    {'sectorId': '10', 'name': '소프트웨어와서비스', 'depth': 1, 'parentSectorId': '1'},
    {'sectorId': '100', 'name': '소프트웨어', 'depth': 2, 'parentSectorId': '10'},
    {'sectorId': '200', 'name': '생명과학도구및서비스', 'depth': 2, 'parentSectorId': '2'},
]
# 상위 섹터에는 하위 섹터 종목이 모두 들어 있다
MEMBERS = {'1': ['000010', '000020', '000030'], '10': ['000010', '000020'], '100': ['000010'],
           '2': ['000010', '000040'], '200': ['000010', '000040']}


def fake_get(path, params=None, account_seq=None, fail=()):
    if path == '/api/v1/sectors':
        return {'result': {'sectors': SECTORS}}
    if path == '/api/v1/stocks/all':
        return {'result': [{'symbol': c} for c in
                           (['000010', '000015', '000020'] if params['market'] == 'KOSPI' else ['000030', '000040'])]}
    sid = path.split('/')[4]
    assert params == {'marketCountry': 'KR'}
    return None if sid in fail else {'result': {'stocks': [{'symbol': c} for c in MEMBERS[sid]]}}


def _collect(fail=()):
    with mock.patch.object(sc.toss_client, '_get', lambda *a, **k: fake_get(*a, **k, fail=fail)), \
            mock.patch.object(sc.time, 'sleep'):
        return sc.collect_stock_class()


def test_keeps_deepest_sector_per_branch():
    got = sc.build_stock_sectors(SECTORS, MEMBERS)
    assert got['000010'] == ['소프트웨어', '생명과학도구및서비스']  # 갈래가 둘이면 둘 다
    assert got['000020'] == ['소프트웨어와서비스']  # 소분류가 없으면 중분류
    assert got['000030'] == ['IT']


def test_failed_sector_keeps_market_and_old_sectors():
    try:
        _collect(fail=('200',))
        raise AssertionError('섹터 조회 실패인데 예외가 없음')
    except RuntimeError as e:
        assert '200' in str(e)
    assert db_manager.get_stock_class_map()['000010'] == {'market': '코스피', 'sectors': []}
    assert db_manager.get_stock_class_updated_at() is None  # 업종까지 받아야 갱신으로 친다

    assert _collect() == 4
    assert db_manager.get_stock_class_updated_at()
    try:
        _collect(fail=('200',))
    except RuntimeError:
        pass
    assert db_manager.get_stock_class_map()['000040'] == {'market': '코스닥', 'sectors': ['생명과학도구및서비스']}


def test_attach():
    _collect()
    rows = sc.attach_stock_class([{'code': '000010'}, {'code': '000015'}, {'code': '999990', 'market': '코스닥'}, {'code': None}])
    assert rows[0]['market'] == '코스피' and rows[0]['sectors'][0] == '소프트웨어'
    assert rows[1]['sectors'] == rows[0]['sectors']  # 우선주는 보통주 업종
    assert rows[2] == {'code': '999990', 'market': '코스닥', 'sectors': []}  # 표에 없으면 조회 때 시장값 유지
    assert rows[3]['market'] == '' and rows[3]['sectors'] == []


if __name__ == '__main__':
    try:
        for name, fn in list(globals().items()):
            if name.startswith('test_') and callable(fn):
                fn()
                print('  통과 ', name)
        print('\n모두 통과')
    finally:
        os.unlink(_tmp.name)
