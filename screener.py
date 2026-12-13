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
TRACK_SHEET_NAME = "추천이력_트래킹"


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


def update_tracking_sheet(sh, today, new_picks_df):
    """기존 추천 종목의 종가 기준 손절선 이탈/근접/목표달성 점검 및 신규 상위 후보 등록"""
    track_cols = [
        "추천일",
        "구분",
        "종목코드",
        "종목명",
        "추천당시현재가",
        "손절기준가",
        "1차목표가",
        "최신기준일",
        "최신종가",
        "손절대비여유(%)",
        "상태",
    ]

    try:
        ws_track = sh.worksheet(TRACK_SHEET_NAME)
    except gspread.WorksheetNotFound:
        ws_track = sh.add_worksheet(title=TRACK_SHEET_NAME, rows=500, cols=len(track_cols))
        ws_track.update([track_cols])

    existing_records = ws_track.get_all_records()
    df_track = pd.DataFrame(existing_records, columns=track_cols) if existing_records else pd.DataFrame(columns=track_cols)

    # 1. 기존 추적 종목 상태 업데이트 (최근 30건 이내 활성 종목 점검)
    if not df_track.empty:
        for idx, row in df_track.iterrows():
            status = str(row.get("상태", ""))
            if status in ["1차 목표 달성", "손절선 이탈(종가)", "추적종료(15일경과)"]:
                continue

            ticker = str(row["종목코드"]).zfill(6)
            rec_date = str(row["추천일"])
            stop_price = float(row["손절기준가"])
            target_price = float(row["1차목표가"])

            try:
                df_p = stock.get_market_ohlcv(rec_date, today, ticker)
                if df_p is None or df_p.empty:
                    continue
                latest_close = float(df_p["종가"].iloc[-1])
                latest_high = float(df_p["고가"].iloc[-1])
                elapsed_days = len(df_p)

                margin_pct = round((latest_close - stop_price) / stop_price * 100, 2) if stop_price > 0 else 0.0

                if latest_close <= stop_price:
                    new_status = "손절선 이탈(종가)"
                elif latest_high >= target_price or latest_close >= target_price:
                    new_status = "1차 목표 달성"
                elif latest_close <= stop_price * 1.03:
                    new_status = "손절선 근접(-3% 이내)"
                elif elapsed_days > 15:
                    new_status = "추적종료(15일경과)"
                else:
                    new_status = "보유/관찰중"

                df_track.at[idx, "최신기준일"] = today
                df_track.at[idx, "최신종가"] = int(round(latest_close))
                df_track.at[idx, "손절대비여유(%)"] = margin_pct
                df_track.at[idx, "상태"] = new_status
                time.sleep(0.03)
            except Exception:
                continue

    # 2. 당일 그룹1·그룹2 각 상위 3종목 신규 등록 (동일 추천일·종목코드 중복 방지)
    if not new_picks_df.empty:
        top_g1 = new_picks_df[new_picks_df["구분"] == "그룹1_정석추세형"].head(3)
        top_g2 = new_picks_df[new_picks_df["구분"] == "그룹2_순환매기대형"].head(3)
        candidates_to_add = pd.concat([top_g1, top_g2], ignore_index=True)

        existing_keys = set(
            zip(df_track["추천일"].astype(str), df_track["종목코드"].astype(str).str.zfill(6))
        ) if not df_track.empty else set()

        new_rows = []
        for _, r in candidates_to_add.iterrows():
            t_code = str(r["종목코드"]).zfill(6)
            if (today, t_code) in existing_keys:
                continue
            cur_p = int(r["현재가"])
            stp_p = int(r["손절기준가(15일저점)"])
            tgt_p = int(r["1차목표가(15일고점)"])
            margin = round((cur_p - stp_p) / stp_p * 100, 2) if stp_p > 0 else 0.0
            new_rows.append({
                "추천일": today,
                "구분": r["구분"],
                "종목코드": t_code,
                "종목명": r["종목명"],
                "추천당시현재가": cur_p,
                "손절기준가": stp_p,
                "1차목표가": tgt_p,
                "최신기준일": today,
                "최신종가": cur_p,
                "손절대비여유(%)": margin,
                "상태": "보유/관찰중",
            })

        if new_rows:
            df_track = pd.concat([df_track, pd.DataFrame(new_rows)], ignore_index=True)

    ws_track.clear()
    if not df_track.empty:
        df_track = df_track.tail(100)
        ws_track.update([track_cols] + df_track[track_cols].values.tolist())
    else:
        ws_track.update([track_cols])

    print(f"추적 시트 '{TRACK_SHEET_NAME}' 업데이트 완료! (총 {len(df_track)}건)")


def screen_stocks():
    days = get_recent_trading_days(210)
    today = days[-1]
    d_15 = days[-15]
    bgn_3m = (datetime.strptime(today, "%Y%m%d") - timedelta(days=90)).strftime("%Y%m%d")

    print(f"기준 거래일: {today} 데이터 스캔 시작...")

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

        # 실전 손절 기준가: 15일 저점과 현재가 -8% 중 더 높은 가격 적용 (과도한 손절폭 방어)
        effective_stop = max(low_15, close_now * 0.92)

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
            "손절기준가(15일저점)": int(round(effective_stop)),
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

    # 추천 이력 및 손절선 이탈/근접 트래킹 시트 업데이트
    update_tracking_sheet(sh, today, final_df)


if __name__ == "__main__":
    screen_stocks()
