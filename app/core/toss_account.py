"""토스증권 계좌 보유현황(원화·달러) — /toss-trade 상단 "💼 계좌 보유현황" 패널용, 읽기 전용.

실거래 봇(TossLiveBroker)은 국내(KRW) 종목만 다루지만, 계좌 전체 모습을 보려면 미국 주식(USD)과
달러 현금까지 같이 봐야 한다. 그래서 봇 경로와 분리된 별도 모듈로 두고, 주문 관련 함수는 부르지
않는다(GET holdings / buying-power / exchange-rate 만).

holdings 응답 구조(토스 Open API, items[]):
  symbol, name, marketCountry, currency, quantity, lastPrice, averagePurchasePrice,
  marketValue{purchaseAmount, amount, amountAfterCost}, profitLoss{amount, rate, ...},
  dailyProfitLoss{amount, rate}
숫자는 전부 문자열로 온다. 필드가 빠지거나 형식이 달라도 화면이 죽지 않도록 파싱은 방어적으로 하고,
평가금액·손익이 없으면 수량×현재가 / 평단으로 직접 계산해 채운다.
"""
import time
from typing import Optional

from app.core import toss_client
from app.utils.db_manager import get_paper_positions
from app.utils.logger import get_logger

logger = get_logger()

CURRENCIES = ("KRW", "USD")

# 같은 화면을 여러 탭에서 열거나 새로고침을 연타해도 토스 API를 매번 부르지 않도록 짧게 캐시한다.
# 토스 계좌 API는 실거래 봇(toss-live-trade-bot)과 같은 자격증명·한도를 나눠 쓴다.
CACHE_TTL_SEC = 20
_cache = {"at": 0.0, "data": None}


def _num(v) -> Optional[float]:
    if v is None or v == "":
        return None
    try:
        return float(v)
    except (TypeError, ValueError):
        return None


def _sub(obj, key):
    """marketValue/profitLoss가 객체가 아니라 숫자 하나로 오는 경우도 받아준다."""
    if isinstance(obj, dict):
        return _num(obj.get(key))
    return _num(obj) if key == "amount" else None


def parse_holding_item(item: dict) -> Optional[dict]:
    """holdings items[] 한 줄 → 화면용 dict. 수량이 0 이하이거나 읽을 수 없으면 None."""
    qty = _num(item.get("quantity"))
    if not qty or qty <= 0:
        return None
    currency = (item.get("currency") or "KRW").upper()
    avg_price = _num(item.get("averagePurchasePrice"))
    last_price = _num(item.get("lastPrice"))

    mv = item.get("marketValue")
    purchase_amount = _sub(mv, "purchaseAmount")
    if purchase_amount is None and avg_price is not None:
        purchase_amount = avg_price * qty
    market_value = _sub(mv, "amount")
    if market_value is None and last_price is not None:
        market_value = last_price * qty

    pl = item.get("profitLoss")
    pnl = _sub(pl, "amount")
    if pnl is None and market_value is not None and purchase_amount is not None:
        pnl = market_value - purchase_amount
    # 손익률은 토스 rate 필드가 %인지 비율인지 문서에 명시가 없어, 금액으로 직접 계산한다.
    pnl_pct = pnl / purchase_amount * 100 if pnl is not None and purchase_amount else None

    return {
        "symbol": item.get("symbol"),
        "name": item.get("name") or item.get("symbol"),
        "market_country": item.get("marketCountry"),
        "currency": currency,
        "qty": qty,
        "avg_price": avg_price,
        "last_price": last_price,
        "purchase_amount": purchase_amount,
        "market_value": market_value,
        "pnl": pnl,
        "pnl_pct": pnl_pct,
        "daily_pnl": _sub(item.get("dailyProfitLoss"), "amount"),
    }


def summarize_holdings(holdings_raw: Optional[dict], cash: dict, usd_krw: Optional[float],
                       bot_tickers=frozenset()) -> dict:
    """순수 함수 — API 응답을 통화별 합계 + 원화 환산 합계 + 보유 종목 목록으로 정리한다.

    cash: {'KRW': float|None, 'USD': float|None} (buying-power의 cashBuyingPower)
    usd_krw: 1달러 = ?원. None이면 원화 환산 합계도 None(달러가 없으면 환율 없이도 계산된다).
    bot_tickers: 실거래 봇이 추적 중인 종목 — 표에서 "🤖 봇" 표시용."""
    items = []
    for raw in (holdings_raw or {}).get("items") or []:
        parsed = parse_holding_item(raw)
        if parsed:
            parsed["bot_managed"] = parsed["symbol"] in bot_tickers
            items.append(parsed)
    # 통화별(원화 먼저) → 평가금액 큰 순
    items.sort(key=lambda x: (x["currency"] != "KRW", -(x["market_value"] or 0)))

    by_currency = {}
    for ccy in CURRENCIES:
        rows = [i for i in items if i["currency"] == ccy]
        purchase = sum(i["purchase_amount"] or 0 for i in rows)
        value = sum(i["market_value"] or 0 for i in rows)
        pnl = sum(i["pnl"] or 0 for i in rows)
        cash_v = cash.get(ccy)
        by_currency[ccy] = {
            "count": len(rows),
            "cash": cash_v,
            "purchase_amount": purchase,
            "market_value": value,
            "pnl": pnl,
            "pnl_pct": pnl / purchase * 100 if purchase else None,
            "total": value + (cash_v or 0),
        }

    krw, usd = by_currency["KRW"], by_currency["USD"]
    has_usd = usd["count"] > 0 or (usd["cash"] or 0) > 0
    if has_usd and not usd_krw:
        total_krw = None
    else:
        rate = usd_krw or 0
        total_krw = {
            "market_value": krw["market_value"] + usd["market_value"] * rate,
            "cash": (krw["cash"] or 0) + (usd["cash"] or 0) * rate,
            "pnl": krw["pnl"] + usd["pnl"] * rate,
        }
        total_krw["total"] = total_krw["market_value"] + total_krw["cash"]

    return {
        "items": items,
        "by_currency": by_currency,
        "usd_krw": usd_krw,
        "total_krw": total_krw,
    }


def _retry(fn, *args, tries=2, wait=0.5):
    """토스 API 429/일시 오류는 None으로 돌아온다(toss_client._get) — 한 번만 짧게 다시 묻는다."""
    for attempt in range(tries):
        result = fn(*args)
        if result is not None:
            return result
        if attempt < tries - 1:
            time.sleep(wait)
    return None


def get_account_holdings(force: bool = False) -> dict:
    """토스 계좌 보유현황을 조회한다(읽기 전용). 보유 종목 조회 자체가 실패하면 RuntimeError —
    빈 목록으로 돌려주면 "보유 종목 없음"으로 잘못 보이기 때문이다(PR #117 교훈)."""
    if not force and _cache["data"] and time.time() - _cache["at"] < CACHE_TTL_SEC:
        return _cache["data"]

    accounts = _retry(toss_client.get_accounts)
    if not accounts:
        detail = f" — 최근 오류: {toss_client.last_error}" if toss_client.last_error else ""
        raise RuntimeError(f"토스 계좌 조회에 실패했습니다{detail}.")
    # TossLiveBroker와 같은 계좌(첫 번째)를 본다.
    account_seq = accounts[0]["accountSeq"]

    holdings = _retry(toss_client.get_holdings, account_seq)
    if holdings is None:
        raise RuntimeError("토스 보유 종목 조회에 실패했습니다. 잠시 후 다시 시도하세요.")
    cash = {ccy: _retry(toss_client.get_buying_power, account_seq, ccy) for ccy in CURRENCIES}
    usd_krw = _retry(toss_client.get_exchange_rate, "USD", "KRW")

    try:
        bot_tickers = {row["ticker"] for row in get_paper_positions("toss", "live")}
    except Exception as e:
        logger.warning(f"실거래 추적 종목 조회 실패(봇 표시만 생략): {e}")
        bot_tickers = set()

    data = summarize_holdings(holdings, cash, usd_krw, bot_tickers)
    data["fetched_at"] = time.strftime("%Y-%m-%d %H:%M:%S")
    _cache.update(at=time.time(), data=data)
    return data
