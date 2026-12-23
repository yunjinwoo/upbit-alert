import requests
import json
import threading
import time
from datetime import datetime
from dataclasses import asdict
from app.config import Config
from app.utils.db_manager import save_stock_alert_to_db, init_db, save_api_token, get_api_token, save_stock_raw_data, save_daily_market_cap, save_daily_investor_trend, save_stock_investor_daily, save_sector_index_daily, save_sector_stocks_daily, get_signal_score_batch, save_hts_top_view, save_job_run_log, get_market_cap_history, save_top_interest_daily, save_top_gainers_snapshot, get_recent_avg_volume, get_stock_class_updated_at
from app.core.kis_models import RequestHeader, RequestQueryParam, MarketCapQueryParam, FluctuationRankingResponse, MarketCapRankingResponse, StockInvestorDailyItem
from app.core.upbit_monitor import send_slack_msg
from app.core.stock_digest import send_stock_digest
from app.core.dart_disclosure import collect_dart_disclosures, refresh_corp_codes
from app.core.stock_class import collect_stock_class
from app.utils.google_sheets import save_signal_score_to_sheet, save_signal_score_readme, save_investor_ranking_to_sheet
from app.utils.sync_client import push_all_tables_to_server, push_top_gainers_to_server
from app.utils.logger import get_logger

logger = get_logger()

# 토큰 전역 변수
ACCESS_TOKEN = None
# 메모리의 ACCESS_TOKEN 을 받은 날짜. API 서버(main.py api)처럼 며칠씩 떠 있는 프로세스가
# 첫날 받은 토큰을 24시간 넘게 들고 있지 않도록, 날짜가 바뀌면 ensure_access_token 이 다시 받는다.
ACCESS_TOKEN_DATE = None


def _today() -> str:
    return datetime.now().strftime('%Y-%m-%d')


def get_access_token():
    """OAuth2 토큰 발급 (DB 조회 우선)"""
    global ACCESS_TOKEN, ACCESS_TOKEN_DATE

    db_token = get_api_token('KIS')
    if db_token:
        logger.info("💾 DB에서 오늘 유효한 토큰을 불러왔습니다.")
        ACCESS_TOKEN = db_token
        ACCESS_TOKEN_DATE = _today()
        return ACCESS_TOKEN

    return _issue_access_token()


def ensure_access_token():
    """메모리 토큰이 없거나 어제 받은 것이면 다시 받는다(DB 의 오늘 토큰 우선).
    만료 응답 뒤 재발급(kis_get)과 별개로, 만료되기 전에 미리 바꿔 첫 요청 실패를 줄인다."""
    if ACCESS_TOKEN is None or ACCESS_TOKEN_DATE != _today():
        get_access_token()
    return ACCESS_TOKEN


def _issue_access_token():
    """KIS 에 새 토큰을 요청해 전역 변수와 DB 에 저장한다. 실패하면 None."""
    global ACCESS_TOKEN, ACCESS_TOKEN_DATE
    logger.info("📡 새로운 토큰 발급을 시도합니다...")
    url = f"{Config.KIS_URL_BASE}/oauth2/tokenP"
    headers = {"content-type": "application/json"}
    body = {
        "grant_type": "client_credentials",
        "appkey": Config.KIS_APP_KEY,
        "appsecret": Config.KIS_APP_SECRET
    }
    
    try:
        res = requests.post(url, headers=headers, data=json.dumps(body), timeout=10)
        if res.status_code == 200:
            ACCESS_TOKEN = res.json().get("access_token")
            ACCESS_TOKEN_DATE = _today()
            save_api_token('KIS', ACCESS_TOKEN)
            logger.info("✅ 새로운 토큰이 발급되어 DB에 저장되었습니다.")
            return ACCESS_TOKEN
        else:
            logger.error(f"❌ 토큰 발급 실패: {res.status_code} - {res.text}")
            return None
    except Exception as e:
        logger.error(f"❌ 토큰 요청 중 에러: {e}")
        return None


# 토큰을 새로 받아야 풀리는 KIS 오류 코드 — EGW00121: 유효하지 않은 token, EGW00123: 기간이 만료된 token
TOKEN_ERROR_CODES = ('EGW00121', 'EGW00123')
TOKEN_REISSUE_INTERVAL_SEC = 60  # KIS 는 토큰 발급을 1분에 1회로 제한한다
_token_lock = threading.Lock()
_last_reissue_at = None  # 마지막 재발급 시도 시각(time.monotonic)


def _is_token_error(res) -> bool:
    """토큰 만료/무효 응답인지. KIS 는 만료를 401 이 아니라 500 + msg_cd=EGW00123 으로 주기도 해서
    상태 코드만 보면 놓친다(2026-12-08~16 상승률 순위 수집이 통째로 빠진 원인)."""
    if res.status_code == 401:
        return True
    try:
        data = res.json()
    except ValueError:
        return False
    return isinstance(data, dict) and data.get('msg_cd') in TOKEN_ERROR_CODES


def renew_access_token(bad_token):
    """거절당한 bad_token 을 대신할 토큰을 구한다. 못 구하면 None.
    get_access_token() 은 DB 의 발급일이 오늘이면 만료된 토큰도 그대로 돌려주므로 재발급엔 쓸 수 없다.
    다른 스레드·프로세스가 먼저 받아 둔 토큰이 있으면 그걸 쓰고, 없을 때만 새로 발급한다."""
    global ACCESS_TOKEN, ACCESS_TOKEN_DATE, _last_reissue_at
    with _token_lock:
        if ACCESS_TOKEN and ACCESS_TOKEN != bad_token:
            return ACCESS_TOKEN
        db_token = get_api_token('KIS')
        if db_token and db_token != bad_token:
            ACCESS_TOKEN = db_token
            ACCESS_TOKEN_DATE = _today()
            return ACCESS_TOKEN
        now = time.monotonic()
        if _last_reissue_at is not None and now - _last_reissue_at < TOKEN_REISSUE_INTERVAL_SEC:
            return None
        _last_reissue_at = now
        token = _issue_access_token()
        return token if token and token != bad_token else None


def kis_get(url, headers, params=None, timeout=10):
    """KIS 시세 조회 공용 GET — 토큰이 만료됐으면 새 토큰으로 한 번만 다시 부른다.
    KIS 조회는 requests.get 대신 모두 이 함수를 거친다(호출부마다 만료 처리를 따로 두면 빠지는 곳이 생긴다).
    토큰을 못 구하면 원래 응답을 그대로 돌려줘 호출부가 평소처럼 오류를 기록하게 한다."""
    res = requests.get(url, headers=headers, params=params, timeout=timeout)
    if not _is_token_error(res):
        return res
    logger.info("🔑 KIS 토큰이 만료되어 재발급을 시도합니다.")
    token = renew_access_token(headers['authorization'].removeprefix('Bearer '))
    if token is None:
        return res
    return requests.get(url, headers={**headers, 'authorization': f'Bearer {token}'}, params=params, timeout=timeout)

# 코스피/코스닥 지수 + 세부 업종 코드 (KIS 국내업종 구분별전체시세 FHPUP02140000 조회로 확인한 실제 코드)
SECTOR_NAMES = {
    '0001': '코스피', '1001': '코스닥', '2001': '코스피200',
    # 코스피 세부업종
    '0002': '코스피 대형주', '0003': '코스피 중형주', '0004': '코스피 소형주',
    '0005': '코스피 음식료·담배', '0006': '코스피 섬유·의류', '0007': '코스피 종이·목재',
    '0008': '코스피 화학', '0009': '코스피 제약', '0010': '코스피 비금속',
    '0011': '코스피 금속', '0012': '코스피 기계·장비', '0013': '코스피 전기·전자',
    '0014': '코스피 의료·정밀기기', '0015': '코스피 운송장비·부품', '0016': '코스피 유통',
    '0017': '코스피 전기·가스', '0018': '코스피 건설', '0019': '코스피 운송·창고',
    '0020': '코스피 통신', '0021': '코스피 금융', '0024': '코스피 증권',
    '0025': '코스피 보험', '0026': '코스피 일반서비스', '0027': '코스피 제조',
    '0028': '코스피 부동산', '0029': '코스피 IT서비스', '0030': '코스피 오락·문화',
    # 코스닥 세부업종
    '1006': '코스닥 일반서비스', '1009': '코스닥 제조', '1010': '코스닥 건설',
    '1011': '코스닥 유통', '1013': '코스닥 운송·창고', '1014': '코스닥 금융',
    '1015': '코스닥 오락·문화', '1019': '코스닥 음식료·담배', '1020': '코스닥 섬유·의류',
    '1021': '코스닥 종이·목재', '1023': '코스닥 화학', '1024': '코스닥 제약',
    '1025': '코스닥 비금속', '1026': '코스닥 금속', '1027': '코스닥 기계·장비',
    '1028': '코스닥 전기·전자', '1029': '코스닥 의료·정밀기기', '1030': '코스닥 운송장비·부품',
    '1031': '코스닥 기타제조',
}

def fetch_sector_index_daily(iscd="0001", base_date=None):
    """업종 일자별지수 조회 (FHPUP02120000) — output2 배열 반환"""
    ensure_access_token()
    if ACCESS_TOKEN is None:
        logger.error("❌ KIS API 토큰이 없어 업종지수 데이터를 가져올 수 없습니다.")
        return []

    if base_date is None:
        base_date = datetime.now().strftime("%Y%m%d")

    url = f"{Config.KIS_URL_BASE}/uapi/domestic-stock/v1/quotations/inquire-index-daily-price"
    headers = {
        "content-type": "application/json",
        "authorization": f"Bearer {ACCESS_TOKEN}",
        "appkey": Config.KIS_APP_KEY,
        "appsecret": Config.KIS_APP_SECRET,
        "tr_id": "FHPUP02120000",
        "custtype": "P",
    }
    params = {
        "FID_COND_MRKT_DIV_CODE": "U",
        "FID_INPUT_ISCD": iscd,
        "FID_INPUT_DATE_1": base_date,
        "FID_PERIOD_DIV_CODE": "D",
    }

    sector_name = SECTOR_NAMES.get(iscd, iscd)

    try:
        res = kis_get(url, headers=headers, params=params)
        data = res.json()
        if data.get("rt_cd") != "0":
            logger.error(f"❌ 업종지수 API 오류: {data.get('msg1')}")
            return []
        records = data.get("output2", [])
        if records:
            saved = save_sector_index_daily(records, iscd, sector_name)
            logger.info(f"[업종지수] {sector_name}({iscd}) {saved}건 DB 저장")
        return records
    except Exception as e:
        logger.error(f"❌ 업종지수 조회 에러: {e}")
        return []


def fetch_sector_stocks(iscd):
    """업종 소속 종목 조회 (국내주식 등락률 순위 FHPST01700000 — 업종코드로 필터링) — 당일 스냅샷으로 DB 저장"""
    global ACCESS_TOKEN
    ensure_access_token()
    if ACCESS_TOKEN is None:
        logger.error("❌ KIS API 토큰이 없어 업종 소속 종목을 가져올 수 없습니다.")
        return []

    url = f"{Config.KIS_URL_BASE}/uapi/domestic-stock/v1/ranking/fluctuation"
    headers = {
        "content-type": "application/json",
        "authorization": f"Bearer {ACCESS_TOKEN}",
        "appkey": Config.KIS_APP_KEY,
        "appsecret": Config.KIS_APP_SECRET,
        "tr_id": "FHPST01700000",
        "custtype": "P",
    }
    params = {
        "fid_rsfl_rate2": "",
        "fid_cond_mrkt_div_code": "J",
        "fid_cond_scr_div_code": "20170",
        "fid_input_iscd": iscd,
        "fid_rank_sort_cls_code": "0",
        "fid_input_cnt_1": "0",
        "fid_prc_cls_code": "0",
        "fid_input_price_1": "",
        "fid_input_price_2": "",
        "fid_vol_cnt": "",
        "fid_trgt_cls_code": "0",
        "fid_trgt_exls_cls_code": "0",
        "fid_div_cls_code": "0",
        "fid_rsfl_rate1": "",
    }

    sector_name = SECTOR_NAMES.get(iscd, iscd)

    try:
        res = kis_get(url, headers=headers, params=params)
        data = res.json()
        if data.get("rt_cd") != "0":
            logger.error(f"❌ 업종 소속 종목 API 오류: {data.get('msg1')}")
            return []
        records = data.get("output", [])
        if records:
            # KIS API가 업종코드로 필터링 시 fid_rank_sort_cls_code를 무시하고 정렬이 뒤섞여 내려오므로
            # 등락률(prdy_ctrt) 내림차순으로 직접 정렬 후 순위를 다시 매긴다.
            records.sort(key=lambda r: float(r.get('prdy_ctrt', 0) or 0), reverse=True)
            for i, r in enumerate(records, start=1):
                r['data_rank'] = str(i)
            saved = save_sector_stocks_daily(records, iscd, sector_name)
            logger.info(f"[업종소속종목] {sector_name}({iscd}) {saved}건 DB 저장")
        return records
    except Exception as e:
        logger.error(f"❌ 업종 소속 종목 조회 에러: {e}")
        return []


def fetch_multi_stock_price(codes):
    """여러 종목의 현재가를 한 번에 조회 (관심종목 멀티종목 시세조회 FHKST11300006).
    KIS API는 1회 호출당 최대 30종목까지만 지원하므로, 30개 초과 시 내부적으로 나눠서 호출 후 합친다.
    실시간 조회 전용 — DB 미저장.
    """
    global ACCESS_TOKEN
    ensure_access_token()
    if ACCESS_TOKEN is None:
        logger.error("❌ KIS API 토큰이 없어 현재가를 가져올 수 없습니다.")
        return []

    url = f"{Config.KIS_URL_BASE}/uapi/domestic-stock/v1/quotations/intstock-multprice"
    headers = {
        "content-type": "application/json",
        "authorization": f"Bearer {ACCESS_TOKEN}",
        "appkey": Config.KIS_APP_KEY,
        "appsecret": Config.KIS_APP_SECRET,
        "tr_id": "FHKST11300006",
        "custtype": "P",
    }

    CHUNK = 30
    results = []
    for i in range(0, len(codes), CHUNK):
        chunk = codes[i:i + CHUNK]
        params = {}
        for idx, code in enumerate(chunk, start=1):
            params[f"FID_COND_MRKT_DIV_CODE_{idx}"] = "J"
            params[f"FID_INPUT_ISCD_{idx}"] = code
        try:
            res = kis_get(url, headers=headers, params=params)
            data = res.json()
            if data.get("rt_cd") != "0":
                logger.error(f"❌ 멀티종목 현재가 조회 오류: {data.get('msg1')}")
                continue
            results.extend(data.get("output", []))
        except Exception as e:
            logger.error(f"❌ 멀티종목 현재가 조회 에러: {e}")
    return results


def fetch_market_cap_ranking(mrkt_div_code="J", input_iscd="0000", div_cls_code="0", max_retries=2, max_pages=3):
    """시가총액 순위 종목 조회 (일별 1회 수집).
    KIS API는 1회 호출당 최대 30건만 반환하므로, 연속조회(tr_cont)로 최대 max_pages회
    이어붙여 최대 max_pages*30건까지 수집한다.
    401(토큰 만료)/일시적 오류 시 토큰을 재발급하고 페이지별 최대 max_retries회까지 재시도한다.
    (2026-07-09 코스피만 수집 누락된 사고 — 재시도 없이 그냥 넘어가던 게 원인)
    반환: 저장 성공 여부(bool)
    """
    global ACCESS_TOKEN
    ensure_access_token()
    if ACCESS_TOKEN is None:
        logger.error("❌ KIS API 토큰이 없어 시가총액 데이터를 가져올 수 없습니다.")
        return False

    url = f"{Config.KIS_URL_BASE}/uapi/domestic-stock/v1/ranking/market-cap"
    all_items = []
    request_tr_cont = None  # 첫 페이지는 미지정, 이후 페이지는 "N"(연속조회)

    for page in range(1, max_pages + 1):
        page_ok = False
        has_more = False

        for attempt in range(1, max_retries + 1):
            header_obj = RequestHeader(
                authorization=f"Bearer {ACCESS_TOKEN}",
                appkey=Config.KIS_APP_KEY,
                appsecret=Config.KIS_APP_SECRET,
                tr_id="FHPST01740000",
                custtype="P",
                tr_cont=request_tr_cont,
            )

            param_obj = MarketCapQueryParam(
                fid_cond_mrkt_div_code=mrkt_div_code,
                fid_input_iscd=input_iscd,
                fid_div_cls_code=div_cls_code,
            )

            logger.info(f"📡 [일별] 시가총액 순위 데이터 호출 중... (iscd={input_iscd}, page={page}/{max_pages}, 시도 {attempt}/{max_retries})")

            try:
                full_headers = header_obj.to_dict()
                full_params = asdict(param_obj)

                res = kis_get(url, headers=full_headers, params=full_params, timeout=10)
                raw_json = res.json() # 응답을 먼저 JSON으로 파싱

                # KIS 시가총액 API의 원본 응답을 상세히 로깅
                logger.info(f"--- [DEBUG] KIS 시가총액 API 원본 응답 (Status: {res.status_code}, page={page}) ---")
                logger.info(json.dumps(raw_json, ensure_ascii=False, indent=4))
                logger.info("-------------------------------------------------------")

                if res.status_code == 200:
                    response_obj = MarketCapRankingResponse.from_json(raw_json) # 새로 정의한 모델 사용

                    # API 타입과 함께 원본 데이터 DB에 저장
                    output_data = raw_json.get("output", [])
                    save_stock_raw_data(output_data, api_type="Market Cap Ranking")

                    if response_obj.rt_cd != "0":
                        logger.error(f"❌ KIS API 에러 (시가총액): {response_obj.msg1} ({response_obj.msg_cd})")
                    else:
                        all_items.extend(response_obj.output)
                        has_more = res.headers.get("tr_cont", "") == "M"
                        page_ok = True
                        break
                else:
                    logger.error(f"❌ 실패 (시가총액)! {res.status_code} - {res.text}")
            except Exception as e:
                logger.error(f"🔥 에러 (시가총액): {e}")

            if attempt < max_retries:
                time.sleep(2)

        if not page_ok:
            logger.error(f"❌ 시가총액 수집 최종 실패 (iscd={input_iscd}, page={page}, {max_retries}회 시도 모두 실패)")
            return False

        if not has_more:
            break
        request_tr_cont = "N"
        time.sleep(1)

    if not all_items:
        logger.error(f"❌ 시가총액 수집 실패 (iscd={input_iscd}, 수신 데이터 없음)")
        return False

    save_daily_market_cap(all_items, fid_input_iscd=input_iscd)
    logger.info(f"✅ 일별 시가총액 순위 데이터 저장 성공 ({len(all_items)}건)")
    return True

def get_stock_ranking():
    """상승률 순위 종목 조회 (국내주식 등락률 순위)"""
    if ACCESS_TOKEN is None:
        return []

    url = f"{Config.KIS_URL_BASE}/uapi/domestic-stock/v1/ranking/fluctuation"
    
    # 1. 헤더 객체 생성
    header_obj = RequestHeader(
        authorization=f"Bearer {ACCESS_TOKEN}",
        appkey=Config.KIS_APP_KEY,
        appsecret=Config.KIS_APP_SECRET,
        tr_id="FHPST01700000",
        custtype="P"
    )
    
    # 2. 쿼리 파라미터 객체 생성
    param_obj = RequestQueryParam(
        fid_rsfl_rate2="0",
        fid_cond_mrkt_div_code="J",
        fid_cond_scr_div_code="20170",
        fid_input_iscd="0000",
        fid_rank_sort_cls_code="0",
        fid_input_cnt_1="0",
        fid_prc_cls_code="0",
        fid_input_price_1="10000",
        fid_input_price_2="1000000",
        fid_vol_cnt="0",
        fid_trgt_cls_code="0",
        fid_trgt_exls_cls_code="0",
        fid_div_cls_code="0",
        fid_rsfl_rate1="0"
    )
    
    now_time = datetime.now().strftime('%H:%M:%S')
    logger.info(f"📡 [{now_time}] 순위 데이터 호출 중...")

    try:
        full_headers = header_obj.to_dict()
        full_params = asdict(param_obj)

        res = kis_get(url, headers=full_headers, params=full_params)

        if res.status_code != 200:
            logger.error(f"Response Status: {res.status_code}")

        raw_json = res.json()

        if res.status_code == 200:
            # 전체 응답 데이터 (최대 30개 등)를 API 타입과 함께 DB에 저장
            output_data = raw_json.get("output", [])
            save_stock_raw_data(output_data, api_type="Fluctuation Ranking")
            
            response_obj = FluctuationRankingResponse.from_json(raw_json)
            if response_obj.rt_cd != "0":
                logger.error(f"❌ KIS API 에러: {response_obj.msg1} ({response_obj.msg_cd})")
                return []
            logger.info(f"✅ 성공 ({len(response_obj.output)}건 파싱 완료)")
            return response_obj.output
        else:
            logger.error(f"❌ 실패! {res.status_code} - {res.text}")
            return []
    except Exception as e:
        logger.error(f"🔥 에러: {e}")
        return []

def fetch_ranking_preview(api_path: str, tr_id: str, params: dict, max_retries=2):
    """순위분석 신규 API 미리보기 조회 (DB 저장 없음 — 실제 반영 전 데이터 확인용).
    api_path: KIS_URL_BASE 이후 경로 (예: /uapi/domestic-stock/v1/ranking/volume-power)
    """
    global ACCESS_TOKEN
    ensure_access_token()
    if ACCESS_TOKEN is None:
        return {"error": "KIS API 토큰이 없습니다."}

    url = f"{Config.KIS_URL_BASE}{api_path}"

    for attempt in range(1, max_retries + 1):
        header_obj = RequestHeader(
            authorization=f"Bearer {ACCESS_TOKEN}",
            appkey=Config.KIS_APP_KEY,
            appsecret=Config.KIS_APP_SECRET,
            tr_id=tr_id,
            custtype="P"
        )
        try:
            res = kis_get(url, headers=header_obj.to_dict(), params=params, timeout=10)
            raw_json = res.json()

            if res.status_code == 200:
                if raw_json.get("rt_cd") != "0":
                    logger.error(f"❌ 순위분석 미리보기 API 에러 ({tr_id}): {raw_json.get('msg1')}")
                    return {"error": raw_json.get("msg1", "알 수 없는 오류")}
                # 응답 배열 키는 API마다 다름 (output / output1 / output2)
                output = raw_json.get("output") or raw_json.get("output1") or raw_json.get("output2") or []
                return {"output": output}
            else:
                logger.error(f"❌ 순위분석 미리보기 실패 ({tr_id})! {res.status_code} - {res.text}")
                return {"error": f"{res.status_code} - {res.text[:200]}"}
        except Exception as e:
            logger.error(f"🔥 순위분석 미리보기 에러 ({tr_id}): {e}")
            return {"error": str(e)}

        if attempt < max_retries:
            time.sleep(1)

    return {"error": "최종 실패 (재시도 초과)"}


def fetch_fluctuation_ranking(input_iscd="0000", rank_sort_cls_code="0", max_count=100, max_retries=2):
    """등락률 순위 조회 — KIS API는 1회 호출당 최대 30건만 반환하므로, 연속조회(tr_cont)로
    최대 max_count건(최대 100건 지원)까지 이어붙여 수집한다.
    fid_input_iscd="0000"(전체시장) 조회 시 fid_rank_sort_cls_code를 무시하고 정렬이 뒤섞여
    내려오는 경우가 있어(업종 필터링 때와 동일 증상) 등락률 기준으로 직접 재정렬 후 순위를 다시 매긴다.
    반환: {"output": [...]} 또는 {"error": "..."}
    """
    global ACCESS_TOKEN
    ensure_access_token()
    if ACCESS_TOKEN is None:
        return {"error": "KIS API 토큰이 없습니다."}

    url = f"{Config.KIS_URL_BASE}/uapi/domestic-stock/v1/ranking/fluctuation"
    all_items = []
    last_error = None  # 실패 사유 — 호출부가 실행 이력에 남긴다
    request_tr_cont = None  # 첫 페이지는 미지정, 이후 페이지는 "N"(연속조회)
    max_pages = -(-max_count // 30)  # ceil(max_count / 30)

    for page in range(1, max_pages + 1):
        page_ok = False
        has_more = False

        for attempt in range(1, max_retries + 1):
            header_obj = RequestHeader(
                authorization=f"Bearer {ACCESS_TOKEN}",
                appkey=Config.KIS_APP_KEY,
                appsecret=Config.KIS_APP_SECRET,
                tr_id="FHPST01700000",
                custtype="P",
                tr_cont=request_tr_cont,
            )
            params = {
                'fid_rsfl_rate2': '', 'fid_cond_mrkt_div_code': 'J', 'fid_cond_scr_div_code': '20170',
                'fid_input_iscd': input_iscd, 'fid_rank_sort_cls_code': rank_sort_cls_code,
                'fid_input_cnt_1': '0', 'fid_prc_cls_code': '0',
                'fid_input_price_1': '', 'fid_input_price_2': '',
                'fid_vol_cnt': '', 'fid_trgt_cls_code': '0', 'fid_trgt_exls_cls_code': '0',
                'fid_div_cls_code': '0', 'fid_rsfl_rate1': '',
            }
            try:
                res = kis_get(url, headers=header_obj.to_dict(), params=params, timeout=10)
                raw_json = res.json()

                if res.status_code == 200:
                    if raw_json.get('rt_cd') != '0':
                        last_error = raw_json.get('msg1')
                        logger.error(f"❌ 등락률 순위 API 오류: {last_error}")
                    else:
                        all_items.extend(raw_json.get('output', []))
                        has_more = res.headers.get('tr_cont', '') == 'M'
                        page_ok = True
                        break
                else:
                    last_error = f"{res.status_code} - {raw_json.get('msg1') or res.text[:200]}"
                    logger.error(f"❌ 등락률 순위 조회 실패! {res.status_code} - {res.text}")
            except Exception as e:
                last_error = str(e)
                logger.error(f"🔥 등락률 순위 조회 에러: {e}")

            if attempt < max_retries:
                time.sleep(1)

        if not page_ok:
            break
        if not has_more or len(all_items) >= max_count:
            break
        request_tr_cont = "N"
        time.sleep(1)

    if not all_items:
        return {"error": last_error or "수신 데이터 없음"}

    # fid_input_iscd="0000"(전체시장) 조회 시 정렬이 뒤섞여 내려오는 버그는 등락률(prdy_ctrt) 기준
    # 정렬(0:상승율순/1:하락율순)에서만 확인됨 — 다른 정렬 기준(시가대비/변동율)은 필드 매핑이
    # 불확실해 잘못 재정렬하지 않도록 API가 내려준 순서를 그대로 둔다.
    if rank_sort_cls_code in ('0', '1'):
        all_items.sort(key=lambda r: float(r.get('prdy_ctrt', 0) or 0), reverse=(rank_sort_cls_code == '0'))
    all_items = all_items[:max_count]
    for i, r in enumerate(all_items, start=1):
        r['data_rank'] = str(i)

    return {"output": all_items}


def fetch_fluctuation_ranking_combined(rank_sort_cls_code="0", max_retries=2):
    """등락률 순위 "전체시장" 조회 — KIS의 fid_input_iscd="0000"은 30건 하드캡+연속조회 미지원이라
    코스피(0001)+코스닥(1001)을 각각 조회해서 합치는 방식으로 최대 60건까지 수집한다.
    (실측 결과 코스피/코스닥 결과는 서로 겹치지 않음 — 코넥스/ETN 등 소수 종목만 "0000" 전용이라 여기선 제외)
    반환: {"output": [...]} 또는 {"error": "..."}
    """
    kospi = fetch_fluctuation_ranking(input_iscd="0001", rank_sort_cls_code=rank_sort_cls_code, max_count=30, max_retries=max_retries)
    kosdaq = fetch_fluctuation_ranking(input_iscd="1001", rank_sort_cls_code=rank_sort_cls_code, max_count=30, max_retries=max_retries)

    if 'error' in kospi and 'error' in kosdaq:
        return {"error": f"코스피: {kospi['error']} / 코스닥: {kosdaq['error']}"}

    seen = set()
    merged = []
    for label, result in (('코스피', kospi), ('코스닥', kosdaq)):
        if 'error' in result:
            continue
        for item in result['output']:
            item['market'] = label
            code = item.get('stck_shrn_iscd')
            if code in seen:
                continue
            seen.add(code)
            merged.append(item)

    # 등락률순(0/1)은 합친 뒤 다시 정렬해야 두 시장을 뒤섞은 전체 순위가 됨.
    # 시가대비/변동율(2~4)은 필드 매핑이 불확실해 각 시장 내부 순서를 그대로 이어붙이기만 한다.
    if rank_sort_cls_code in ('0', '1'):
        merged.sort(key=lambda r: float(r.get('prdy_ctrt', 0) or 0), reverse=(rank_sort_cls_code == '0'))
    for i, r in enumerate(merged, start=1):
        r['data_rank'] = str(i)

    return {"output": merged}


def filter_big_movers(items, min_rate, direction):
    """등락률 순위 응답에서 |등락률| >= min_rate 인 종목만 남긴다 (direction: 'up' 또는 'down').
    순위 응답은 등락률순으로 정렬돼 있으니, 받아 온 마지막 종목까지 기준을 넘으면
    그 뒤에도 기준을 넘는 종목이 더 있을 수 있다 → truncated=True 로 알려서 화면에 "더 있을 수 있음"을 띄운다.
    반환: (걸러진 목록 — 등락률 큰 순, truncated)
    """
    def rate(r):
        try:
            return float(r.get('prdy_ctrt', 0) or 0)
        except (TypeError, ValueError):
            return 0.0

    if direction == 'up':
        hit = [r for r in items if rate(r) >= min_rate]
        hit.sort(key=rate, reverse=True)
    else:
        hit = [r for r in items if rate(r) <= -min_rate]
        hit.sort(key=rate)
    truncated = bool(items) and len(hit) == len(items)
    return hit, truncated


def fetch_big_movers(min_rate=20.0, max_retries=2):
    """전일 대비 min_rate% 이상 오른 종목과 min_rate% 이상 내린 종목을 실시간으로 뽑는다 (DB 저장 없음).
    시총 상위 같은 유니버스로 좁히지 않고 코스피+코스닥 전체 등락률 순위에서 거른다 —
    급등·급락은 대개 작은 종목에서 나와서 유니버스를 좁히면 대부분 빠진다.
    "0000"(전체시장)은 30건 하드캡이라 시장별로 따로, 연속조회로 최대 100건까지 받아 거른다.
    반환: {"up": [...], "down": [...], "truncated": {"up": bool, "down": bool}, "errors": [...]}
          또는 4번 조회가 전부 실패하면 {"error": "..."}
    """
    out = {"up": [], "down": [], "truncated": {"up": False, "down": False}, "errors": []}
    ok_count = 0
    for direction, sort_code in (('up', '0'), ('down', '1')):
        for label, iscd in (('코스피', '0001'), ('코스닥', '1001')):
            result = fetch_fluctuation_ranking(input_iscd=iscd, rank_sort_cls_code=sort_code,
                                               max_count=100, max_retries=max_retries)
            if 'error' in result:
                out['errors'].append(f"{label} {'상승' if direction == 'up' else '하락'}: {result['error']}")
                continue
            ok_count += 1
            hit, truncated = filter_big_movers(result['output'], min_rate, direction)
            for r in hit:
                r['market'] = label
            out[direction].extend(hit)
            out['truncated'][direction] = out['truncated'][direction] or truncated

    if ok_count == 0:
        return {"error": " / ".join(out['errors']) or "수신 데이터 없음"}

    for direction in ('up', 'down'):
        out[direction].sort(key=lambda r: float(r.get('prdy_ctrt', 0) or 0), reverse=(direction == 'up'))
        for i, r in enumerate(out[direction], start=1):
            r['data_rank'] = str(i)
    return out


def fetch_top_gainers(hour: int, max_retries=2):
    """상승률 순위(전체시장 = 코스피+코스닥 합산, 등락률 내림차순) 시간대별 스냅샷 수집 (일 4회: 9시10분/12시10분/15시10분/18시10분).
    반환: 저장 성공 시 True. 조회에 실패하면 사유를 담아 예외를 던진다 —
    run_job_top_gainers 가 받아 실행 이력(job_run_log)에 남기고, 슬랙 요약에 그대로 나온다.
    """
    result = fetch_fluctuation_ranking_combined(rank_sort_cls_code="0", max_retries=max_retries)
    if 'error' in result:
        logger.error(f"❌ 상승률 순위 스냅샷 수집 실패 ({hour}시): {result['error']}")
        raise RuntimeError(result['error'])

    items = result['output']
    today_str = datetime.now().strftime('%Y-%m-%d')
    save_top_gainers_snapshot(items, today_str, hour)
    logger.info(f"✅ 상승률 순위 스냅샷 저장 성공 ({hour}시, {len(items)}건)")
    return True


def fetch_hts_top_view(max_retries=2):
    """HTS조회상위20종목 수집 후 종목별 현재가 조회(이름/가격/등락률)로 보강해서 저장 (시간별 1회).
    hts-top-view 응답엔 종목코드만 있어서, 종목당 1회씩 현재가 API를 추가 호출한다(최대 20회).
    반환: 저장 성공 여부(bool)
    """
    global ACCESS_TOKEN
    ensure_access_token()
    if ACCESS_TOKEN is None:
        logger.error("❌ KIS API 토큰이 없어 HTS조회상위 데이터를 가져올 수 없습니다.")
        return False

    url = f"{Config.KIS_URL_BASE}/uapi/domestic-stock/v1/ranking/hts-top-view"
    raw_items = None

    for attempt in range(1, max_retries + 1):
        header_obj = RequestHeader(
            authorization=f"Bearer {ACCESS_TOKEN}",
            appkey=Config.KIS_APP_KEY,
            appsecret=Config.KIS_APP_SECRET,
            tr_id="HHMCM000100C0",
            custtype="P"
        )
        try:
            res = kis_get(url, headers=header_obj.to_dict(), params={}, timeout=10)
            raw_json = res.json()

            if res.status_code == 200:
                if raw_json.get("rt_cd") != "0":
                    logger.error(f"❌ HTS조회상위 API 에러: {raw_json.get('msg1')}")
                else:
                    raw_items = raw_json.get("output1", [])
                    break
            else:
                logger.error(f"❌ HTS조회상위 실패! {res.status_code} - {res.text}")
        except Exception as e:
            logger.error(f"🔥 HTS조회상위 에러: {e}")

        if attempt < max_retries:
            time.sleep(2)

    if not raw_items:
        logger.error("❌ HTS조회상위 수집 최종 실패 (재시도 초과)")
        return False

    # 종목별 현재가(가격/등락률) + 기본조회(이름) 조합 — 코드당 2회, 실패해도 코드/순위는 유지
    # 주의: mrkt_div_cls_code가 'Q'인 항목도 코드 앞에 'Q'를 붙이면 조회 실패함(실측 확인) — 코드는 항상 그대로 사용
    price_url = f"{Config.KIS_URL_BASE}/uapi/domestic-stock/v1/quotations/inquire-price"
    info_url = f"{Config.KIS_URL_BASE}/uapi/domestic-stock/v1/quotations/search-stock-info"
    items = []
    for idx, raw in enumerate(raw_items, start=1):
        code = raw.get("mksc_shrn_iscd", "")
        market_div = raw.get("mrkt_div_cls_code", "")

        name, price, change_rate, prdy_vrss = None, None, None, None
        try:
            price_headers = RequestHeader(
                authorization=f"Bearer {ACCESS_TOKEN}",
                appkey=Config.KIS_APP_KEY,
                appsecret=Config.KIS_APP_SECRET,
                tr_id="FHKST01010100",
                custtype="P"
            ).to_dict()
            price_params = {"FID_COND_MRKT_DIV_CODE": "J", "FID_INPUT_ISCD": code}
            pres = kis_get(price_url, headers=price_headers, params=price_params, timeout=10)
            pdata = pres.json()
            if pres.status_code == 200 and pdata.get("rt_cd") == "0":
                out = pdata.get("output", {})
                price = out.get("stck_prpr")
                change_rate = out.get("prdy_ctrt")
                prdy_vrss = out.get("prdy_vrss")  # 전일대비(부호 포함) — 전일종가 = price - prdy_vrss
            else:
                logger.warning(f"[HTS조회상위] {code} 현재가 조회 실패: {pdata.get('msg1', pres.status_code)}")
        except Exception as e:
            logger.warning(f"[HTS조회상위] {code} 현재가 조회 에러: {e}")
        time.sleep(0.15)  # API 호출 간격 (초당 제한 여유있게 회피)

        try:
            info_headers = RequestHeader(
                authorization=f"Bearer {ACCESS_TOKEN}",
                appkey=Config.KIS_APP_KEY,
                appsecret=Config.KIS_APP_SECRET,
                tr_id="CTPF1002R",
                custtype="P"
            ).to_dict()
            info_params = {"PRDT_TYPE_CD": "300", "PDNO": code}
            ires = kis_get(info_url, headers=info_headers, params=info_params, timeout=10)
            idata = ires.json()
            if ires.status_code == 200 and idata.get("rt_cd") == "0":
                name = idata.get("output", {}).get("prdt_abrv_name")
            else:
                logger.warning(f"[HTS조회상위] {code} 종목명 조회 실패: {idata.get('msg1', ires.status_code)}")
        except Exception as e:
            logger.warning(f"[HTS조회상위] {code} 종목명 조회 에러: {e}")

        items.append({
            "rank": idx, "code": code, "market_div": market_div,
            "name": name, "price": price, "change_rate": change_rate, "prdy_vrss": prdy_vrss,
        })
        time.sleep(0.15)  # API 호출 간격 (초당 제한 여유있게 회피)

    now = datetime.now()
    save_hts_top_view(items, date=now.strftime('%Y-%m-%d'), hour=now.hour)
    logger.info(f"✅ HTS조회상위20종목 저장 성공 ({len(items)}건, {now.hour}시)")
    return True


def fetch_top_interest_stock(max_retries=2):
    """관심종목등록 상위 수집 (일별 1회). 네이버 인기검색종목(lastsearch2.naver)의 대체 지표 —
    해당 페이지는 robots.txt(Disallow: / for User-agent: *)로 크롤링이 막혀 있어, 비슷한 성격의
    KIS 공식 API(관심종목등록 건수 기준 순위)를 대신 사용한다. 종목명/가격/등락률/등록건수가
    한 번의 호출로 전부 내려와서 HTS조회상위와 달리 종목별 추가 호출이 필요 없다.
    반환: 저장 성공 여부(bool)
    """
    global ACCESS_TOKEN
    ensure_access_token()
    if ACCESS_TOKEN is None:
        logger.error("❌ KIS API 토큰이 없어 관심종목등록 상위 데이터를 가져올 수 없습니다.")
        return False

    url = f"{Config.KIS_URL_BASE}/uapi/domestic-stock/v1/ranking/top-interest-stock"
    raw_items = None

    for attempt in range(1, max_retries + 1):
        header_obj = RequestHeader(
            authorization=f"Bearer {ACCESS_TOKEN}",
            appkey=Config.KIS_APP_KEY,
            appsecret=Config.KIS_APP_SECRET,
            tr_id="FHPST01800000",
            custtype="P"
        )
        params = {
            "fid_input_iscd_2": "000000",
            "fid_cond_mrkt_div_code": "J",
            "fid_cond_scr_div_code": "20180",
            "fid_input_iscd": "0000",
            "fid_trgt_cls_code": "0",
            "fid_trgt_exls_cls_code": "0",
            "fid_input_price_1": "",
            "fid_input_price_2": "",
            "fid_vol_cnt": "",
            "fid_div_cls_code": "0",
            "fid_input_cnt_1": "1",
        }
        try:
            res = kis_get(url, headers=header_obj.to_dict(), params=params, timeout=10)
            raw_json = res.json()

            if res.status_code == 200:
                if raw_json.get("rt_cd") != "0":
                    logger.error(f"❌ 관심종목등록 상위 API 에러: {raw_json.get('msg1')}")
                else:
                    raw_items = raw_json.get("output", [])
                    break
            else:
                logger.error(f"❌ 관심종목등록 상위 실패! {res.status_code} - {res.text}")
        except Exception as e:
            logger.error(f"🔥 관심종목등록 상위 에러: {e}")

        if attempt < max_retries:
            time.sleep(2)

    if not raw_items:
        logger.error("❌ 관심종목등록 상위 수집 최종 실패 (재시도 초과)")
        return False

    items = [{
        "rank": int(r.get("data_rank", idx)),
        "code": r.get("mksc_shrn_iscd", ""),
        "name": r.get("hts_kor_isnm"),
        "market_div": r.get("mrkt_div_cls_name"),
        "price": r.get("stck_prpr"),
        "change_rate": r.get("prdy_ctrt"),
        "reg_count": r.get("inter_issu_reg_csnu"),
    } for idx, r in enumerate(raw_items, start=1)]

    now = datetime.now()
    save_top_interest_daily(items, date=now.strftime('%Y-%m-%d'))
    logger.info(f"✅ 관심종목등록 상위 저장 성공 ({len(items)}건)")
    return True


def fetch_investor_trend(exch_div="J", mrkt_div="1"):
    """투자자별 프로그램 매매동향 조회"""
    ensure_access_token()
    if ACCESS_TOKEN is None:
        return {"error": "토큰 없음"}

    url = f"{Config.KIS_URL_BASE}/uapi/domestic-stock/v1/quotations/investor-program-trade-today"

    header_obj = RequestHeader(
        authorization=f"Bearer {ACCESS_TOKEN}",
        appkey=Config.KIS_APP_KEY,
        appsecret=Config.KIS_APP_SECRET,
        tr_id="HHPPG046600C1",
        custtype="P"
    )

    params = {
        "EXCH_DIV_CLS_CODE": exch_div,   # J: KRX, NX: NXT, UN: 통합
        "MRKT_DIV_CLS_CODE": mrkt_div,   # 1: 코스피, 4: 코스닥
    }

    try:
        res = kis_get(url, headers=header_obj.to_dict(), params=params)
        raw_json = res.json()
        logger.info(f"[투자자별 매매동향] Status: {res.status_code}, Response: {json.dumps(raw_json, ensure_ascii=False)[:500]}")

        if res.status_code == 200 and raw_json.get('rt_cd') == '0':
            output1 = raw_json.get('output1', [])
            if output1:
                save_daily_investor_trend(output1, exch_div, mrkt_div)
                logger.info(f"[투자자별 매매동향] DB 저장 완료 ({len(output1)}건)")

        return raw_json
    except Exception as e:
        logger.error(f"[투자자별 매매동향] 오류: {e}")
        return {"error": str(e)}


def fetch_stock_investor_daily(codes: list, date_str: str = None):
    """시총 상위 종목들의 투자자매매동향(일별) 수집 및 저장.
    codes: [(code, name), ...] 형태의 리스트
    date_str: 'YYYYMMDD' 형식, 없으면 오늘
    반환: (saved_count, first_error_msg)
    """
    ensure_access_token()
    if ACCESS_TOKEN is None:
        msg = "KIS 토큰 없음 — 수집 중단"
        logger.error(msg)
        return 0, msg

    if not date_str:
        date_str = datetime.now().strftime('%Y%m%d')

    url = f"{Config.KIS_URL_BASE}/uapi/domestic-stock/v1/quotations/investor-trade-by-stock-daily"

    saved = 0
    first_error = None

    for code, name in codes:
        try:
            headers = RequestHeader(
                authorization=f"Bearer {ACCESS_TOKEN}",
                appkey=Config.KIS_APP_KEY,
                appsecret=Config.KIS_APP_SECRET,
                tr_id="FHPTJ04160001",
                custtype="P"
            ).to_dict()

            params = {
                "FID_COND_MRKT_DIV_CODE": "J",
                "FID_INPUT_ISCD": code,
                "FID_INPUT_DATE_1": date_str,
                "FID_ORG_ADJ_PRC": "",
                "FID_ETC_CLS_CODE": "1",
            }

            res = kis_get(url, headers=headers, params=params, timeout=8)
            data = res.json()

            if data.get("rt_cd") != "0":
                err_msg = data.get('msg1', '알 수 없는 오류')
                logger.warning(f"[투자자일별] {code} {name} — {err_msg}")
                if first_error is None:
                    first_error = f"{code} {name}: {err_msg}"
                time.sleep(0.3)
                continue

            items = [StockInvestorDailyItem.from_json(d) for d in data.get("output2", [])]
            if items:
                save_stock_investor_daily(code, name, items)
                saved += 1
                logger.info(f"[투자자일별] {code} {name} — {len(items)}건 저장")
            time.sleep(0.35)  # API 호출 간격
        except Exception as e:
            logger.error(f"[투자자일별] {code} 에러: {e}")
            if first_error is None:
                first_error = f"{code}: {e}"
            time.sleep(0.5)

    return saved, first_error


def send_signal_score_alerts(scores: list):
    """Signal Score 계산 결과 중 A등급 종목만 Slack으로 즉시 알림 발송.
    B등급(대시보드 노출)/C등급(저장만)은 여기서 알림을 보내지 않고
    signal_score_daily 테이블 저장만으로 처리(대시보드에서 등급 필터로 조회).
    """
    a_grade = [s for s in scores if s.get('grade') == 'A']
    if not a_grade:
        logger.info("[Signal Score] A등급 종목 없음 — Slack 알림 생략")
        return

    for s in a_grade:
        hts_bonus = s.get('hts_top_view_bonus_score', 0)
        top_interest_bonus = s.get('top_interest_bonus_score', 0)
        interest_bonus = hts_bonus + top_interest_bonus
        base_score = s['total'] - interest_bonus
        text = (
            f"🅰️ [Signal Score A등급] {s['name']}({s['code']}) 기본점수 {base_score}점"
            f"{f' + 관심도 보너스 {interest_bonus}점(HTS {hts_bonus}+관심등록 {top_interest_bonus})' if interest_bonus else ''} = 총점 {s['total']}점\n"
            f"모멘텀 {s['momentum_score']} | 수급 {s['supply_demand_score']} | "
            f"랭킹안정성 {s['rank_stability_score']} | 시장환경 {s['market_environment_score']} | "
            f"리스크 {s['risk_penalty_score']}\n"
            f"https://stock.naver.com/domestic/stock/{s['code']}/price"
        )
        send_slack_msg(text)
        logger.info(f"[Signal Score] A등급 알림 발송: {s['name']}({s['code']}) {s['total']}점")


def _log_job_run(job_name: str, description: str, api_used: str, start_time: datetime,
                  success: bool, count: int = None, error_message: str = None, trigger_type: str = 'auto'):
    """작업 실행 결과를 job_run_log 테이블에 기록 (동기화 관리 페이지 "처리 로그"용)."""
    end_time = datetime.now()
    save_job_run_log(
        job_name, description, api_used,
        start_time.strftime('%Y-%m-%d %H:%M:%S'),
        end_time.strftime('%Y-%m-%d %H:%M:%S'),
        success, count=count, error_message=error_message, trigger_type=trigger_type,
    )


# ── 스케줄 작업 — 자동(run_stock_monitor 루프)/수동(동기화 관리 페이지 버튼) 공용 ──────────

def run_job_hts_top_view(trigger_type: str = 'auto') -> bool:
    """HTS조회상위20종목 수집 실행 + 실행이력 기록."""
    start = datetime.now()
    error_message = None
    try:
        ok = fetch_hts_top_view()
    except Exception as e:
        ok = False
        error_message = str(e)
    _log_job_run('hts_top_view', 'HTS조회상위20종목 수집',
                 '/uapi/domestic-stock/v1/ranking/hts-top-view', start, ok,
                 error_message=error_message, trigger_type=trigger_type)
    return ok


def run_job_top_interest(trigger_type: str = 'auto') -> bool:
    """관심종목등록 상위 수집 실행 + 실행이력 기록."""
    start = datetime.now()
    error_message = None
    try:
        ok = fetch_top_interest_stock()
    except Exception as e:
        ok = False
        error_message = str(e)
    _log_job_run('top_interest', '관심종목등록 상위 수집',
                 '/uapi/domestic-stock/v1/ranking/top-interest-stock', start, ok,
                 error_message=error_message, trigger_type=trigger_type)
    return ok


def run_job_top_gainers(hour: int, trigger_type: str = 'auto') -> bool:
    """상승률 순위 스냅샷 수집 실행 + 실행이력 기록 (일 4회: 9시10분/12시10분/15시10분/18시10분)."""
    start = datetime.now()
    error_message = None
    try:
        ok = fetch_top_gainers(hour)
    except Exception as e:
        ok = False
        error_message = str(e)
    _log_job_run('top_gainers', f'상승률 순위 스냅샷 수집 ({hour}시)',
                 '/uapi/domestic-stock/v1/ranking/fluctuation', start, ok,
                 error_message=error_message, trigger_type=trigger_type)
    return ok


def run_job_investor_trend(trigger_type: str = 'auto') -> bool:
    """투자자별 프로그램 매매동향 수집(코스피/코스닥) 실행 + 실행이력 기록."""
    start = datetime.now()
    error_message = None
    count = 0
    try:
        for mrkt in ("1", "4"):
            fetch_investor_trend(exch_div="J", mrkt_div=mrkt)
            count += 1
            time.sleep(2)
        ok = True
    except Exception as e:
        ok = False
        error_message = str(e)
    _log_job_run('investor_trend', '투자자별 프로그램 매매동향 수집 (코스피/코스닥)',
                 '/uapi/domestic-stock/v1/quotations/investor-program-trade-today', start, ok,
                 count=count, error_message=error_message, trigger_type=trigger_type)
    return ok


def run_job_sector_index(trigger_type: str = 'auto') -> bool:
    """업종 일자별지수 + 업종 소속 종목 수집(코스피/코스닥/코스피200 + 세부 업종 전체) 실행 + 실행이력 기록."""
    start = datetime.now()
    error_message = None
    count = 0
    try:
        for iscd in SECTOR_NAMES:
            fetch_sector_index_daily(iscd=iscd)
            count += 1
            time.sleep(1)
            fetch_sector_stocks(iscd)
            count += 1
            time.sleep(1)
        ok = True
    except Exception as e:
        ok = False
        error_message = str(e)
    _log_job_run('sector_index', '업종 일자별지수 + 소속 종목 수집 (코스피/코스닥/코스피200 + 세부 업종)',
                 '/uapi/domestic-stock/v1/quotations/inquire-index-daily-price', start, ok,
                 count=count, error_message=error_message, trigger_type=trigger_type)
    return ok


def run_job_dart_disclosure(full: bool = False, trigger_type: str = 'auto') -> bool:
    """DART 공시 수집(OpenDART 공시검색) 실행 + 실행이력 기록. full=True 는 오늘치 끝까지 다시 훑기 + 오래된 행 정리."""
    start = datetime.now()
    error_message = None
    count = None
    try:
        result = collect_dart_disclosures(full=full)
        count = result['inserted']
        ok = True
    except Exception as e:
        ok = False
        error_message = str(e)
        logger.error(f"[DART] 공시 수집 실패: {e}")
    # 종목 검색용 상장사 고유번호 표 — 20시간 넘었을 때만 실제로 받는다(하루 한 번꼴). 실패해도 공시 수집과는 별개.
    try:
        refresh_corp_codes()
    except Exception as e:
        logger.warning(f"[DART] 상장사 고유번호 갱신 실패(다음 실행에서 재시도): {e}")
    _log_job_run('dart_disclosure_full' if full else 'dart_disclosure',
                 'DART 공시 수집 (오늘치 다시 훑기)' if full else 'DART 공시 수집',
                 'opendart /api/list.json', start, ok,
                 count=count, error_message=error_message, trigger_type=trigger_type)
    return ok


def run_job_stock_class(trigger_type: str = 'auto') -> bool:
    """종목별 시장·업종 표 갱신(토스 섹터 분류) 실행 + 실행이력 기록. 섹터마다 한 번씩 물어 1분 안팎 걸린다."""
    start = datetime.now()
    error_message = None
    count = None
    try:
        count = collect_stock_class()
        ok = True
    except Exception as e:
        ok = False
        error_message = str(e)
        logger.error(f"[종목 업종] 갱신 실패: {e}")
    _log_job_run('stock_class', '종목 시장·업종 갱신', 'toss /api/v1/sectors', start, ok,
                 count=count, error_message=error_message, trigger_type=trigger_type)
    return ok


def run_job_market_cap_morning_backup(trigger_type: str = 'auto') -> bool:
    """시가총액 순위(코스피+코스닥)만 수집하는 오전 백업 작업.
    Signal Score 계산/Slack 알림/시트 동기화는 하지 않는다 — 그건 15:40 정식 수집(
    run_job_market_cap_and_signal_score)에서만 하며, 이걸 오전에도 돌리면 아직 장 시작 전
    전일 종가 기준 데이터로 A등급 Slack 알림이 오전/오후 중복 발송되기 때문.
    이 백업은 15:40 수집이 그날 실패했을 때를 대비해 최소한 시가총액 데이터라도
    남겨두는 용도(같은 date 키라 15:40 수집이 성공하면 그 값으로 덮어써짐).
    반환: 시가총액 수집(코스피+코스닥)이 모두 성공했는지 여부.
    """
    start = datetime.now()
    error_message = None
    all_ok = True
    try:
        for iscd in ('0001', '1001'):
            ok = fetch_market_cap_ranking(mrkt_div_code='J', input_iscd=iscd)
            if not ok:
                all_ok = False
            time.sleep(2)
        if not all_ok:
            error_message = "시가총액 수집 일부 실패 (코스피/코스닥 중 하나 이상)"
    except Exception as e:
        all_ok = False
        error_message = str(e)

    _log_job_run('market_cap_morning_backup', '시가총액 수집 백업 (오전, Signal Score/Slack 알림 없음)',
                 '/uapi/domestic-stock/v1/ranking/market-cap', start, all_ok,
                 error_message=error_message, trigger_type=trigger_type)
    return all_ok


def run_job_market_cap_and_signal_score(trigger_type: str = 'auto') -> bool:
    """시가총액 순위 + 종목별 투자자 수집 → Signal Score 계산/저장/Slack알림/시트동기화까지 한 번에 실행.
    반환: 시가총액 수집(코스피+코스닥)이 모두 성공했는지 여부.
    """
    start = datetime.now()
    error_message = None
    count = None
    all_ok = True
    try:
        for iscd in ('0001', '1001'):
            ok = fetch_market_cap_ranking(mrkt_div_code='J', input_iscd=iscd)
            if not ok:
                all_ok = False
            time.sleep(2)

        if all_ok:
            cap_rows = get_market_cap_history(limit_dates=1, fid_input_iscd='combined')
            codes = [(r['code'], r['name']) for r in cap_rows]
            count = len(codes)
            if codes:
                fetch_stock_investor_daily(codes, date_str=datetime.now().strftime('%Y%m%d'))
            time.sleep(3)

            scores = get_signal_score_batch(fid_input_iscd='combined', save=True)
            logger.info(f"[Signal Score] {len(scores)}건 계산/저장 완료")
            send_signal_score_alerts(scores)
            save_signal_score_to_sheet(scores)
            save_investor_ranking_to_sheet(days=10, top_n=40)
        else:
            error_message = "시가총액 수집 일부 실패 (코스피/코스닥 중 하나 이상)"
    except Exception as e:
        all_ok = False
        error_message = str(e)

    _log_job_run('market_cap_signal_score', '시가총액 수집 + 종목별 투자자 + Signal Score 계산/알림',
                 '/uapi/domestic-stock/v1/ranking/market-cap', start, all_ok,
                 count=count, error_message=error_message, trigger_type=trigger_type)
    return all_ok


def run_job_remote_sync(trigger_type: str = 'auto') -> bool:
    """원격 서버로 전체 데이터 동기화 실행 + 실행이력 기록."""
    start = datetime.now()
    error_message = None
    ok = True
    try:
        result = push_all_tables_to_server()
        logger.info(f"[동기화] 전송 결과: {result}")
    except Exception as e:
        ok = False
        error_message = str(e)
    _log_job_run('remote_sync', '원격 서버 전체 데이터 동기화', '내부 API (자체 서버 /api/sync/push)',
                 start, ok, error_message=error_message, trigger_type=trigger_type)
    return ok


def run_job_top_gainers_sync(trigger_type: str = 'auto') -> bool:
    """상승률 순위 전용 원격 동기화 실행 + 실행이력 기록 (평일 18:20, 마지막 스냅샷 직후 1회)."""
    start = datetime.now()
    error_message = None
    ok = True
    try:
        result = push_top_gainers_to_server()
        logger.info(f"[동기화-상승률순위] 전송 결과: {result}")
    except Exception as e:
        ok = False
        error_message = str(e)
    _log_job_run('top_gainers_sync', '상승률 순위 전용 원격 동기화', '내부 API (자체 서버 /api/sync/push)',
                 start, ok, error_message=error_message, trigger_type=trigger_type)
    return ok


def run_stock_monitor():
    logger.info("🚀 한국 주식 실시간 감시 시작!")
    init_db()
    save_signal_score_readme()

    while get_access_token() is None:
        logger.info("⏳ 4분 후 다시 시도합니다...")
        time.sleep(244) # 61 * 4

    last_notified = {}
    last_market_cap_date = None
    last_close_data_hour = None  # 14시 or 19시 수집 여부 (시간 단위로 추적)
    last_sync_date = None  # 20시 원격 서버 동기화 여부 (하루 1회)
    last_hts_top_view_hour = None  # HTS조회상위20종목 매시간 수집 여부 (시간 단위로 추적)
    last_top_interest_date = None  # 관심종목등록 상위 일 1회 수집 여부
    last_top_gainers_hour = None  # 상승률 순위 스냅샷 9:10/12:10/15:10/18:10 수집 여부 (시간 단위로 추적)
    last_top_gainers_sync_date = None  # 상승률 순위 전용 동기화(18:20) 여부 (하루 1회)
    last_market_cap_morning_date = None  # 시가총액 수집 오전 백업(8:30) 여부 (하루 1회)
    last_evening_digest_date = None  # 19시 30분 주식 요약 알림 여부 (하루 1회)
    last_dart_slot = None  # DART 공시 수집 10분 칸 (평일 8~20시)
    last_dart_full_date = None  # DART 공시 오늘치 다시 훑기(19:40) 여부 (하루 1회)
    last_stock_class_slot = None  # 종목 시장·업종 갱신을 시도한 시간 칸 (실패하면 다음 시간에 재시도)
    if not Config.DART_API_KEY:
        logger.warning("⚠️ DART_API_KEY 가 없어 DART 공시 수집은 건너뜁니다 (.env 에 넣고 재시작하면 시작)")

    while True:
        try:
            now = datetime.now()
            today_str = now.strftime('%Y-%m-%d')

            # 평일 8시 이후 첫 루프 — 종목 시장·업종 갱신 (하루 1회, 토스 키가 있을 때만). 배포로 재시작해도
            # 오늘 받은 표가 있으면 건너뛴다. 표가 아예 없으면(첫 배포) 시각·요일과 상관없이 바로 받는다.
            class_slot = f"{today_str}-{now.hour}"
            if Config.TOSS_CLIENT_ID and last_stock_class_slot != class_slot:
                class_updated = get_stock_class_updated_at()
                if class_updated is None or (
                        now.weekday() < 5 and 8 <= now.hour < 20 and not class_updated.startswith(today_str)):
                    logger.info("⏰ [스케줄] 종목 시장·업종 갱신 시작")
                    run_job_stock_class()
                last_stock_class_slot = class_slot

            # 평일 8:30 — 시가총액 수집 오전 백업 (Signal Score/Slack 알림 없이 시가총액만, 하루 1회)
            # 15:40 정식 수집이 그날 실패하는 경우를 대비한 안전망 — 같은 date 키라 15:40 수집이
            # 성공하면 그 값으로 덮어써진다.
            if now.weekday() < 5 and now.hour == 8 and now.minute >= 30 and last_market_cap_morning_date != today_str:
                logger.info("⏰ [스케줄] 8시 30분 시가총액 수집 백업 시작")
                if run_job_market_cap_morning_backup():
                    last_market_cap_morning_date = today_str
                else:
                    logger.warning("⚠️ 시가총액 수집 백업 실패 — 다음 루프에서 재시도합니다.")

            # 평일 장중(09~15시) 매시 10분 이후 첫 루프 — HTS조회상위20종목 수집 (시간당 1회)
            if now.weekday() < 5 and 9 <= now.hour <= 15 and now.minute >= 10:
                run_key = f"{today_str}-{now.hour}"
                if last_hts_top_view_hour != run_key:
                    logger.info(f"⏰ [스케줄] {now.hour}시 HTS조회상위20종목 수집 시작")
                    if run_job_hts_top_view():
                        last_hts_top_view_hour = run_key
                    else:
                        logger.warning("⚠️ HTS조회상위 수집 실패 — 다음 루프에서 재시도합니다.")

            # 평일 9:10/12:10/15:10/18:10 — 상승률 순위 스냅샷 수집 (일 4회)
            if now.weekday() < 5 and now.hour in (9, 12, 15, 18) and now.minute >= 10:
                run_key = f"{today_str}-{now.hour}"
                if last_top_gainers_hour != run_key:
                    logger.info(f"⏰ [스케줄] {now.hour}시 10분 상승률 순위 스냅샷 수집 시작")
                    if run_job_top_gainers(now.hour):
                        last_top_gainers_hour = run_key
                    else:
                        logger.warning("⚠️ 상승률 순위 스냅샷 수집 실패 — 다음 루프에서 재시도합니다.")

            # 평일 18:20 — 상승률 순위 전용 원격 동기화 (하루 1회, 마지막 18:10 스냅샷 직후)
            if now.weekday() < 5 and now.hour == 18 and now.minute >= 20 and last_top_gainers_sync_date != today_str:
                logger.info("⏰ [스케줄] 18시 20분 상승률 순위 전용 동기화 시작")
                if run_job_top_gainers_sync():
                    last_top_gainers_sync_date = today_str
                else:
                    logger.warning("⚠️ 상승률 순위 전용 동기화 실패 — 다음 루프에서 재시도합니다.")

            # 평일 16시 — 관심종목등록 상위 수집 (하루 1회, 장마감 직후)
            if now.weekday() < 5 and now.hour == 16 and last_top_interest_date != today_str:
                logger.info("⏰ [스케줄] 16시 관심종목등록 상위 수집 시작")
                if run_job_top_interest():
                    last_top_interest_date = today_str
                else:
                    logger.warning("⚠️ 관심종목등록 상위 수집 실패 — 다음 루프에서 재시도합니다.")

            # 평일 14시 또는 19시 — 투자자별 매매동향 + 업종지수 수집 (시간당 1회)
            # 14시는 장중이라 업종지수는 잠정치로 저장되고, 19시(장마감 후)에 확정치로 덮어써진다.
            if now.weekday() < 5 and now.hour in (14, 19):
                run_key = f"{today_str}-{now.hour}"
                if last_close_data_hour != run_key:
                    logger.info(f"⏰ [스케줄] {now.hour}시 데이터 수집 시작")
                    run_job_investor_trend()
                    logger.info("✅ [스케줄] 투자자별 매매동향 수집 완료 (코스피/코스닥)")
                    run_job_sector_index()
                    logger.info("✅ [스케줄] 업종 일자별지수 수집 완료 (코스피/코스닥/코스피200 + 세부 업종)")
                    last_close_data_hour = run_key

            # 평일 20시 — 원격 서버로 전체 데이터 자동 전송 ("동기화 관리" 페이지의 수동 전송과 동일 로직)
            # 14/19시 투자자별 매매동향·업종지수 수집까지 끝난 뒤에 보내기 위해 20시로 분리함.
            if now.weekday() < 5 and now.hour == 20 and last_sync_date != today_str:
                logger.info("⏰ [스케줄] 20시 원격 서버 동기화 시작")
                run_job_remote_sync()
                last_sync_date = today_str

            # 매일 19:30 이후 첫 루프 — 최신 Signal Score/토스 스크리닝 후보 요약을 Slack으로 (하루 1회, 새 API 호출 없음)
            # 주말엔 금요일 데이터가 그대로 나가며, 메시지의 기준일로 구분된다. 같은 내용은 /stock-digest 페이지.
            if (now.hour, now.minute) >= (19, 30) and last_evening_digest_date != today_str:
                logger.info("⏰ [스케줄] 19시 30분 주식 요약 알림 시작")
                try:
                    send_stock_digest(send_slack_msg)
                except Exception as e:
                    logger.error(f"⚠️ 19시 30분 주식 요약 알림 실패: {e}")
                last_evening_digest_date = today_str

            # 평일 8~20시 10분마다 — DART 공시 수집(새 공시만, 보통 API 1~2회). 밤·주말 공시는 다음 실행이
            # 마지막 접수일부터 이어 받는다. 19:40 이후 하루 한 번은 오늘치를 끝까지 다시 훑어 빠진 걸 채운다.
            if Config.DART_API_KEY and now.weekday() < 5 and 8 <= now.hour < 20:
                if (now.hour, now.minute) >= (19, 40) and last_dart_full_date != today_str:
                    run_job_dart_disclosure(full=True)
                    last_dart_full_date = today_str  # 실패해도 다음 10분 칸 증분 수집이 이어 받는다
                    last_dart_slot = f"{today_str}-{now.hour}-{now.minute // 10}"
                else:
                    slot = f"{today_str}-{now.hour}-{now.minute // 10}"
                    if last_dart_slot != slot:
                        run_job_dart_disclosure()
                        last_dart_slot = slot

            # 장 운영 시간 외 대기
            if now.hour < 8 or now.hour >= 20:
                time.sleep(240) # 60 * 4
                continue
            if now.weekday() >= 5:
                # 4시간씩 자되 19:30 저녁 요약 시각은 넘기지 않게 그 직전까지만 잔다
                until_digest = (now.replace(hour=19, minute=30, second=0, microsecond=0) - now).total_seconds()
                time.sleep(min(14400, until_digest) if until_digest > 0 else 14400) # 3600 * 4
                continue

            # 일 1회 시가총액 데이터 수집 + 종목별 투자자 수집 + Signal Score 계산 (오후 3시 40분쯤, 장 마감 후)
            # 코스피/코스닥 중 하나라도 수집 실패하면 last_market_cap_date를 갱신하지 않아
            # 다음 루프(약 2분 후)에 전체를 재시도한다 (2026-07-09 코스피 누락 사고 재발 방지).
            if now.hour == 15 and now.minute >= 40 and last_market_cap_date != today_str:
                if run_job_market_cap_and_signal_score():
                    last_market_cap_date = today_str
                else:
                    logger.warning("⚠️ 시가총액 수집 일부 실패 — last_market_cap_date 갱신 보류, 다음 루프에서 재시도합니다.")

            stocks = get_stock_ranking()
            for stock in stocks:
                name = stock.hts_kor_isnm
                code = stock.stck_shrn_iscd
                price = stock.stck_prpr
                change_rate = stock.prdy_ctrt
                acml_vol = float(stock.acml_vol if stock.acml_vol else 0)  # 당일 누적거래량(장중 실시간)

                # 전일 대비(prdy_vol_rvrt) 대신 최근 N거래일 평균 거래량 대비 배수로 계산
                avg_info = get_recent_avg_volume(code, avg_days=Config.STOCK_VOL_AVG_LOOKBACK)
                vol_ratio = (acml_vol / avg_info['avg_volume']) if avg_info['avg_volume'] else 0

                if code not in last_notified or (now - last_notified[code]).seconds > 3600:
                    logger.info(f"🔥 [포착] {name}({code}) | 등락: {change_rate}% | 거래량배수(최근{avg_info['days_used']}일평균): {vol_ratio:.2f}배")
                    save_stock_alert_to_db(
                        code=code, name=name, price=price,
                        change_rate=change_rate, volume=stock.acml_vol,
                        volume_power="0", market_cap="-",
                        reason=f"최근 {avg_info['days_used']}일 평균 거래량 대비 {vol_ratio:.2f}배",
                        url=f"https://stock.naver.com/domestic/stock/{code}/price"
                        )
                    last_notified[code] = now
            time.sleep(120) # 30 * 4
        except Exception as e:
            logger.error(f"❌ 에러: {e}")
            time.sleep(40) # 10 * 4

if __name__ == "__main__":
    run_stock_monitor()
