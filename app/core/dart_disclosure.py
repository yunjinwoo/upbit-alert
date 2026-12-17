"""DART 공시 수집 — OpenDART 공시검색(list.json)으로 새 공시를 모아 dart_disclosure 테이블에 쌓는다.

왜 RSS(dart.fss.or.kr/api/todayRSS.xml)가 아니라 OpenDART 인가:
  - 최근공시 RSS 는 "최근 50건"만 준다. 장중엔 50건이 몇 분 만에 밀려나서 10분 주기로 읽으면 빠진다.
    지분·펀드 공시도 빠지고, 종목코드가 없어(제목에 회사명만) 다른 화면과 묶기 어렵다.
  - 공시검색은 기간(bgn_de~end_de)으로 전부 받을 수 있고 corp_code·stock_code·접수번호를 같이 준다.
    인증키(무료)가 필요하고 하루 2만 회 한도라 10분 주기로는 여유가 많다.

수집 방식(증분):
  - 최근 접수일부터 오늘까지를 접수일 내림차순으로 100건씩 받는다. 한 페이지에 새 접수번호가
    하나도 없으면 그 뒤는 이미 받은 것으로 보고 멈춘다(평소 1~2회 호출로 끝남).
  - 같은 접수일 안에서 순서가 섞여 늦게 끼어든 공시를 놓칠 수 있어, 하루 한 번(full=True)은
    그날 페이지를 끝까지 다시 훑는다. 그때 보관 기간이 지난 행도 지운다.
  - 주말·밤엔 수집이 안 돌지만, 다음 실행이 "마지막 접수일"부터 받아서 빈 날 없이 채운다.
"""
import io
import threading
import time
import xml.etree.ElementTree as ET
import zipfile
from datetime import datetime, timedelta

import requests

from app.config import Config
from app.utils.db_manager import (
    delete_old_dart_disclosures, get_dart_alert_rules, get_dart_corp_codes_updated_at, get_dart_latest_rcept_dt,
    record_dart_alert_matches, save_dart_corp_codes, save_dart_disclosures, search_dart_corps,
)
from app.utils.db_manager import get_dart_dividends
from app.utils.slack import send_slack_msg
from app.core.dart_dividend import format_dividend, is_dividend_decision, process_pending_dividends
from app.utils.logger import get_logger

logger = get_logger()

OPENDART_LIST_URL = 'https://opendart.fss.or.kr/api/list.json'
OPENDART_CORP_CODE_URL = 'https://opendart.fss.or.kr/api/corpCode.xml'
DART_VIEWER_URL = 'https://dart.fss.or.kr/dsaf001/main.do?rcpNo={rcept_no}'
PAGE_COUNT = 100           # list.json 페이지당 최대 건수
MAX_PAGES = 60             # 한 번 실행에서 받는 최대 페이지(3월 결산 시즌 하루치도 넉넉히 덮는다)
FIRST_RUN_DAYS = 3         # 테이블이 비어 있을 때 거슬러 받을 날 수
KEEP_DAYS = 60             # 보관 기간(일) — 하루 2천~4천 건이라 60일이면 수십만 행
REQUEST_TIMEOUT = 10

# OpenDART status — 000 정상, 013 조회된 데이터 없음(오류 아님). 나머지는 실패로 기록한다.
STATUS_OK = '000'
STATUS_NO_DATA = '013'
STATUS_MESSAGES = {
    '010': '등록되지 않은 인증키', '011': '사용할 수 없는 인증키', '012': '접근할 수 없는 IP',
    '020': '요청 제한 초과(하루 2만 회)', '100': '요청 값 오류', '800': 'DART 시스템 점검 중',
}

CORP_CLS_LABELS = {'Y': '유가', 'K': '코스닥', 'N': '코넥스', 'E': '기타'}
# rm(비고) 한 글자 표시 — 유/코/채/넥/공/연/정/철
RM_LABELS = {
    '유': '유가증권시장 공시', '코': '코스닥시장 공시', '채': '채권상장법인 공시', '넥': '코넥스시장 공시',
    '공': '공정위 공시', '연': '연결 재무제표 포함', '정': '정정 후 제출', '철': '철회된 공시',
}


class DartApiError(Exception):
    pass


def viewer_url(rcept_no: str) -> str:
    return DART_VIEWER_URL.format(rcept_no=rcept_no)


def fetch_list_page(api_key: str, bgn_de: str, end_de: str, page_no: int, session=None, corp_code: str = None) -> dict:
    """list.json 한 페이지. 데이터 없음(013)은 빈 목록으로 돌려준다.
    corp_code 를 주면 그 회사만 — 회사를 지정하면 3개월 기간 제한이 없다."""
    params = {
        'crtfc_key': api_key, 'bgn_de': bgn_de, 'end_de': end_de,
        'sort': 'date', 'sort_mth': 'desc', 'page_no': page_no, 'page_count': PAGE_COUNT,
    }
    if corp_code:
        params['corp_code'] = corp_code
    res = (session or requests).get(OPENDART_LIST_URL, params=params, timeout=REQUEST_TIMEOUT)
    if res.status_code != 200:
        raise DartApiError(f'HTTP {res.status_code}')
    body = res.json()
    status = str(body.get('status', ''))
    if status == STATUS_NO_DATA:
        return {'list': [], 'total_page': 0, 'total_count': 0}
    if status != STATUS_OK:
        label = STATUS_MESSAGES.get(status, body.get('message') or '알 수 없는 오류')
        raise DartApiError(f'OpenDART {status}: {label}')
    return body


def normalize_item(item: dict) -> dict:
    """list.json 항목 → 저장 행. 공백 제거, 빈 종목코드는 None."""
    def s(key):
        v = item.get(key)
        return v.strip() if isinstance(v, str) else v
    return {
        'rcept_no': s('rcept_no'),
        'rcept_dt': s('rcept_dt'),
        'corp_code': s('corp_code'),
        'corp_name': s('corp_name'),
        'corp_cls': s('corp_cls'),
        'stock_code': s('stock_code') or None,
        'report_nm': s('report_nm'),
        'flr_nm': s('flr_nm'),
        'rm': s('rm') or '',
    }


def collect_dart_disclosures(full: bool = False, now: datetime = None, fetch_page=None, notify=None,
                             dividend_fetch=None) -> dict:
    """새 공시를 받아 저장하고, 알림 규칙에 맞는 새 공시가 있으면 슬랙으로 보낸다.
    반환 {'inserted', 'fetched', 'pages', 'bgn_de', 'end_de', 'alerted'}.
    full=True 면 멈춤 규칙 없이 기간 끝까지 받고, 보관 기간이 지난 행을 지운다.
    새 배당결정 공시는 본문을 읽어 시가배당률을 저장한다(알림에 같이 넣으려고 알림보다 먼저).
    fetch_page/notify/dividend_fetch 는 테스트용 주입 지점(기본: OpenDART 호출 / send_slack_msg / DART 뷰어).
    fetch_page 만 주입하고 dividend_fetch 를 안 주면 배당 본문은 읽지 않는다."""
    api_key = Config.DART_API_KEY
    if not api_key and fetch_page is None:
        raise DartApiError('DART_API_KEY 가 설정되지 않음 — 서버 .env 에 OpenDART 인증키를 넣어야 수집된다')
    now = now or datetime.now()
    end_de = now.strftime('%Y%m%d')
    latest = get_dart_latest_rcept_dt()
    if not latest:
        bgn_de = (now - timedelta(days=FIRST_RUN_DAYS)).strftime('%Y%m%d')  # 처음: 며칠 거슬러 받는다
    elif full:
        bgn_de = end_de  # 하루 한 번 "오늘치 끝까지 다시 훑기"
    else:
        bgn_de = min(latest, end_de)  # 마지막 접수일부터 — 주말·밤 사이 공시도 이어 받는다

    fetch_page_injected = fetch_page is not None
    if fetch_page is None:
        session = requests.Session()
        fetch_page = lambda page_no: fetch_list_page(api_key, bgn_de, end_de, page_no, session=session)  # noqa: E731

    inserted, fetched, pages = 0, 0, 0
    new_rows = []
    page_no = 1
    while page_no <= MAX_PAGES:
        body = fetch_page(page_no)
        pages += 1
        rows = [normalize_item(i) for i in body.get('list') or [] if i.get('rcept_no')]
        fetched += len(rows)
        page_new = save_dart_disclosures(rows, collected_at=now.strftime('%Y-%m-%d %H:%M:%S'), return_rows=True)
        new_rows.extend(page_new)
        new_count = len(page_new)
        inserted += new_count
        total_page = int(body.get('total_page') or 0)
        if not rows or page_no >= total_page:
            break
        if not full and new_count == 0:
            break
        page_no += 1
    else:
        logger.warning(f'[DART] 한 번에 {MAX_PAGES}페이지를 넘어 이번 실행은 여기까지 받음 ({bgn_de}~{end_de})')

    if full:
        cutoff = (now - timedelta(days=KEEP_DAYS)).strftime('%Y%m%d')
        removed = delete_old_dart_disclosures(cutoff)
        if removed:
            logger.info(f'[DART] 보관 기간({KEEP_DAYS}일) 지난 공시 {removed}건 정리')

    logger.info(f'[DART] 공시 수집 {bgn_de}~{end_de}: {pages}페이지 {fetched}건 중 새 공시 {inserted}건'
                + (' (전체 다시 훑기)' if full else ''))

    if not fetch_page_injected or dividend_fetch is not None:
        try:
            if dividend_fetch is not None:
                process_pending_dividends(now=now, fetch=dividend_fetch, gap_sec=0)
            else:
                process_pending_dividends(now=now)
        except Exception as e:
            logger.error(f'[DART] 배당결정 본문 읽기 실패: {e}')

    # 처음 채우는 실행(테이블이 비어 있었음)은 며칠치가 한꺼번에 "새 공시"라 알림을 보내지 않는다
    alerted = 0
    if latest and new_rows:
        try:
            alerted = notify_alert_rules(new_rows, notify=notify, now=now)
        except Exception as e:
            logger.error(f'[DART] 공시 알림 실패: {e}')
    return {'inserted': inserted, 'fetched': fetched, 'pages': pages, 'bgn_de': bgn_de, 'end_de': end_de,
            'alerted': alerted}


# ── 공시 알림 규칙 ─────────────────────────────────────────────────────────
ALERT_MAX_ITEMS = 20   # 슬랙 메시지 하나에 넣을 최대 공시 수(나머지는 "외 N건")


def split_keywords(text) -> list:
    return [k.strip() for k in str(text or '').replace('\n', ',').split(',') if k.strip()]


def rule_matches(rule: dict, row: dict) -> bool:
    """종목이 있으면 그 종목만, 키워드가 있으면 공시명에 하나라도 들어가야, 제외어가 하나라도 있으면 탈락.
    시가배당률 하한(min_yield)이 있으면 배당결정 공시 중 읽은 시가배당률(row['dividend'])이 그 이상이어야 한다.
    종목·키워드·하한이 다 없는 규칙은 모든 공시에 걸리므로 맞지 않는 것으로 본다(저장할 때도 막는다)."""
    stock = (rule.get('stock_code') or '').strip()
    keywords = split_keywords(rule.get('keywords'))
    min_yield = rule.get('min_yield')
    if not stock and not keywords and min_yield is None:
        return False
    if min_yield is not None:
        dividend = row.get('dividend') or {}
        if not is_dividend_decision(row.get('report_nm')) or dividend.get('yield_pct') is None \
                or dividend['yield_pct'] < float(min_yield):
            return False
    if stock and row.get('stock_code') != stock:
        return False
    title = row.get('report_nm') or ''
    if keywords and not any(k in title for k in keywords):
        return False
    if any(k in title for k in split_keywords(rule.get('exclude'))):
        return False
    return True


def rule_label(rule: dict) -> str:
    parts = []
    if rule.get('stock_code'):
        parts.append(f"{rule.get('corp_name') or ''}({rule['stock_code']})".strip())
    if rule.get('keywords'):
        parts.append('+'.join(split_keywords(rule['keywords'])))
    if rule.get('min_yield') is not None:
        parts.append(f"시가배당률≥{float(rule['min_yield']):g}%")
    return ' · '.join(parts) or '-'


def match_alert_rules(rows: list, rules: list) -> list:
    """[(row, [맞은 규칙...])] — 공시 하나가 여러 규칙에 맞아도 한 번만."""
    out = []
    for row in rows:
        hit = [r for r in rules if rule_matches(r, row)]
        if hit:
            out.append((row, hit))
    return out


def build_alert_message(matches: list) -> str:
    lines = [f'📰 [공시 알림] 새 공시 {len(matches)}건']
    for row, rules in matches[:ALERT_MAX_ITEMS]:
        market = CORP_CLS_LABELS.get(row.get('corp_cls'), '')
        dividend = format_dividend(row.get('dividend'))
        lines.append(f"• {row.get('corp_name')}{f' ({market})' if market else ''} — {row.get('report_nm')}"
                     + (f"\n  💰 {dividend}" if dividend else '')
                     + f"  [규칙: {', '.join(rule_label(r) for r in rules)}]\n  {viewer_url(row['rcept_no'])}")
    if len(matches) > ALERT_MAX_ITEMS:
        lines.append(f'… 외 {len(matches) - ALERT_MAX_ITEMS}건은 /disclosures 화면에서 확인')
    return '\n'.join(lines)


def notify_alert_rules(new_rows: list, notify=None, now: datetime = None) -> int:
    """켜진 규칙에 맞는 새 공시를 슬랙 한 통으로 보낸다. 보낸 공시 수를 돌려준다."""
    rules = get_dart_alert_rules(enabled_only=True)
    if not rules:
        return 0
    # 배당결정은 읽어 둔 시가배당률을 붙인다(하한 조건 판정과 메시지에 씀)
    dividends = get_dart_dividends([r['rcept_no'] for r in new_rows if is_dividend_decision(r.get('report_nm'))])
    new_rows = [{**r, 'dividend': dividends.get(r['rcept_no'])} for r in new_rows]
    matches = match_alert_rules(new_rows, rules)
    if not matches:
        return 0
    (notify or send_slack_msg)(build_alert_message(matches))
    counts = {}
    for _, hit in matches:
        for r in hit:
            counts[r['id']] = counts.get(r['id'], 0) + 1
    record_dart_alert_matches(counts, matched_at=(now or datetime.now()).strftime('%Y-%m-%d %H:%M:%S'))
    logger.info(f'[DART] 공시 알림 {len(matches)}건 발송')
    return len(matches)


# ── 종목 하나 조회 ─────────────────────────────────────────────────────────
# list.json 의 회사 지정은 종목코드(6자리)가 아니라 DART 고유번호(corp_code, 8자리)로 한다.
# corpCode.xml(전체 회사 목록 zip, 약 10만 개)을 하루 한 번 받아 상장사(종목코드 있는 회사)만
# dart_corp_code 에 넣어 두고, 화면의 종목 검색·자동완성도 이 표를 쓴다.

CORP_CODES_MAX_AGE_HOURS = 20   # 이보다 오래되면 다시 받는다(하루 한 번꼴)
COMPANY_DAYS_CHOICES = (90, 365, 1095)
COMPANY_MAX_PAGES = 10          # 종목 하나 최대 1000건
COMPANY_CACHE_SEC = 600         # 같은 종목·기간은 10분 동안 다시 부르지 않는다
_company_cache = {}
_company_cache_lock = threading.Lock()


def parse_corp_code_zip(content: bytes) -> list:
    """corpCode.xml 응답(zip 안의 CORPCODE.xml) → 상장사만 [{corp_code, corp_name, stock_code, modify_date}].
    키가 틀리면 zip 이 아니라 JSON/XML 오류 본문이 오므로 그 메시지를 담아 실패시킨다."""
    if not content.startswith(b'PK'):
        text = content[:300].decode('utf-8', errors='replace')
        raise DartApiError(f'고유번호 목록을 받지 못함: {text}')
    with zipfile.ZipFile(io.BytesIO(content)) as zf:
        name = next((n for n in zf.namelist() if n.lower().endswith('.xml')), None)
        if not name:
            raise DartApiError('고유번호 zip 안에 xml 이 없음')
        root = ET.fromstring(zf.read(name))
    rows = []
    for el in root.iter('list'):
        stock_code = (el.findtext('stock_code') or '').strip()
        if not stock_code:
            continue  # 비상장 회사는 종목 검색에 쓸 일이 없다
        rows.append({
            'corp_code': (el.findtext('corp_code') or '').strip(),
            'corp_name': (el.findtext('corp_name') or '').strip(),
            'stock_code': stock_code,
            'modify_date': (el.findtext('modify_date') or '').strip(),
        })
    return rows


def refresh_corp_codes(force: bool = False, now: datetime = None, download=None) -> int:
    """상장사 고유번호 표를 새로 받는다. 표가 충분히 새것이면 건너뛰고 0. download 는 테스트 주입 지점."""
    now = now or datetime.now()
    updated_at = get_dart_corp_codes_updated_at()
    if not force and updated_at:
        try:
            if now - datetime.strptime(updated_at, '%Y-%m-%d %H:%M:%S') < timedelta(hours=CORP_CODES_MAX_AGE_HOURS):
                return 0
        except ValueError:
            pass
    if download is None:
        if not Config.DART_API_KEY:
            raise DartApiError('DART_API_KEY 가 설정되지 않음')
        res = requests.get(OPENDART_CORP_CODE_URL, params={'crtfc_key': Config.DART_API_KEY}, timeout=30)
        if res.status_code != 200:
            raise DartApiError(f'고유번호 목록 HTTP {res.status_code}')
        content = res.content
    else:
        content = download()
    rows = parse_corp_code_zip(content)
    if not rows:
        raise DartApiError('고유번호 목록에 상장사가 없음')
    save_dart_corp_codes(rows, updated_at=now.strftime('%Y-%m-%d %H:%M:%S'))
    logger.info(f'[DART] 상장사 고유번호 {len(rows)}개 갱신')
    return len(rows)


def resolve_company(query: str):
    """화면 입력 → 회사 하나 또는 후보 목록. 반환 (corp | None, candidates).
    6자리 종목코드면 그 종목, 이름이 정확히 같은 회사가 있으면 그 회사, 후보가 하나뿐이면 그 회사."""
    q = (query or '').strip()
    if not q:
        return None, []
    candidates = search_dart_corps(q, limit=15)
    for c in candidates:
        if c['stock_code'] == q or c['corp_name'] == q:
            return c, candidates
    if len(candidates) == 1:
        return candidates[0], candidates
    return None, candidates


def _keyword_filter(rows: list, keywords: list, exclude: list) -> list:
    if keywords:
        rows = [r for r in rows if any(k in (r.get('report_nm') or '') for k in keywords)]
    if exclude:
        rows = [r for r in rows if not any(k in (r.get('report_nm') or '') for k in exclude)]
    return rows


def fetch_company_disclosures(corp_code: str, days: int = 365, now: datetime = None, fetch_page=None) -> dict:
    """회사 하나의 최근 days 일 공시(DART 에 바로 물어봄, 10분 캐시). 반환 {'rows', 'truncated', 'cached'}."""
    now = now or datetime.now()
    key = (corp_code, days, now.strftime('%Y%m%d'))
    with _company_cache_lock:
        hit = _company_cache.get(key)
        if hit and time.time() - hit[0] < COMPANY_CACHE_SEC:
            return {**hit[1], 'cached': True}
    end_de = now.strftime('%Y%m%d')
    bgn_de = (now - timedelta(days=days)).strftime('%Y%m%d')
    if fetch_page is None:
        if not Config.DART_API_KEY:
            raise DartApiError('DART_API_KEY 가 설정되지 않음 — 종목 공시는 DART 에 바로 물어봐야 해서 키가 필요하다')
        session = requests.Session()
        fetch_page = lambda page_no: fetch_list_page(Config.DART_API_KEY, bgn_de, end_de, page_no,  # noqa: E731
                                                     session=session, corp_code=corp_code)
    rows, truncated = [], False
    for page_no in range(1, COMPANY_MAX_PAGES + 1):
        body = fetch_page(page_no)
        rows.extend(normalize_item(i) for i in body.get('list') or [] if i.get('rcept_no'))
        total_page = int(body.get('total_page') or 0)
        if page_no >= total_page:
            break
        if page_no == COMPANY_MAX_PAGES:
            truncated = True
    result = {'rows': rows, 'truncated': truncated, 'bgn_de': bgn_de, 'end_de': end_de}
    with _company_cache_lock:
        if len(_company_cache) > 200:
            _company_cache.clear()
        _company_cache[key] = (time.time(), result)
    return {**result, 'cached': False}


def filter_company_rows(rows: list, keywords_text: str = None, exclude_text: str = None) -> list:
    split = lambda t: [k.strip() for k in (t or '').split(',') if k.strip()]  # noqa: E731
    return _keyword_filter(rows, split(keywords_text), split(exclude_text))
