"""배당결정 공시에서 시가배당률 뽑기 검증 — app/core/dart_dividend.py, 공시 알림의 시가배당률 하한.

본문 견본(tests/fixtures/dart_dividend_viewer.html)은 2026-12-17 누보 '현금ㆍ현물배당결정'
(DART 뷰어 응답, EUC-KR)의 표 구조를 그대로 옮긴 것. 실제 DART 는 부르지 않고 DB 는 임시 파일.
실행: python tests/test_dart_dividend.py
"""
import os
import sys
import tempfile
from datetime import datetime

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

from app.utils import db_manager


def _fresh_db():
    tmp = tempfile.NamedTemporaryFile(suffix='.db', delete=False)
    tmp.close()
    db_manager.DB_PATH = tmp.name


_fresh_db()
from app.core import dart_dividend as dv  # noqa: E402
from app.core import dart_disclosure as dd  # noqa: E402

FIXTURE = open(os.path.join(os.path.dirname(__file__), 'fixtures', 'dart_dividend_viewer.html'), encoding='utf-8').read()
NOW = datetime(2026, 12, 17, 16, 30)


def _item(no, name='누보', code='332290', report='현금ㆍ현물배당결정', cls='K', dt='20261217'):
    return dd.normalize_item({'rcept_no': no, 'rcept_dt': dt, 'corp_code': '0' + no[-7:], 'corp_name': name,
                              'corp_cls': cls, 'stock_code': code, 'report_nm': report, 'flr_nm': name, 'rm': '코'})


def test_is_dividend_decision():
    assert dv.is_dividend_decision('현금ㆍ현물배당결정')
    assert dv.is_dividend_decision('[기재정정]현금ㆍ현물배당결정')
    assert not dv.is_dividend_decision('현금ㆍ현물배당을위한주주명부폐쇄(기준일)결정')
    assert not dv.is_dividend_decision('현금ㆍ현물배당결정(자회사의 주요경영사항)')
    assert not dv.is_dividend_decision('주식배당결정')
    assert not dv.is_dividend_decision('기타경영사항(자율공시) (배당기준일 안내)')


def test_parse_fixture_from_euc_kr():
    doc = dv._decode(FIXTURE.encode('cp949'))
    info = dv.parse_dividend(doc)
    assert info == {'dividend_type': '결산배당', 'dividend_kind': '현금배당', 'dps': 75.0, 'yield_pct': 1.77,
                    'total_amount': 595296900.0, 'record_date': '2026-12-31', 'pay_date': '2027-05-31'}, info
    assert dv.format_dividend(info) == '시가배당률 1.77% · 1주 75원 · 기준일 2026-12-31 (결산배당)'


def test_parse_variants_and_correction_last_wins():
    # '시가배당율' 표기, 천 단위 쉼표, 정정표(정정전/정정후)가 앞에 있고 전체 서식이 뒤에 다시 나옴
    doc = '''<table><tr><td>정정항목</td><td>정정전</td><td>정정후</td></tr>
    <tr><td>4. 시가배당율(%)</td><td>7.5</td><td>7.9</td></tr></table>
    <table><tr><td>1. 배당구분</td><td>결산배당</td></tr>
    <tr><td rowspan="2">3. 1주당 배당금(원)</td><td>보통주식</td><td>18,000</td></tr><tr><td>종류주식</td><td>18,050</td></tr>
    <tr><td rowspan="2">4. 시가배당율(%)</td><td>보통주식</td><td>7.9</td></tr><tr><td>종류주식</td><td>8.1</td></tr>
    <tr><td>6. 배당기준일</td><td>2026년 12월 31일</td></tr></table>'''
    info = dv.parse_dividend(doc)
    assert info['dps'] == 18000 and info['yield_pct'] == 7.9 and info['record_date'] == '2026-12-31', info
    # 숫자가 '-' 면 None
    assert dv.parse_dividend('<tr><td>4. 시가배당률(%)</td><td>보통주식</td><td>-</td></tr>')['yield_pct'] is None


class _Res:
    def __init__(self, text, enc='cp949'):
        self.status_code, self.content = 200, text.encode(enc)


class _Session:
    def __init__(self):
        self.calls = []

    def get(self, url, params=None, headers=None, timeout=None):
        self.calls.append((url, params))
        if url.endswith('main.do'):
            return _Res('<script>viewDoc("20261217900449", "1", "0","0","0","HTML","");'
                        'viewDoc("20261217900530", "11711855", "0", "0", "0", "HTML", "");</script>')
        return _Res(FIXTURE)


def test_fetch_document_finds_dcm_no():
    s = _Session()
    doc = dv.fetch_dividend_document('20261217900530', session=s)
    assert dv.parse_dividend(doc)['yield_pct'] == 1.77
    assert s.calls[1][1]['dcmNo'] == '11711855' and s.calls[1][1]['rcpNo'] == '20261217900530'


def test_process_pending_and_retry_limit():
    _fresh_db()
    db_manager.save_dart_disclosures([
        _item('20261217900530'),
        _item('20261217900449', report='현금ㆍ현물배당을위한주주명부폐쇄(기준일)결정'),  # 대상 아님
        _item('20261217800431', name='키움증권', code='039490', cls='Y'),
        _item('20261201800001', name='오래된', code='111111', dt='20261201'),         # 7일 지남
    ])
    docs = {'20261217900530': FIXTURE}
    fetched = []

    def fetch(no):
        fetched.append(no)
        if no not in docs:
            raise RuntimeError('HTTP 500')
        return docs[no]

    assert dv.process_pending_dividends(now=NOW, fetch=fetch, gap_sec=0) == 1
    assert sorted(fetched) == ['20261217800431', '20261217900530']
    got = db_manager.get_dart_dividends(['20261217900530', '20261217800431'])
    assert list(got) == ['20261217900530'] and got['20261217900530']['yield_pct'] == 1.77
    # 실패한 키움은 3번까지만 다시 시도
    for _ in range(5):
        dv.process_pending_dividends(now=NOW, fetch=fetch, gap_sec=0)
    assert fetched.count('20261217800431') == dv.MAX_ATTEMPTS
    assert fetched.count('20261217900530') == 1  # 읽은 건 다시 안 읽음


def test_query_dividends_sorted_with_min():
    _fresh_db()
    db_manager.save_dart_disclosures([_item('20261217900530'), _item('20261217800431', name='키움증권', code='039490', cls='Y'),
                                      _item('20261216800001', name='모름', code='222222')])
    db_manager.save_dart_dividend('20261217900530', {'yield_pct': 1.77, 'dps': 75})
    db_manager.save_dart_dividend('20261217800431', {'yield_pct': 7.9, 'dps': 18000})
    db_manager.save_dart_dividend('20261216800001', {'yield_pct': None, 'dps': 100})
    q = db_manager.query_dart_dividends
    assert [r['corp_name'] for r in q(date_from='20261201', date_to='20261231')] == ['키움증권', '누보', '모름']
    assert [r['corp_name'] for r in q(date_from='20261201', date_to='20261231', min_yield=5)] == ['키움증권']
    assert [r['corp_name'] for r in q(date_from='20261201', date_to='20261231', markets=['K'])] == ['누보', '모름']


def test_alert_min_yield_rule_and_message():
    _fresh_db()
    db_manager.save_dart_disclosures([_item('20261217000001', name='기존', code='000001', report='기업설명회')])
    db_manager.add_dart_alert_rule(min_yield=5)
    db_manager.add_dart_alert_rule(keywords='기업설명회')
    pages = [[{'rcept_no': '20261217800431', 'rcept_dt': '20261217', 'corp_name': '키움증권', 'corp_cls': 'Y',
               'stock_code': '039490', 'report_nm': '현금ㆍ현물배당결정', 'flr_nm': '키움증권', 'rm': '유'},
              {'rcept_no': '20261217900530', 'rcept_dt': '20261217', 'corp_name': '누보', 'corp_cls': 'K',
               'stock_code': '332290', 'report_nm': '현금ㆍ현물배당결정', 'flr_nm': '누보', 'rm': '코'},
              {'rcept_no': '20261217000001', 'rcept_dt': '20261217', 'corp_name': '기존', 'corp_cls': 'Y',
               'stock_code': '000001', 'report_nm': '기업설명회', 'flr_nm': '기존', 'rm': ''}]]
    kiwoom = FIXTURE.replace('>75<', '>18,000<').replace('>1.77<', '>7.9<')
    docs = {'20261217800431': kiwoom, '20261217900530': FIXTURE}
    sent = []
    res = dd.collect_dart_disclosures(now=NOW, fetch_page=lambda p: {'list': pages[p - 1] if p <= len(pages) else [], 'total_page': 1},
                                      notify=sent.append, dividend_fetch=docs.get)
    assert res['alerted'] == 1, res  # 키움(7.9%)만. 누보(1.77%)는 하한 미달, 기존 공시는 새 공시가 아님
    assert '키움증권' in sent[0] and '시가배당률 7.9%' in sent[0] and '1주 18,000원' in sent[0] and '누보' not in sent[0]
    assert '시가배당률≥5%' in sent[0]
    # 하한 규칙은 배당결정이 아니면 안 맞는다
    assert not dd.rule_matches({'min_yield': 5}, {'report_nm': '기업설명회', 'dividend': {'yield_pct': 9}})
    assert dd.rule_matches({'stock_code': '039490', 'min_yield': 5},
                           {'report_nm': '현금ㆍ현물배당결정', 'stock_code': '039490', 'dividend': {'yield_pct': 7.9}})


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
