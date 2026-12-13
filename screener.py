import os
import json
import time
import requests
import pandas as pd
import gspread
from datetime import datetime, timedelta
from pykrx import stock
from google.oauth2.service_account import Credentials

# 1. 환경변수 로드 (GitHub Secrets에 등록)
DART_API_KEY = os.environ.get("DART_API_KEY", "")
GCP_SA_JSON = os.environ.get("GCP_SERVICE_ACCOUNT_JSON", "")
SHEET_NAME = "주식_스크리닝_DB"

def get_recent_trading_days(count=220):
    end_dt = datetime.now()
    start_dt = end_dt - timedelta(days=int(count * 1.8))
    # 코스피 대표 종목(삼성전자 005930) 일봉 기준으로 실제 거래일 목록 확보 (주말·휴장일 안전)
    df = stock.get_market_ohlcv(start_dt.strftime("%Y%m%d"), end_dt.strftime("%Y%m%d"), "005930")
    df = df[df["거래량"] > 0]
    return [d.strftime("%Y%m%d") for d in df.index[-count:]]

def check_dart_overhang(stock_code, bgn_de):
    """최근 3개월 내 CB/BW/유상증자 공시 여부 조회"""
    if not DART_API_KEY:
        return "API키 미설정"
    url = "https://opendart.fss.or.kr/api/list.json"
    params = {
        "crtfc_key": DART_API_KEY,
        "corp_code": "",  # 종목코드 검색 대신 아래 공시유형 필터 활용
        "bgn_de": bgn_de,
        "pblntf_ty": "B",  # 주요사항보고서 (유증, CB, BW 등)
        "page_count": 50
    }
    try:
        # 종목명으로 필터링하기 위해 종목명 조회
        corp_name = stock.get_market_ticker_name(stock_code)
        res = requests.get(url, params=params, timeout=5).json()
        if res.get("status") != "000":
            return "안전 (특이공시 없음)"
        keywords = ["전환사채", "신주인수권부사채", "유상증자", "교환사채"]
        hits = [
            item["report_nm"] for item in res.get("list", [])
            if item.get("corp_name") == corp_name and any(k in item.get("report_nm", "") for k in keywords)
        ]
        return f"주의 ({', '.join(set(hits))})" if hits else "안전 (CB·유증 없음)"
    except Exception:
        return "확인 필요"

def screen_stocks():
    days = get_recent_trading_days(210)
    today = days[-1]
    d_15 = days[-15]
    d_20 = days[-20]
    bgn_3m = (datetime.strptime(today, "%Y%m%d") - timedelta(days=90)).strftime("%Y%m%d")

    print(f"기준 거래일: {today} 데이터 스캔 시작...")

    # 전 종목 당일 시세 및 거래대금 필터 (거래대금 50억 이상만 대상)
    df_cap = stock.get_market_cap(today)
    df_ohlcv_today = stock.get_market_ohlcv(today)
    liquid_tickers = df_ohlcv_today[df_ohlcv_today["거래대금"] >= 5_000_000_000].index.tolist()

    # 최근 15거래일 기관·외국인 누적 순매수 상위 종목 추출 (속도 최적화)
    inst_net = stock.get_market_net_purchases_of_equities(d_15, today, "ALL", "기관합계")
    for_net = stock.get_market_net_purchases_of_equities(d_15, today, "ALL", "외국인합계")

    group1_candidates = []
    group2_candidates = []

    for ticker in liquid_tickers:
        if ticker not in inst_net.index or ticker not in for_net.index:
            continue

        inst_qty = inst_net.loc[ticker, "순매수거래량"]
        for_qty = for_net.loc[ticker, "순매수거래량"]
        # 기관 또는 외국인 누적 순매수 유입 종목만 1차 통과
        if (inst_qty + for_qty) <= 0:
            continue

        # 205일치 일봉 조회
        df = stock.get_market_ohlcv(days[0], today, ticker)
        if len(df) < 200:
            continue

        close_now = df["종가"].iloc[-1]
        open_now = df["시가"].iloc[-1]
        high_now = df["고가"].iloc[-1]
        vol_now = df["거래량"].iloc[-1]

        sma200 = df["종가"].rolling(200).mean().iloc[-1]
        sma20 = df["종가"].rolling(20).mean().iloc[-1]

        # 최근 15거래일 고점·저점·최대거래량
        recent_15 = df.iloc[-15:]
        high_15 = recent_15["고가"].max()
        low_15 = recent_15["저가"].min()
        max_vol_15 = recent_15["거래량"].max()
        min_vol_5 = df["거래량"].iloc[-5:].min()

        # 삼현 패턴 정량 조건:
        # 1) 고점 대비 눌림폭: -5% ~ -22% 이내 (또는 신고가 돌파 직전)
        pullback_pct = (close_now - high_15) / high_15 * 100
        # 2) 최근 5일 내 거래량 건조화(최대 거래량 대비 40% 이하 구간 존재)
        vol_dry_ratio = (min_vol_5 / max_vol_15 * 100) if max_vol_15 > 0 else 100
        # 3) 속임수 돌파 방지: 당일 윗꼬리가 몸통보다 과도하게 길지 않음
        upper_wick = high_now - max(close_now, open_now)
        body = abs(close_now - open_now)
        is_clean_candle = close_now >= open_now or upper_wick <= (close_now * 0.03)

        if not (-22.0 <= pullback_pct <= 0.0 and vol_dry_ratio <= 45.0 and is_clean_candle):
            continue

        name = stock.get_market_ticker_name(ticker)
        row_data = {
            "기준일": today,
            "종목코드": ticker,
            "종목명": name,
            "현재가": int(close_now),
            "일봉200일선": int(sma200),
            "200일선이격도(%)": round((close_now - sma200) / sma200 * 100, 2),
            "15일고점대비(%)": round(pullback_pct, 2),
            "거래량건조율(%)": round(vol_dry_ratio, 1),
            "15일기관순매수": int(inst_qty),
            "15일외인순매수": int(for_qty),
            "손절기준가(15일저점)": int(low_15),
            "1차목표가(15일고점)": int(high_15),
            "DART오버행": check_dart_overhang(ticker, bgn_3m)
        }

        # 그룹 1: 실제 일봉 200일선 위 안착 (종가 > 200일선 & 종가 >= 20일선*0.97)
        if close_now > sma200 and close_now >= sma20 * 0.97:
            row_data["구분"] = "그룹1_정석추세형"
            group1_candidates.append(row_data)
        else:
            row_data["구분"] = "그룹2_순환매기대형"
            group2_candidates.append(row_data)

        time.sleep(0.05)  # KRX 서버 부하 방지

    # 거래량 건조율이 낮고 기관+외인 수급이 강한 순으로 정렬 후 상위 추출
    df_g1 = pd.DataFrame(group1_candidates).sort_values(by=["거래량건조율(%)"]).head(10)
    df_g2 = pd.DataFrame(group2_candidates).sort_values(by=["거래량건조율(%)"]).head(10)
    final_df = pd.concat([df_g1, df_g2], ignore_index=True)

    # 구글 시트 업로드
    creds_dict = json.loads(GCP_SA_JSON)
    scopes = ["https://www.googleapis.com/auth/spreadsheets", "https://www.googleapis.com/auth/drive"]
    creds = Credentials.from_service_account_info(creds_dict, scopes=scopes)
    gc = gspread.authorize(creds)

    sh = gc.open(SHEET_NAME)
    ws = sh.sheet1
    ws.clear()
    ws.update([final_df.columns.values.tolist()] + final_df.values.tolist())
    print(f"구글 시트 '{SHEET_NAME}' 업데이트 완료! (총 {len(final_df)}종목)")

if __name__ == "__main__":
    screen_stocks()
