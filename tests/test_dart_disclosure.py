"""DART 공시 수집·조회 검증 — app/core/dart_disclosure.py, db_manager 의 dart_disclosure 함수.

실제 OpenDART 는 부르지 않는다 — 페이지 응답을 가짜로 주입하고, DB 는 임시 파일을 쓴다.
실행: python tests/test_dart_disclosure.py
"""
import os
import sys
import tempfile
from datetime import datetime
from unittest import mock

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

from app.utils import db_manager


def _fresh_db():
    tmp = tempfile.NamedTemporaryFile(suffix='.db', delete=False)
    tmp.close()
    db_manager.DB_PATH = tmp.name
    return tmp.name


_fresh_db()
from app.core import dart_disclosure as dd  # noqa: E402


def _item(no, dt='20261217', name='테스트', cls='K', code='123456', report='단일판매ㆍ공급계약체결', rm='코'):
    return {'rcept_no': no, 'rcept_dt': dt, 'corp_code': '00' + no[-6:], 'corp_name': name, 'corp_cls': cls,
            'stock_code': code, 'report_nm': report, 'flr_nm': name, 'rm': rm}


class FakePages:
    """page_no → list. 호출된 페이지 번호를 기록한다."""
    def __init__(self, pages):
        self.pages = pages
        self.calls = []

    def __call__(self, page_no):
        self.calls.append(page_no)
        items = self.pages[page_no - 1] if page_no <= len(self.pages) else []
        return {'list': items, 'total_page': len(self.pages)}


NOW = datetime(2026, 12, 17, 10, 0)


def test_first_run_backfills_and_stores():
    _fresh_db()
    fake = FakePages([[_item('20261217000003'), _item('20261217000002')], [_item('20261216000001', dt='20261216')]])
    with mock.patch.object(dd.Config, 'DART_API_KEY', 'x'):
        res = dd.collect_dart_disclosures(now=NOW, fetch_page=fake)
    assert res['bgn_de'] == '20261214'  # 비어 있으면 FIRST_RUN_DAYS(3일) 거슬러
    assert res['inserted'] == 3 and fake.calls == [1, 2]
    assert db_manager.get_dart_latest_rcept_dt() == '20261217'


def test_incremental_stops_when_page_has_nothing_new():
    _fresh_db()
    db_manager.save_dart_disclosures([dd.normalize_item(_item('20261217000002')), dd.normalize_item(_item('20261217000001'))])
    fake = FakePages([
        [_item('20261217000004'), _item('20261217000003')],   # 새 공시
        [_item('20261217000002'), _item('20261217000001')],   # 이미 있음 → 여기서 멈춤
        [_item('20261216000009', dt='20261216')],             # 안 읽혀야 함
    ])
    res = dd.collect_dart_disclosures(now=NOW, fetch_page=fake)
    assert res['bgn_de'] == '20261217'  # 마지막 접수일부터
    assert fake.calls == [1, 2], fake.calls
    assert res['inserted'] == 2


def test_full_reads_all_pages_and_prunes_old():
    _fresh_db()
    db_manager.save_dart_disclosures([dd.normalize_item(_item('20261001000001', dt='20261001')),
                                      dd.normalize_item(_item('20261217000001'))])
    fake = FakePages([[_item('20261217000001')], [_item('20261217000000')]])
    res = dd.collect_dart_disclosures(full=True, now=NOW, fetch_page=fake)
    assert res['bgn_de'] == '20261217'  # 오늘치만 다시 훑는다
    assert fake.calls == [1, 2]  # 첫 페이지가 전부 기존이어도 계속 읽음
    assert res['inserted'] == 1
    left = db_manager.query_dart_disclosures(date_from='20260101', date_to='20261231')
    assert [r['rcept_no'] for r in left['rows']] == ['20261217000001', '20261217000000']  # 60일 지난 행 삭제


def test_missing_key_raises():
    with mock.patch.object(dd.Config, 'DART_API_KEY', ''):
        try:
            dd.collect_dart_disclosures(now=NOW)
        except dd.DartApiError as e:
            assert 'DART_API_KEY' in str(e)
        else:
            raise AssertionError('키가 없으면 실패해야 한다')


class _Res:
    def __init__(self, body, status_code=200):
        self._body, self.status_code = body, status_code

    def json(self):
        return self._body


class _Session:
    def __init__(self, res):
        self.res, self.params = res, None

    def get(self, url, params=None, timeout=None):
        self.params = params
        return self.res


def test_fetch_list_page_status_handling():
    s = _Session(_Res({'status': '013', 'message': '조회된 데이타가 없습니다.'}))
    assert dd.fetch_list_page('k', '20261217', '20261217', 1, session=s)['list'] == []
    assert s.params['page_count'] == 100 and s.params['sort_mth'] == 'desc'
    for status, word in (('020', '요청 제한'), ('011', '인증키')):
        try:
            dd.fetch_list_page('k', '20261217', '20261217', 1, session=_Session(_Res({'status': status})))
        except dd.DartApiError as e:
            assert word in str(e), str(e)
        else:
            raise AssertionError(status)
    try:
        dd.fetch_list_page('k', '20261217', '20261217', 1, session=_Session(_Res({}, status_code=503)))
    except dd.DartApiError as e:
        assert '503' in str(e)


def test_query_filters():
    _fresh_db()
    rows = [
        _item('20261217000005', name='삼성전자', cls='Y', code='005930', report='[기재정정]단일판매ㆍ공급계약체결', rm='유'),
        _item('20261217000004', name='에코프로', cls='K', code='086520', report='유상증자결정', rm='코'),
        _item('20261217000003', name='비상장회사', cls='E', code='', report='감사보고서제출', rm=''),
        _item('20261217000002', name='100%_회사', cls='K', code='111111', report='전환사채권발행결정', rm='코'),
        _item('20261216000001', dt='20261216', name='어제회사', cls='Y', code='222222', report='유상증자결정', rm='유'),
    ]
    db_manager.save_dart_disclosures([dd.normalize_item(r) for r in rows])
    q = db_manager.query_dart_disclosures
    nos = lambda res: [r['rcept_no'][-1] for r in res['rows']]  # noqa: E731

    assert nos(q(date_from='20261217', date_to='20261217')) == ['5', '4', '3', '2']
    assert nos(q(date_from='20261217', date_to='20261217', markets=['Y', 'K'])) == ['5', '4', '2']
    assert nos(q(date_from='20261216', date_to='20261217', keywords='유상증자, 전환사채')) == ['4', '2', '1']
    assert nos(q(date_from='20261217', date_to='20261217', exclude='정정')) == ['4', '3', '2']
    assert nos(q(date_from='20261217', date_to='20261217', company='005930')) == ['5']
    assert nos(q(date_from='20261217', date_to='20261217', company='에코')) == ['4']
    assert nos(q(date_from='20261217', date_to='20261217', company='100%')) == ['2']  # LIKE 특수문자 이스케이프
    res = q(date_from='20261217', date_to='20261217', limit=2, offset=1)
    assert res['total'] == 4 and nos(res) == ['4', '3']
    # 빈 종목코드는 None 으로 저장 — 화면에서 링크를 안 만든다
    assert q(company='비상장')['rows'][0]['stock_code'] is None


def test_health_rule_registered():
    from app.core import health
    rule = next(r for r in health.FRESHNESS_RULES if r['key'] == 'dart_disclosure')
    assert rule['table'] == 'dart_disclosure' and rule['process'] == 'stock-bot'
    latest = '20261217'
    assert health.judge_freshness(rule, latest, datetime(2026, 12, 17, 10, 0))['status'] == 'ok'
    assert health.judge_freshness(rule, '20261216', datetime(2026, 12, 17, 10, 0))['status'] == 'stale'
    assert health.judge_freshness(rule, '20261216', datetime(2026, 12, 17, 9, 0))['status'] == 'ok'  # 9:30 전


# ── 종목 하나 조회 ────────────────────────────────────────

def _corp_zip(entries):
    import io, zipfile
    xml = '<?xml version="1.0" encoding="UTF-8"?><result>' + ''.join(
        f'<list><corp_code>{c}</corp_code><corp_name>{n}</corp_name><stock_code>{s}</stock_code>'
        f'<modify_date>20261201</modify_date></list>' for c, n, s in entries) + '</result>'
    buf = io.BytesIO()
    with zipfile.ZipFile(buf, 'w') as zf:
        zf.writestr('CORPCODE.xml', xml.encode('utf-8'))
    return buf.getvalue()


CORPS = [('00126380', '삼성전자', '005930'), ('00164779', '삼성SDI', '006400'),
         ('00149655', '삼성물산', '028260'), ('00999999', '비상장삼성', ' ')]


def test_corp_codes_parse_refresh_and_resolve():
    _fresh_db()
    n = dd.refresh_corp_codes(now=NOW, download=lambda: _corp_zip(CORPS))
    assert n == 3  # 종목코드 없는 회사는 뺀다
    # 20시간 안에는 다시 받지 않는다
    assert dd.refresh_corp_codes(now=NOW, download=lambda: (_ for _ in ()).throw(AssertionError('받으면 안 됨'))) == 0
    corp, _ = dd.resolve_company('005930')
    assert corp['corp_code'] == '00126380'
    corp, _ = dd.resolve_company('삼성전자')
    assert corp['stock_code'] == '005930'
    corp, cands = dd.resolve_company('삼성')
    assert corp is None and len(cands) == 3  # 여러 개면 정하지 않는다
    assert cands[0]['corp_name'] in ('삼성SDI', '삼성물산', '삼성전자')
    corp, _ = dd.resolve_company('SDI')
    assert corp['stock_code'] == '006400'  # 후보가 하나면 그 회사
    try:
        dd.parse_corp_code_zip('{"status":"010","message":"등록되지 않은 키"}'.encode())
    except dd.DartApiError as e:
        assert '010' in str(e)
    else:
        raise AssertionError('zip 이 아니면 실패해야 한다')


def test_search_falls_back_to_collected_disclosures():
    _fresh_db()
    db_manager.save_dart_disclosures([dd.normalize_item(_item('20261217000001', name='모아둔회사', code='333333'))])
    corp, _ = dd.resolve_company('모아둔')
    assert corp and corp['stock_code'] == '333333'


def test_company_fetch_pages_cache_and_filter():
    dd._company_cache.clear()
    fake = FakePages([[_item('20261217000002', report='유상증자결정')], [_item('20261101000001', dt='20261101', report='[기재정정]유상증자결정')]])
    res = dd.fetch_company_disclosures('00126380', days=365, now=NOW, fetch_page=fake)
    assert len(res['rows']) == 2 and res['bgn_de'] == '20251217' and not res['cached']
    again = dd.fetch_company_disclosures('00126380', days=365, now=NOW, fetch_page=fake)
    assert again['cached'] and fake.calls == [1, 2]  # 두 번째는 캐시
    assert [r['rcept_no'] for r in dd.filter_company_rows(res['rows'], '유상증자', '정정')] == ['20261217000002']


# ── 알림 규칙 ─────────────────────────────────────────────

def test_rule_matching():
    row = dd.normalize_item(_item('1', code='005930', report='[기재정정]단일판매ㆍ공급계약체결'))
    assert dd.rule_matches({'stock_code': '005930'}, row)
    assert not dd.rule_matches({'stock_code': '000660'}, row)
    assert dd.rule_matches({'keywords': '유상증자, 공급계약'}, row)
    assert dd.rule_matches({'stock_code': '005930', 'keywords': '공급계약'}, row)
    assert not dd.rule_matches({'stock_code': '005930', 'keywords': '유상증자'}, row)
    assert not dd.rule_matches({'keywords': '공급계약', 'exclude': '정정'}, row)
    assert not dd.rule_matches({}, row)  # 종목도 키워드도 없으면 아무것도 안 건다


def test_collect_sends_alert_only_for_new_matching_rows():
    _fresh_db()
    db_manager.save_dart_disclosures([dd.normalize_item(_item('20261217000001', name='삼성전자', code='005930'))])
    r1 = db_manager.add_dart_alert_rule(stock_code='005930', corp_name='삼성전자')
    r2 = db_manager.add_dart_alert_rule(keywords='유상증자')
    off = db_manager.add_dart_alert_rule(keywords='합병')
    db_manager.set_dart_alert_rule_enabled(off, False)
    fake = FakePages([[
        _item('20261217000004', name='삼성전자', code='005930', report='유상증자결정'),   # 규칙 2개 → 한 번만
        _item('20261217000003', name='에코프로', code='086520', report='회사합병결정'),     # 꺼진 규칙
        _item('20261217000002', name='LG', code='003550', report='기업설명회'),            # 안 맞음
        _item('20261217000001', name='삼성전자', code='005930'),                            # 이미 있던 공시
    ]])
    sent = []
    res = dd.collect_dart_disclosures(now=NOW, fetch_page=fake, notify=sent.append)
    assert res['inserted'] == 3 and res['alerted'] == 1
    assert len(sent) == 1 and '유상증자결정' in sent[0] and '회사합병' not in sent[0] and '20261217000004' in sent[0]
    rules = {r['id']: r for r in db_manager.get_dart_alert_rules()}
    assert rules[r1]['match_count'] == 1 and rules[r2]['match_count'] == 1 and rules[off]['match_count'] == 0
    assert rules[r1]['last_matched_at'] == '2026-12-17 10:00:00'


def test_first_run_does_not_alert():
    _fresh_db()
    db_manager.add_dart_alert_rule(keywords='공급계약')
    sent = []
    res = dd.collect_dart_disclosures(now=NOW, fetch_page=FakePages([[_item('20261217000001')]]), notify=sent.append)
    assert res['inserted'] == 1 and res['alerted'] == 0 and sent == []


def test_alert_message_caps_items():
    rows = [(dd.normalize_item(_item(f'2026121700{i:04d}', report='공급계약')), [{'keywords': '공급계약'}]) for i in range(25)]
    msg = dd.build_alert_message(rows)
    assert msg.count('\n• ') == dd.ALERT_MAX_ITEMS and '외 5건' in msg


if __name__ == '__main__':
    tests = [(n, f) for n, f in list(globals().items()) if n.startswith('test_') and callable(f)]
    failed = []
    for name, fn in tests:
        try:
            fn()
            print(f'✅ {name}')
        except Exception as e:
            failed.append(name)
            print(f'❌ {name}: {e!r}')
    print(f'{len(tests) - len(failed)}/{len(tests)} 통과')
    sys.exit(1 if failed else 0)
