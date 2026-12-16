"""토스 계좌 보유현황(원화·달러) 정리 로직 테스트 — 네트워크·DB 없이 순수 함수만 검사한다.
실행: python tests/test_toss_account.py"""
import os
import sys

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

from app.core.toss_account import parse_holding_item, summarize_holdings


SAMPLE = {
    "items": [
        {   # 국내 — marketValue/profitLoss 객체 포함(토스 응답 형식)
            "symbol": "005930", "name": "삼성전자", "marketCountry": "KR", "currency": "KRW",
            "quantity": "10", "lastPrice": "70000", "averagePurchasePrice": "60000",
            "marketValue": {"purchaseAmount": "600000", "amount": "700000", "amountAfterCost": "698000"},
            "profitLoss": {"amount": "100000", "rate": "16.67"},
            "dailyProfitLoss": {"amount": "5000", "rate": "0.7"},
        },
        {   # 미국 — 평가/손익 필드가 빠져도 수량×가격으로 채운다
            "symbol": "AAPL", "name": "애플", "marketCountry": "US", "currency": "USD",
            "quantity": "2.5", "lastPrice": "200", "averagePurchasePrice": "160",
        },
        {"symbol": "000660", "name": "SK하이닉스", "currency": "KRW", "quantity": "0",
         "lastPrice": "1", "averagePurchasePrice": "1"},  # 수량 0 — 제외
    ]
}


def test_parse_fallbacks():
    item = parse_holding_item(SAMPLE["items"][1])
    assert item["market_value"] == 500.0
    assert item["purchase_amount"] == 400.0
    assert item["pnl"] == 100.0
    assert abs(item["pnl_pct"] - 25.0) < 1e-9
    assert parse_holding_item(SAMPLE["items"][2]) is None
    assert parse_holding_item({"symbol": "X", "quantity": "abc"}) is None


def test_summary_by_currency_and_krw_total():
    data = summarize_holdings(SAMPLE, {"KRW": 1_000_000.0, "USD": 50.0}, 1400.0, {"005930"})
    assert [i["symbol"] for i in data["items"]] == ["005930", "AAPL"]
    assert data["items"][0]["bot_managed"] is True and data["items"][1]["bot_managed"] is False
    krw, usd = data["by_currency"]["KRW"], data["by_currency"]["USD"]
    assert krw["count"] == 1 and krw["market_value"] == 700000 and krw["total"] == 1_700_000
    assert usd["count"] == 1 and usd["market_value"] == 500 and usd["total"] == 550
    t = data["total_krw"]
    assert t["market_value"] == 700000 + 500 * 1400
    assert t["cash"] == 1_000_000 + 50 * 1400
    assert t["total"] == t["market_value"] + t["cash"]
    assert t["pnl"] == 100000 + 100 * 1400


def test_no_rate_with_usd_means_no_total():
    data = summarize_holdings(SAMPLE, {"KRW": 0.0, "USD": None}, None)
    assert data["total_krw"] is None
    assert data["by_currency"]["USD"]["market_value"] == 500


def test_krw_only_needs_no_rate():
    only_krw = {"items": [SAMPLE["items"][0]]}
    data = summarize_holdings(only_krw, {"KRW": 100.0, "USD": 0.0}, None)
    assert data["total_krw"]["total"] == 700100
    assert data["by_currency"]["USD"]["pnl_pct"] is None


def test_empty_holdings():
    data = summarize_holdings({}, {"KRW": None, "USD": None}, 1400.0)
    assert data["items"] == []
    assert data["total_krw"]["total"] == 0


if __name__ == "__main__":
    for name, fn in list(globals().items()):
        if name.startswith("test_") and callable(fn):
            fn()
            print(f"OK  {name}")
    print("all passed")
