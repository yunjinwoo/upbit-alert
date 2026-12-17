"""배당결정 공시에서 시가배당률 뽑기 — '현금ㆍ현물배당결정' 본문을 읽어 dart_dividend 에 저장한다.

왜 본문을 읽는가:
  - 공시 목록(list.json)에는 공시명만 있고 숫자가 없다. OpenDART 의 배당 API(alotMatter)는
    사업·반기·분기보고서 기준이라 새로 결정된 배당(특히 결산배당 예고)은 몇 달 뒤에나 나온다.
  - 배당결정은 거래소 서식(XForms)이라 표 구조가 늘 같다:
        3. 1주당 배당금(원) | 보통주식 | 75        (다음 줄: 종류주식 | -)
        4. 시가배당률(%)    | 보통주식 | 1.77
        6. 배당기준일       | 2026-12-31
    그래서 행 라벨로 찾으면 된다(서식에 따라 '시가배당율'로도 쓴다).

본문은 DART 뷰어(dsaf001/main.do → report/viewer.do)에서 받는다. 2026-12-17 실제 공시(누보, 키움증권)로
구조를 확인했다. 응답은 EUC-KR. 공시 하나에 요청 2번이라 새 배당결정에만 부르고 사이에 잠깐 쉰다.

'(자회사의 주요경영사항)' 은 자회사 배당이라 모회사 주가 기준 시가배당률이 아니어서 뺀다.
정정 공시는 정정표 뒤에 전체 서식이 다시 나오므로 같은 라벨은 뒤에 나온 값을 쓴다.
"""
import html as html_lib
import re
import time
from datetime import datetime, timedelta

import requests

from app.utils.db_manager import get_pending_dart_dividends, save_dart_dividend
from app.utils.logger import get_logger

logger = get_logger()

DART_MAIN_URL = 'https://dart.fss.or.kr/dsaf001/main.do'
DART_VIEWER_URL = 'https://dart.fss.or.kr/report/viewer.do'
REQUEST_TIMEOUT = 10
REQUEST_GAP_SEC = 0.5       # 공시 사이 쉬는 시간 — DART 웹을 몰아서 두드리지 않는다
PENDING_LOOKBACK_DAYS = 7   # 이 기간 안의 배당결정만 (다시) 읽는다
PENDING_LIMIT = 30          # 한 번에 읽을 최대 공시 수
MAX_ATTEMPTS = 3            # 못 읽은 공시는 이 횟수까지만 다시 시도
HEADERS = {'User-Agent': 'Mozilla/5.0 (compatible; upbit-alert)'}


def is_dividend_decision(report_nm: str) -> bool:
    """'현금ㆍ현물배당결정'(정정 포함). 주주명부폐쇄(기준일)결정·주식배당결정·자회사 배당은 아니다."""
    name = report_nm or ''
    return '배당결정' in name and '현금' in name and '주주명부' not in name and '자회사' not in name


_TR_RE = re.compile(r'<tr\b[^>]*>(.*?)</tr>', re.I | re.S)
_CELL_RE = re.compile(r'<(td|th|te|tu)\b[^>]*>(.*?)</\1>', re.I | re.S)
_TAG_RE = re.compile(r'<[^>]+>')


def _text(fragment: str) -> str:
    return re.sub(r'\s+', ' ', html_lib.unescape(_TAG_RE.sub(' ', fragment))).strip()


def table_rows(doc: str) -> list:
    """HTML/XML 본문 → [[칸 글자, ...], ...] (TD/TH 와 DART XML 의 TE/TU 모두)."""
    rows = []
    for tr in _TR_RE.findall(doc):
        cells = [_text(c[1]) for c in _CELL_RE.findall(tr)]
        if cells:
            rows.append(cells)
    return rows


def _number(text):
    """'18,000' → 18000.0, '1.77' → 1.77, '-'·빈칸·글자 → None."""
    t = (text or '').replace(',', '').replace('%', '').strip()
    try:
        return float(t)
    except ValueError:
        return None


def _date(text):
    m = re.search(r'(\d{4})[-.년\s]+(\d{1,2})[-.월\s]+(\d{1,2})', text or '')
    return f'{m.group(1)}-{int(m.group(2)):02d}-{int(m.group(3)):02d}' if m else None


_SUB_LABELS = ('보통주', '종류주', '우선주')


def _labeled_rows(rows: list):
    """rowspan 으로 라벨이 빠진 줄(종류주식 | -)에 앞 줄 라벨을 채워 (라벨, 구분, 값) 으로 돌려준다."""
    prev_label = None
    for cells in rows:
        if len(cells) >= 3:
            label, sub, value = cells[0], cells[1], cells[-1]
        elif len(cells) == 2 and prev_label and cells[0].startswith(_SUB_LABELS):
            label, sub, value = prev_label, cells[0], cells[1]
        elif len(cells) == 2:
            label, sub, value = cells[0], '', cells[1]
        else:
            continue
        prev_label = label
        yield label, sub, value


def parse_dividend(doc: str) -> dict:
    """배당결정 본문 → {dividend_type, dividend_kind, dps, yield_pct, total_amount, record_date, pay_date}.
    보통주 값만 본다. 못 찾은 값은 None."""
    out = {'dividend_type': None, 'dividend_kind': None, 'dps': None, 'yield_pct': None,
           'total_amount': None, 'record_date': None, 'pay_date': None}
    for label, sub, value in _labeled_rows(table_rows(doc)):
        key = re.sub(r'^\s*[-\d.]*\s*', '', label).replace(' ', '')
        common = sub == '' or sub.startswith('보통주')
        if key.startswith('배당구분') and value:
            out['dividend_type'] = value
        elif key.startswith('배당종류') and value:
            out['dividend_kind'] = value
        elif key.startswith('1주당배당금') and common:
            if _number(value) is not None:
                out['dps'] = _number(value)
        elif key.startswith(('시가배당률', '시가배당율')) and common:
            if _number(value) is not None:
                out['yield_pct'] = _number(value)
        elif key.startswith('배당금총액'):
            if _number(value) is not None:
                out['total_amount'] = _number(value)
        elif key.startswith('배당기준일'):
            out['record_date'] = _date(value) or out['record_date']
        elif key.startswith('배당금지급예정일'):
            out['pay_date'] = _date(value) or out['pay_date']
    return out


def _decode(content: bytes) -> str:
    head = content[:600].decode('ascii', errors='ignore').lower()
    enc = 'utf-8' if 'charset=utf-8' in head else 'cp949'  # cp949 는 euc-kr 상위 집합
    return content.decode(enc, errors='replace')


def fetch_dividend_document(rcept_no: str, session=None) -> str:
    """DART 뷰어에서 공시 본문 HTML. main.do 안의 viewDoc("접수번호", "문서번호", ...) 로 문서번호를 찾는다."""
    s = session or requests
    res = s.get(DART_MAIN_URL, params={'rcpNo': rcept_no}, headers=HEADERS, timeout=REQUEST_TIMEOUT)
    if res.status_code != 200:
        raise RuntimeError(f'공시 페이지 HTTP {res.status_code}')
    page = _decode(res.content)
    calls = re.findall(r'viewDoc\(\s*["\'](\d{14})["\']\s*,\s*["\'](\d+)["\']', page)
    dcm_no = next((d for r, d in calls if r == rcept_no), calls[0][1] if calls else None)
    if not dcm_no:
        raise RuntimeError('문서번호(dcmNo)를 찾지 못함')
    res = s.get(DART_VIEWER_URL, params={'rcpNo': rcept_no, 'dcmNo': dcm_no, 'eleId': 0, 'offset': 0,
                                         'length': 0, 'dtd': 'HTML'}, headers=HEADERS, timeout=REQUEST_TIMEOUT)
    if res.status_code != 200:
        raise RuntimeError(f'공시 본문 HTTP {res.status_code}')
    return _decode(res.content)


def process_pending_dividends(now: datetime = None, fetch=None, gap_sec: float = REQUEST_GAP_SEC) -> int:
    """아직 못 읽은 최근 배당결정 공시를 읽어 저장한다. 새로 읽은(시가배당률이나 배당금이 나온) 건수를 돌려준다.
    fetch 는 테스트 주입 지점(rcept_no → 본문)."""
    now = now or datetime.now()
    since = (now - timedelta(days=PENDING_LOOKBACK_DAYS)).strftime('%Y%m%d')
    pending = get_pending_dart_dividends(since, MAX_ATTEMPTS, limit=PENDING_LIMIT)
    if not pending:
        return 0
    session = requests.Session() if fetch is None else None
    fetch = fetch or (lambda no: fetch_dividend_document(no, session=session))
    parsed_at = now.strftime('%Y-%m-%d %H:%M:%S')
    ok = 0
    for i, row in enumerate(pending):
        if i and gap_sec:
            time.sleep(gap_sec)
        try:
            info = parse_dividend(fetch(row['rcept_no']))
            error = None if (info['yield_pct'] is not None or info['dps'] is not None) else '본문에서 배당금·시가배당률을 찾지 못함'
        except Exception as e:
            info, error = {}, str(e)[:300]
        save_dart_dividend(row['rcept_no'], info, error=error, parsed_at=parsed_at)
        if error:
            logger.warning(f"[DART] 배당 공시 읽기 실패 {row.get('corp_name')} {row['rcept_no']}: {error}")
        else:
            ok += 1
    logger.info(f'[DART] 배당결정 공시 {len(pending)}건 중 {ok}건 읽음')
    return ok


def format_dividend(info: dict) -> str:
    """알림·화면용 한 줄: '시가배당률 7.9% · 1주 18,000원 · 기준일 2026-12-31 (결산배당)'."""
    if not info:
        return ''
    parts = []
    if info.get('yield_pct') is not None:
        parts.append(f"시가배당률 {info['yield_pct']:g}%")
    if info.get('dps') is not None:
        parts.append(f"1주 {info['dps']:,.0f}원")
    if info.get('record_date'):
        parts.append(f"기준일 {info['record_date']}")
    text = ' · '.join(parts)
    if text and info.get('dividend_type'):
        text += f" ({info['dividend_type']})"
    return text
