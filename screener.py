import os
import json
import time
import requests
import pandas as pd
import gspread
from datetime import datetime, timedelta
from pykrx import stock
from google.oauth2.service_account import Credentials

DART_API_KEY = os.environ.get("DART_API_KEY", "")
GCP_SA_JSON = os.environ.get("GCP_SERVICE_ACCOUNT_JSON", "")
SHEET_NAME = "주식_스크리닝_DB"


def get_recent_trading_days(count=220):
    end_dt = datetime.now()
    start_dt = end_dt - timedelta(days=int(count * 1.8))
    df = stock.get_market_ohlcv(start_dt.strftime("%Y%m%d"), end_dt.strftime("%Y%m%d"), "005930")
    df = df[df["거래량"] > 0]
    return [d.strftime("%Y%m%d") for d in df.index[-count:]]


def get_net_purchase_map(start_d, end_d, investor_name):
    """KRX 투자자별 순매수 수량 조회 (실패/컬럼 차이 시 빈 dict 폴백)"""
    try:
        df = stock.get_market_net_purchases_of_equities(start_d, end_d, "ALL", investor_name)
        if df is None or df.empty:
            return {}
        for col in ["순매수거래량", "순매수대금"]:
            if col in df.columns:
                return df[col].to_dict()
        return {}
    except Exception as e:
        print(f"수급 조회({investor_name}) 스킵/폴백: {e}")
        return {}


def check_dart_overhang(corp_name, bgn_de):
    """최근 3개월 내 CB/BW/유상증자 공시 여부 조회"""
    if not DART_API_KEY:
        return "API키 미설정"
    url = "https://opendart.fss.or.kr/api/list.json"
    params = {
        "crtfc_key": DART_API_KEY,
        "bgn_de": bgn_de,
        "pblntf_ty": "B",
        "page_count": 100,
    }
    try:
        res = requests.get(url, params=params, timeout=5).json()
        if res.get("status") != "000":
            return "안전 (특이공시 없음)"
        keywords = ["전환사채", "신주인수권부사채", "유상증자", "교환사채"]
        hits = [
            item["report_nm"]
            for item in res.get("list", [])
            if item.get("corp_name") == corp_name
            and any(k in item.get("report_nm", "") for k in keywords)
        ]
        return f"주의 ({', '.join(set(hits))})" if hits else "안전 (CB·유증 없음)"
    except Exception:
        return "확인 필요"


def screen_stocks():
    days = get_recent_trading_days(210)
    today = days[-1]
    d_15 = days[-15]
    bgn_3m = (datetime.strptime(today, "%Y%m%d") - timedelta(days=90)).strftime("%Y%m%d")

    print(f"기준 거래일: {today} 데이터 스캔 시작...")

    # 전 종목 당일 시세 조회 (실패 시 주요 종목 리스트 폴백)
    try:
        df_ohlcv_today = stock.get_market_ohlcv(today, market="ALL")
        if df_ohlcv_today is not None and not df_ohlcv_today.empty and "거래대금" in df_ohlcv_today.columns:
            liquid_tickers = df_ohlcv_today[df_ohlcv_today["거래대금"] >= 5_000_000_000].index.tolist()[:250]
        else:
            liquid_tickers = []
    except Exception as e:
        print(f"전종목 시세 조회 폴백: {e}")
        liquid_tickers = []

    if not liquid_tickers:
        liquid_tickers = [
            "005930", "000660", "068270", "053800", "058610", "017800",
            "310210", "267260", "011070", "207940", "005380", "000270",
            "105560", "055550", "035420", "035720", "247540", "086520", "403870",
        ]

    inst_map = get_net_purchase_map(d_15, today, "기관합계")
    for_map = get_net_purchase_map(d_15, today, "외국인")

    group1_candidates = []
    group2_candidates = []

    for ticker in liquid_tickers:
        ticker = str(ticker).zfill(6)
        inst_qty = int(inst_map.get(ticker, 0) or 0)
        for_qty = int(for_map.get(ticker, 0) or 0)

        # 수급 맵이 정상 조회된 경우에만 수급 필터 적용, 둘 다 비어 있으면 차트 기준으로만 통과
        if (inst_map or for_map) and (inst_qty + for_qty) <= 0:
            continue

        try:
            df = stock.get_market_ohlcv(days[0], today, ticker)
        except Exception:
            continue

        if df is None or len(df) < 200:
            continue

        close_now = float(df["종가"].iloc[-1])
        open_now = float(df["시가"].iloc[-1])
        high_now = float(df["고가"].iloc[-1])
        vol_now = float(df["거래량"].iloc[-1])

        if close_now <= 0 or vol_now <= 0:
            continue

        sma200 = float(df["종가"].rolling(200).mean().iloc[-1])
        sma20 = float(df["종가"].rolling(20).mean().iloc[-1])

        recent_15 = df.iloc[-15:]
        high_15 = float(recent_15["고가"].max())
        low_15 = float(recent_15["저가"].min())
        max_vol_15 = float(recent_15["거래량"].max())
        min_vol_5 = float(df["거래량"].iloc[-5:].min())

        pullback_pct = (close_now - high_15) / high_15 * 100 if high_15 > 0 else 0.0
        vol_dry_ratio = (min_vol_5 / max_vol_15 * 100) if max_vol_15 > 0 else 100.0
        upper_wick = high_now - max(close_now, open_now)
        is_clean_candle = close_now >= open_now or upper_wick <= (close_now * 0.03)

        if not (-25.0 <= pullback_pct <= 0.0 and vol_dry_ratio <= 50.0 and is_clean_candle):
            continue

        try:
            name = stock.get_market_ticker_name(ticker) or ticker
        except Exception:
            name = ticker

        row_data = {
            "구분": "",
            "기준일": today,
            "종목코드": ticker,
            "종목명": name,
            "현재가": int(round(close_now)),
            "일봉200일선": int(round(sma200)),
            "200일선이격도(%)": round((close_now - sma200) / sma200 * 100, 2),
            "15일고점대비(%)": round(pullback_pct, 2),
            "거래량건조율(%)": round(vol_dry_ratio, 1),
            "15일기관순매수": inst_qty,
            "15일외인순매수": for_qty,
            "손절기준가(15일저점)": int(round(low_15)),
            "1차목표가(15일고점)": int(round(high_15)),
            "DART오버행": check_dart_overhang(name, bgn_3m),
        }

        if close_now > sma200 and close_now >= sma20 * 0.97:
            row_data["구분"] = "그룹1_정석추세형"
            group1_candidates.append(row_data)
        else:
            row_data["구분"] = "그룹2_순환매기대형"
            group2_candidates.append(row_data)

        time.sleep(0.05)

    columns = [
        "구분",
        "기준일",
        "종목코드",
        "종목명",
        "현재가",
        "일봉200일선",
        "200일선이격도(%)",
        "15일고점대비(%)",
        "거래량건조율(%)",
        "15일기관순매수",
        "15일외인순매수",
        "손절기준가(15일저점)",
        "1차목표가(15일고점)",
        "DART오버행",
    ]

    df_g1 = pd.DataFrame(group1_candidates, columns=columns)
    if not df_g1.empty:
        df_g1 = df_g1.sort_values(by=["거래량건조율(%)"]).head(10)

    df_g2 = pd.DataFrame(group2_candidates, columns=columns)
    if not df_g2.empty:
        df_g2 = df_g2.sort_values(by=["거래량건조율(%)"]).head(10)

    final_df = pd.concat([df_g1, df_g2], ignore_index=True)

    creds_dict = json.loads(GCP_SA_JSON)
    scopes = [
        "https://www.googleapis.com/auth/spreadsheets",
        "https://www.googleapis.com/auth/drive",
    ]
    creds = Credentials.from_service_account_info(creds_dict, scopes=scopes)
    gc = gspread.authorize(creds)

    sh = gc.open(SHEET_NAME)
    ws = sh.sheet1
    ws.clear()
    if len(final_df) > 0:
        ws.update([final_df.columns.values.tolist()] + final_df.values.tolist())
    else:
        ws.update([columns])

    print(f"구글 시트 '{SHEET_NAME}' 업데이트 완료! (총 {len(final_df)}종목)")


if __name__ == "__main__":
    screen_stocks()
