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
from datetime import datetime, timedelta

import requests

from app.config import Config
from app.utils.db_manager import (
    delete_old_dart_disclosures, get_dart_latest_rcept_dt, save_dart_disclosures,
)
from app.utils.logger import get_logger

logger = get_logger()

OPENDART_LIST_URL = 'https://opendart.fss.or.kr/api/list.json'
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


def fetch_list_page(api_key: str, bgn_de: str, end_de: str, page_no: int, session=None) -> dict:
    """list.json 한 페이지. 데이터 없음(013)은 빈 목록으로 돌려준다."""
    params = {
        'crtfc_key': api_key, 'bgn_de': bgn_de, 'end_de': end_de,
        'sort': 'date', 'sort_mth': 'desc', 'page_no': page_no, 'page_count': PAGE_COUNT,
    }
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


def collect_dart_disclosures(full: bool = False, now: datetime = None, fetch_page=None) -> dict:
    """새 공시를 받아 저장한다. 반환 {'inserted', 'fetched', 'pages', 'bgn_de', 'end_de'}.
    full=True 면 멈춤 규칙 없이 기간 끝까지 받고, 보관 기간이 지난 행을 지운다.
    fetch_page 는 테스트용 주입 지점(기본: OpenDART 호출)."""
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

    if fetch_page is None:
        session = requests.Session()
        fetch_page = lambda page_no: fetch_list_page(api_key, bgn_de, end_de, page_no, session=session)  # noqa: E731

    inserted, fetched, pages = 0, 0, 0
    page_no = 1
    while page_no <= MAX_PAGES:
        body = fetch_page(page_no)
        pages += 1
        rows = [normalize_item(i) for i in body.get('list') or [] if i.get('rcept_no')]
        fetched += len(rows)
        new_count = save_dart_disclosures(rows, collected_at=now.strftime('%Y-%m-%d %H:%M:%S'))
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
    return {'inserted': inserted, 'fetched': fetched, 'pages': pages, 'bgn_de': bgn_de, 'end_de': end_de}
