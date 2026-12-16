"""토스증권(Toss Invest) Open API 클라이언트 — 읽기 전용(시세/캔들/종목정보)만 구현한다.

https://developers.tossinvest.com/docs — OAuth2 Client Credentials Grant 인증, 시세는
GET /api/v1/prices, 캔들은 GET /api/v1/candles(interval: '1d'|'1m'만 지원, count 최대 200)를 쓴다.

**주문(POST /api/v1/orders) 등 실주문 관련 엔드포인트는 이 파일 어디에도 구현하지 않는다** —
app/core/brokers/paper_broker.py(업비트)와 동일한 안전 원칙: 시세만 실제로 조회하고, 매수/매도
체결은 전부 DB 가상 원장(app/core/brokers/toss_broker.py)에만 반영한다.

캔들 조회 결과는 app/core/upbit_market_analysis.py의 calc_indicators()/app/core/entry_conditions.py가
그대로 재사용할 수 있도록 pyupbit.get_ohlcv()와 같은 형태(open/high/low/close/volume 컬럼의
DataFrame, timestamp 오름차순, 마지막 행은 진행 중인 캔들)로 맞춰서 반환한다.

⚠️ Toss candles 응답이 pyupbit처럼 "마지막 행 = 진행 중인 캔들"인지는 문서만으로 확정할 수 없어
(OpenAPI 스펙에 명시 안 됨) pyupbit와 동일하다고 가정했다 — 실 자격증명 연결 후
`python -c "from app.core.toss_client import get_candles; print(get_candles('005930','1d',5))"`로
마지막 행이 오늘 진행 중인 캔들인지 한 번 확인해볼 것(docs/auto-trade-toss-paper.md 참고).
"""
import json
import os
import threading
import time
from datetime import datetime, timedelta
from typing import Optional

import pandas as pd
import requests

from app.config import Config
from app.utils.logger import get_logger

logger = get_logger()

# 토큰 캐시 — Toss는 KIS와 달리 expires_in(초)을 명시적으로 주므로, "오늘 하루 유효" 가정(KIS 패턴,
# app/core/stock_monitor.get_access_token)이 아니라 실제 만료시각 기반으로 캐시한다.
#
# ⚠️ 토스는 "client 당 유효한 access token 은 1 개, 재발급 시 이전 token 은 즉시 무효화"다(공식 문서
# /oauth2/token). 그런데 같은 자격증명을 쓰는 프로세스가 셋이다 — upbit-api(대시보드),
# toss-live-trade-bot, toss-analysis-bot. 프로세스마다 따로 토큰을 받으면 서로의 토큰을 계속 죽이고,
# 죽은 토큰을 메모리에 들고 있는 쪽은 만료(약 1시간)까지 401만 받는다. 대시보드 "🔴 실거래" 표가
# "토스 계좌 조회에 실패했습니다"로 뜬 원인이 이것이었다(2026-12-16).
# 그래서 (1) 토큰을 프로젝트 루트의 .toss_token.json 으로 프로세스끼리 공유하고, (2) 401을 받으면
# 공유 파일의 더 새 토큰을 쓰거나 새로 받아 한 번만 다시 요청한다. (3) 같은 프로세스 안에서
# 요청 두 개가 동시에 토큰을 받지 않도록 락을 건다(Flask threaded=True).
_token_cache = {"access_token": None, "expires_at": 0.0}
_token_lock = threading.Lock()
_TOKEN_FILE = os.path.join(os.path.dirname(os.path.dirname(os.path.dirname(os.path.abspath(__file__)))), ".toss_token.json")

# 마지막 실패 이유(HTTP 상태 등) — 화면 오류 문구에 같이 보여주려고 남긴다(자격증명/IP 문제인지,
# 토큰 충돌·레이트리밋인지 구분이 안 돼서 원인을 잘못 짚기 쉬웠다).
last_error: Optional[str] = None

# 429 때 한 번 기다렸다 다시 묻는 최대 대기(초) — 더 길면 화면/사이클이 오래 멈춘다.
MAX_RETRY_AFTER_SEC = 2.0

INTERVAL_MAP = {
    'day': '1d',
    'minute1': '1m',
}


def _token_valid(token: Optional[str], expires_at: float) -> bool:
    return bool(token) and time.time() < expires_at - 60


def _read_shared_token() -> Optional[dict]:
    try:
        with open(_TOKEN_FILE, encoding="utf-8") as f:
            data = json.load(f)
        if isinstance(data, dict) and data.get("access_token"):
            return data
    except (OSError, ValueError):
        pass
    return None


def _write_shared_token(token: str, expires_at: float) -> None:
    """원자적으로 쓴다(임시 파일 → os.replace) — 다른 프로세스가 반쯤 쓴 파일을 읽지 않도록."""
    tmp = f"{_TOKEN_FILE}.{os.getpid()}.tmp"
    try:
        fd = os.open(tmp, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
        with os.fdopen(fd, "w", encoding="utf-8") as f:
            json.dump({"access_token": token, "expires_at": expires_at}, f)
        os.replace(tmp, _TOKEN_FILE)
    except OSError as e:
        logger.warning(f"토스 토큰 공유 파일 저장 실패(이 프로세스만 메모리로 씀): {e}")


def _issue_token() -> Optional[str]:
    if not Config.TOSS_CLIENT_ID or not Config.TOSS_CLIENT_SECRET:
        logger.error("TOSS_CLIENT_ID/TOSS_CLIENT_SECRET이 설정되지 않았습니다(.env 확인).")
        return None
    global last_error
    try:
        res = requests.post(
            f"{Config.TOSS_API_BASE}/oauth2/token",
            data={
                "grant_type": "client_credentials",
                "client_id": Config.TOSS_CLIENT_ID,
                "client_secret": Config.TOSS_CLIENT_SECRET,
            },
            headers={"Content-Type": "application/x-www-form-urlencoded"},
            timeout=10,
        )
        if res.status_code != 200:
            last_error = f"토큰 발급 HTTP {res.status_code}"
            logger.error(f"토스 토큰 발급 실패: {res.status_code} - {res.text}")
            return None
        data = res.json()
        token = data.get("access_token")
        expires_at = time.time() + data.get("expires_in", 3600)
        _token_cache["access_token"] = token
        _token_cache["expires_at"] = expires_at
        if token:
            _write_shared_token(token, expires_at)
        return token
    except Exception as e:
        last_error = f"토큰 요청 오류: {e}"
        logger.error(f"토스 토큰 요청 중 에러: {e}")
        return None


def _get_access_token(stale_token: Optional[str] = None) -> Optional[str]:
    """OAuth2 Client Credentials 토큰 — 메모리 → 공유 파일 → 새 발급 순서로 찾는다(만료 60초 전 재발급).
    stale_token: 방금 401을 받은 토큰. 이 값과 같은 토큰은 다시 쓰지 않는다."""
    with _token_lock:
        mem = _token_cache["access_token"]
        if mem != stale_token and _token_valid(mem, _token_cache["expires_at"]):
            return mem
        shared = _read_shared_token()
        if shared and shared["access_token"] != stale_token and _token_valid(shared["access_token"], float(shared.get("expires_at") or 0)):
            _token_cache["access_token"] = shared["access_token"]
            _token_cache["expires_at"] = float(shared["expires_at"])
            return shared["access_token"]
        return _issue_token()


def _request(method: str, path: str, *, params: dict = None, body: dict = None,
             account_seq: Optional[int] = None, ok_codes=(200,)) -> Optional[dict]:
    """GET/POST 공통. 실패하면 None을 돌려주고 이유를 last_error 에 남긴다.

    - 401: 다른 프로세스가 토큰을 재발급해 우리 토큰이 죽은 경우다. 토큰을 바꿔 한 번만 다시 보낸다.
      401은 인증 단계에서 거절된 것이라 주문(POST)도 실행되지 않은 상태 → 재요청해도 중복 주문이 아니다.
    - 429: GET만 Retry-After(최대 2초) 기다렸다 한 번 다시 묻는다. POST(주문)는 다시 보내지 않는다.
    """
    global last_error
    for attempt in range(2):
        token = _get_access_token()
        if not token:
            last_error = last_error or "토큰 없음"
            return None
        headers = {"Authorization": f"Bearer {token}"}
        if account_seq is not None:
            headers["X-Tossinvest-Account"] = str(account_seq)
        try:
            if method == "GET":
                res = requests.get(f"{Config.TOSS_API_BASE}{path}", headers=headers, params=params or {}, timeout=10)
            else:
                headers["Content-Type"] = "application/json"
                res = requests.post(f"{Config.TOSS_API_BASE}{path}", headers=headers, json=body, timeout=10)
        except Exception as e:
            last_error = f"네트워크 오류: {e}"
            logger.error(f"토스 API 요청 중 에러 [{path}]: {e}")
            return None

        if res.status_code in ok_codes:
            return res.json()
        last_error = f"HTTP {res.status_code} ({path})"
        if res.status_code == 401 and attempt == 0:
            logger.warning(f"토스 API 401 [{path}] — 토큰이 무효화됨(다른 프로세스 재발급 추정), 토큰 교체 후 재시도")
            _get_access_token(stale_token=token)
            continue
        if res.status_code == 429:
            retry_after = res.headers.get("Retry-After", "1")
            if method == "GET" and attempt == 0:
                try:
                    wait = min(float(retry_after), MAX_RETRY_AFTER_SEC)
                except ValueError:
                    wait = 1.0
                logger.warning(f"토스 API rate limit [{path}] — {wait}초 대기 후 1회 재시도")
                time.sleep(max(wait, 0.2))
                continue
            logger.warning(f"토스 API rate limit [{path}] — 재시도하지 않음")
            return None
        logger.error(f"토스 API 요청 실패 [{path}]: {res.status_code} - {res.text}")
        return None
    return None


def _get(path: str, params: dict = None, account_seq: Optional[int] = None) -> Optional[dict]:
    """account_seq를 넘기면 X-Tossinvest-Account 헤더를 붙인다 — 계좌/보유자산/주문 등 "본인 계좌"
    컨텍스트가 필요한 엔드포인트(GET /api/v1/holdings, /api/v1/buying-power 등)에 필수."""
    return _request("GET", path, params=params, account_seq=account_seq)


def _post(path: str, body: dict, account_seq: Optional[int] = None) -> Optional[dict]:
    """계좌 컨텍스트가 필요한 쓰기 요청(주문 생성/정정/취소)용. app/core/brokers/toss_live_broker.py
    (실주문)에서만 쓰이고, 이 파일 자체는 여전히 "주문을 스스로 판단해서 내는" 로직을 갖지 않는다."""
    return _request("POST", path, body=body, account_seq=account_seq, ok_codes=(200, 201))


def create_order(
    account_seq: int, symbol: str, side: str, quantity: float,
    order_type: str = "MARKET", client_order_id: str = None,
    confirm_high_value_order: bool = False,
) -> Optional[str]:
    """시장가/수량 기반 주문 생성 (POST /api/v1/orders). side: 'BUY'|'SELL', quantity: 정수 주(株).
    지정가(LIMIT)는 이 저장소에서 쓰지 않으므로 price 파라미터는 받지 않는다. 성공 시 orderId,
    실패 시 None — 체결 여부는 이 응답에 담기지 않으므로 반드시 get_order()로 별도 확인해야 한다."""
    body = {
        "symbol": symbol,
        "side": side,
        "orderType": order_type,
        "quantity": quantity,
        "confirmHighValueOrder": confirm_high_value_order,
    }
    if client_order_id:
        body["clientOrderId"] = client_order_id
    data = _post("/api/v1/orders", body, account_seq=account_seq)
    if not data:
        return None
    result = data.get("result") or {}
    return result.get("orderId")


def get_order(account_seq: int, order_id: str) -> Optional[dict]:
    """주문 상세 조회 (GET /api/v1/orders/{orderId}) — status(PENDING/PARTIAL_FILLED/FILLED/
    CANCELED/REJECTED 등)와 execution(filledQuantity/averageFilledPrice)을 포함한다. 실패 시 None."""
    data = _get(f"/api/v1/orders/{order_id}", account_seq=account_seq)
    if data is None:
        return None
    return data.get("result") or {}


_accounts_cache: list = []


def get_accounts() -> Optional[list]:
    """계좌 목록 조회 (GET /api/v1/accounts, 파라미터 없음). 각 계좌의 accountSeq가 이후
    본인 계좌 컨텍스트가 필요한 모든 API(X-Tossinvest-Account 헤더)에 쓰인다 — 최초 1회 조회해서
    호출부(app/core/brokers/toss_live_broker.py)가 캐시해 쓸 것. 실패 시 None(빈 계좌는 [])."""
    if _accounts_cache:
        return list(_accounts_cache)
    data = _get("/api/v1/accounts")
    if data is None:
        return None
    accounts = data.get("result") or []
    # 계좌 목록은 프로세스가 떠 있는 동안 바뀔 일이 거의 없어 성공한 결과를 계속 쓴다 — 대시보드가
    # 새로고침마다 계좌 조회를 다시 하지 않도록(호출 수·레이트리밋 절약).
    if accounts:
        _accounts_cache[:] = accounts
    return accounts


def get_buying_power(account_seq: int, currency: str = "KRW") -> Optional[float]:
    """현금 기반 매수 가능 금액 조회 (GET /api/v1/buying-power, 미수 미발생 기준). 전체 예수금이
    아니라 "지금 순수 현금으로 살 수 있는 금액"이지만, 토스 Open API가 별도의 예수금 전용 엔드포인트를
    제공하지 않아 이 값을 실질적인 현금 잔고로 사용한다(업비트 get_cash_balance와 동일한 역할)."""
    data = _get("/api/v1/buying-power", {"currency": currency}, account_seq=account_seq)
    if not data:
        return None
    result = data.get("result") or {}
    try:
        return float(result["cashBuyingPower"])
    except (KeyError, TypeError, ValueError):
        return None


def get_buying_power_all(account_seq: int) -> dict:
    """KRW/USD 매수 가능 금액을 한 번에 조회 — 계좌가 국내/해외 주식을 동시에 보유할 수 있어
    (get_holdings 참고) 잔액 확인 시 통화 하나만 보면 놓칠 수 있다. 조회 실패한 통화는 None."""
    return {
        'KRW': get_buying_power(account_seq, 'KRW'),
        'USD': get_buying_power(account_seq, 'USD'),
    }


def get_exchange_rate(base: str = "USD", quote: str = "KRW") -> Optional[float]:
    """환율 조회 (GET /api/v1/exchange-rate). 1 base = rate quote. 토스 문서상 1분마다 갱신되는
    참고용 값이라 실제 환전·주문 환율과는 다를 수 있다 — 화면의 "원화 환산 합계"에만 쓴다. 실패 시 None."""
    data = _get("/api/v1/exchange-rate", {"baseCurrency": base, "quoteCurrency": quote})
    if not data:
        return None
    result = data.get("result") or {}
    try:
        return float(result["rate"])
    except (KeyError, TypeError, ValueError):
        return None


def get_holdings(account_seq: int) -> Optional[dict]:
    """보유 종목 조회 (GET /api/v1/holdings). 응답 원본(raw) 그대로 반환 — 필드 구조가 중첩돼 있어
    (marketValue/profitLoss 등이 객체) 파싱은 호출부(app/core/brokers/toss_live_broker.py)에서
    실측 응답에 맞춰 한다. 실패 시 None, 보유 종목이 없으면 items가 빈 리스트인 dict."""
    data = _get("/api/v1/holdings", account_seq=account_seq)
    if not data:
        return None
    return data.get("result") or {}


def get_current_price(symbol: str) -> Optional[float]:
    """현재가 조회 (GET /api/v1/prices). 실패 시 None."""
    data = _get("/api/v1/prices", {"symbols": symbol})
    if not data:
        return None
    result = data.get("result") or []
    if not result:
        return None
    try:
        return float(result[0]["lastPrice"])
    except (KeyError, TypeError, ValueError):
        return None


def get_prices(symbols: list) -> dict:
    """여러 종목 현재가 일괄 조회 (최대 200개/요청). 반환: {symbol: price}. 조회 실패한 종목은 빠진다."""
    if not symbols:
        return {}
    data = _get("/api/v1/prices", {"symbols": ",".join(symbols)})
    if not data:
        return {}
    out = {}
    for item in data.get("result") or []:
        try:
            out[item["symbol"]] = float(item["lastPrice"])
        except (KeyError, TypeError, ValueError):
            continue
    return out


def _candles_to_df(candles: list) -> pd.DataFrame:
    """API 응답의 candles 배열을 pyupbit.get_ohlcv()와 같은 형태(open/high/low/close/volume,
    timestamp 오름차순 인덱스)의 DataFrame으로 변환."""
    rows = []
    for c in candles:
        try:
            rows.append({
                'timestamp': pd.to_datetime(c['timestamp']),
                'open': float(c['openPrice']),
                'high': float(c['highPrice']),
                'low': float(c['lowPrice']),
                'close': float(c['closePrice']),
                'volume': float(c['volume']),
            })
        except (KeyError, TypeError, ValueError):
            continue
    if not rows:
        return pd.DataFrame(columns=['open', 'high', 'low', 'close', 'volume'])
    df = pd.DataFrame(rows).sort_values('timestamp').set_index('timestamp')
    return df


def get_candles(symbol: str, interval: str, count: int = 100, before: str = None) -> Optional[pd.DataFrame]:
    """캔들 조회 (GET /api/v1/candles). interval: '1d' 또는 '1m'만 지원(count는 1~200).
    반환은 timestamp 오름차순 DataFrame(open/high/low/close/volume) — 실패 시 None."""
    params = {"symbol": symbol, "interval": interval, "count": min(max(count, 1), 200)}
    if before:
        params["before"] = before
    data = _get("/api/v1/candles", params)
    if not data:
        return None
    result = data.get("result") or {}
    return _candles_to_df(result.get("candles") or [])


def get_daily_candles_extended(symbol: str, count: int = 260) -> Optional[pd.DataFrame]:
    """일봉을 count개(200 초과 가능)만큼 확보 — Toss candles API의 count 상한(200)을 넘으면
    `before` 페이지네이션으로 이어서 조회한다(MA200 계산에 200개 초과분이 필요해서 도입).
    coin_screening의 CANDLE_COUNT=230처럼 여유치를 둔 만큼 보통 2회 호출로 충분하다."""
    first = get_candles(symbol, '1d', count=min(count, 200))
    if first is None or first.empty:
        return first

    df = first
    remaining = count - len(df)
    guard = 0  # 무한 루프 방지(페이지네이션 응답이 예상과 다를 경우 대비)
    while remaining > 0 and guard < 5:
        oldest_ts = df.index[0]
        before_str = oldest_ts.isoformat()  # 타임존 오프셋 포함 ISO8601이어야 함(예: '+09:00') — 'before'는 실측으로 확인
        more = get_candles(symbol, '1d', count=min(remaining, 200), before=before_str)
        if more is None or more.empty:
            break
        more = more[more.index < oldest_ts]  # 겹치는 구간 제거
        if more.empty:
            break
        df = pd.concat([more, df])
        remaining = count - len(df)
        guard += 1
        time.sleep(0.1)
    return df


def get_candles_resampled(symbol: str, interval: str, count: int) -> Optional[pd.DataFrame]:
    """app/core/entry_conditions.py용 헬퍼 — CONDITION_SPECS가 쓰는 interval 이름('day'/'minute5'/
    'minute1')을 Toss가 실제 지원하는 '1d'/'1m'으로 매핑한다. Toss는 5분봉을 직접 제공하지 않아
    ('interval' enum이 1d/1m뿐) 1분봉을 넉넉히 받아 pandas resample('5min')으로 합성한다."""
    if interval == 'minute5':
        # 5분봉 count개를 만들려면 최소 count*5개의 1분봉이 필요 — 리샘플 경계 보정을 위해 여유를 둠
        raw = get_candles(symbol, '1m', count=min(count * 5 + 10, 200))
        if raw is None or raw.empty:
            return raw
        resampled = raw.resample('5min').agg({
            'open': 'first', 'high': 'max', 'low': 'min', 'close': 'last', 'volume': 'sum',
        }).dropna()
        return resampled.tail(count)

    mapped = INTERVAL_MAP.get(interval)
    if not mapped:
        logger.error(f"지원하지 않는 interval: {interval}")
        return None
    if mapped == '1d' and count > 200:
        return get_daily_candles_extended(symbol, count=count)
    return get_candles(symbol, mapped, count=count)


def get_stock_universe(market: str) -> list:
    """마켓별 전체 종목 조회 (GET /api/v1/stocks/all) — 현재 스크리닝 유니버스는
    stock_market_cap_daily(KIS 시가총액 랭킹)를 재사용해 이 함수는 직접 쓰이지 않지만,
    추후 전체 KRX 스캔으로 확장할 때를 대비해 클라이언트에 포함해둔다."""
    data = _get("/api/v1/stocks/all", {"market": market})
    if not data:
        return []
    return data.get("result") or []
