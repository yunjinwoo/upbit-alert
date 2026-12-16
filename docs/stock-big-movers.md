# 급등·급락 종목 (전일 대비 ±20% 이상)

상태: ✅ 구현 (2026-12-16) · 조회 전용, DB 저장 없음

## 무엇

`/top-gainers?tab=movers` (데이터 조회 → 상승률 순위 → "급등·급락" 탭).
코스피+코스닥 **전체**에서 전일 대비 기준(기본 ±20%)을 넘게 오른 종목과 내린 종목을 좌우 두 표로 보여준다.
기준은 화면에서 1~30% 사이로 바꿀 수 있다(국내 가격제한폭이 ±30%).

## 왜 이렇게

- 시총 상위 유니버스(`stock_screening_daily`)로 좁히지 않는다. 하루 20% 넘게 움직이는 종목은 대부분 중소형주라 좁히면 거의 다 빠진다.
- KIS `fid_input_iscd="0000"`(전체시장)은 30건 하드캡이라, 코스피(0001)·코스닥(1001)을 따로, 상승률순·하락률순으로 각각 연속조회해 시장별 최대 100건을 받아 거른다(4번 조회).
- 받아 온 순위의 끝 종목까지 기준을 넘으면 그 뒤에 더 있을 수 있어서 화면에 "더 있을 수 있음" 경고를 띄운다.
- 한 시장 조회가 실패해도 나머지 결과는 보여주고 실패 사유를 함께 띄운다. 4번 다 실패할 때만 오류.

## 코드

- `stock_monitor.fetch_big_movers(min_rate)` / `filter_big_movers(items, min_rate, direction)`
- `GET /api/top-gainers/big-movers?min_rate=20` — 응답 `up`, `down`, `truncated`, `errors`
- 화면: `templates/top_gainers.html` 의 `loadMovers()`
- 테스트: `python tests/test_big_movers.py` (KIS 는 목으로 대신)
