"""국내주식 종목별 시장(코스피/코스닥)·업종 표 — 순위 화면에서 종목명 옆에 붙이는 용도.

토스증권 Open API 의 섹터 분류(대/중/소)를 쓴다. KIS 업종은 '전기·전자' 처럼 굵고, 네이버 금융 업종 페이지는
자동 수집을 허용하지 않아서다. 토스 문서도 하루 한 번 받아 저장해 두고 쓰라고 권한다.

- 시장: GET /api/v1/stocks/all (코스피·코스닥 2번)
- 업종: GET /api/v1/sectors + 섹터마다 GET /api/v1/sectors/{id}/stocks (섹터 수만큼, 초당 5회 한도)
  종목 하나로 업종을 묻는 API 가 없어서 섹터별 구성 종목을 받아 뒤집는다.
- 레이트리밋은 API 그룹별이라 매매 봇이 쓰는 시세·주문 한도와 겹치지 않는다.
"""
import time

from app.core import toss_client
from app.utils.db_manager import get_stock_class_map, save_stock_class
from app.utils.logger import get_logger

logger = get_logger()

MARKETS = (('KOSPI', '코스피'), ('KOSDAQ', '코스닥'))
SECTOR_CALL_GAP_SEC = 0.25  # SECTOR 그룹 초당 5회 한도 — 살짝 여유


def build_stock_sectors(sectors, members):
    """섹터 목록과 섹터별 구성 종목 → {종목코드: [업종명, ...]}.

    상위 섹터의 구성 종목에는 하위 섹터 종목이 다 들어 있다. 그대로 뒤집으면 'IT > 소프트웨어' 종목에
    'IT' 까지 붙으므로, 같은 가지에서는 가장 아래 업종만 남긴다. 업종이 여러 갈래면 모두 남긴다.
    """
    by_id = {s['sectorId']: s for s in sectors}
    ids_by_code = {}
    for s in sectors:  # 목록 순서(대분류→소분류, 번호순)를 지켜 표시 순서가 매일 바뀌지 않게 한다
        for code in members.get(s['sectorId'], ()):
            ids_by_code.setdefault(code, []).append(s['sectorId'])

    result = {}
    for code, ids in ids_by_code.items():
        ancestors = set()
        for sid in ids:
            parent = by_id[sid].get('parentSectorId')
            while parent and parent in by_id and parent not in ancestors:
                ancestors.add(parent)
                parent = by_id[parent].get('parentSectorId')
        names = [by_id[sid]['name'] for sid in ids if sid not in ancestors]
        result[code] = list(dict.fromkeys(names))
    return result


def _fetch_sector_members(sector_id):
    """섹터 하나의 구성 종목 코드. 한 번 실패하면 잠깐 쉬고 다시 묻고, 그래도 안 되면 예외."""
    path = f"/api/v1/sectors/{sector_id}/stocks"
    for attempt in range(2):
        data = toss_client._get(path, {"marketCountry": "KR"})
        if data is not None:
            return [s['symbol'] for s in (data.get('result') or {}).get('stocks') or []]
        if attempt == 0:
            time.sleep(2)
    raise RuntimeError(f"토스 섹터 {sector_id} 구성 종목 조회 실패: {toss_client.last_error}")


def collect_stock_class():
    """시장·업종 표를 새로 받아 저장한다. 반환: 업종이 붙은 종목 수. 실패하면 예외.

    섹터 하나라도 못 받으면 업종은 저장하지 않는다 — 일부만 저장하면 어제까지 보이던 업종이 빠진다.
    시장 구분은 먼저 저장해서 업종 조회가 실패해도 코스피/코스닥은 보이게 한다.
    """
    markets = {}
    for market, label in MARKETS:
        rows = toss_client.get_stock_universe(market)
        if not rows:
            raise RuntimeError(f"토스 {label} 종목 목록 조회 실패: {toss_client.last_error}")
        for r in rows:
            markets[r['symbol']] = label
        time.sleep(1.1)  # STOCK_ALL 그룹 초당 1회 한도
    save_stock_class(markets)

    data = toss_client._get("/api/v1/sectors")
    sectors = ((data or {}).get('result') or {}).get('sectors') or []
    if not sectors:
        raise RuntimeError(f"토스 섹터 목록 조회 실패: {toss_client.last_error}")
    members = {}
    for s in sectors:
        time.sleep(SECTOR_CALL_GAP_SEC)
        members[s['sectorId']] = _fetch_sector_members(s['sectorId'])
    stock_sectors = build_stock_sectors(sectors, members)
    if not stock_sectors:
        raise RuntimeError("토스 섹터 구성 종목이 비어 있음")
    save_stock_class(markets, stock_sectors)
    logger.info(f"✅ 종목 시장·업종 저장 (종목 {len(markets)}개, 섹터 {len(sectors)}개, 업종 있는 종목 {len(stock_sectors)}개)")
    return len(stock_sectors)


def attach_stock_class(rows, code_key='code'):
    """순위 행에 market(코스피/코스닥)·sectors(업종명 목록)를 붙인다. 외부 API 는 부르지 않는다.

    우선주는 토스 섹터 구성(보통주만)에 없어서 보통주(끝자리 0) 업종을 빌려 온다.
    행에 이미 market 이 있으면(순위를 시장별로 조회한 경우) 표에 없는 신규 상장주를 위해 그 값을 남긴다.
    """
    table = get_stock_class_map()
    for r in rows:
        code = str(r.get(code_key) or '')
        info = table.get(code) or {}
        sectors = info.get('sectors') or []
        if not sectors and len(code) == 6 and code[-1] != '0':
            sectors = (table.get(code[:5] + '0') or {}).get('sectors') or []
        r['market'] = info.get('market') or r.get('market') or ''
        r['sectors'] = sectors
    return rows
