import os
import json
import time
import requests
import pandas as pd
import gspread
from datetime import datetime, timedelta
from pykrx import stock
from google.oauth2.service_account import Credentials

DART_API_KEY = os.environ.get("DART_API_KEY", "").strip()
GCP_SA_JSON = os.environ.get("GCP_SERVICE_ACCOUNT_JSON", "").strip()
SHEET_NAME = "주식_스크리닝_DB"
TRACK_SHEET_NAME = "추천이력_트래킹"
HOLDINGS_SHEET_NAME = "내_보유종목"


def log(msg):
    print(msg, flush=True)


def safe_float(val, default=0.0):
    if val is None or val == "":
        return default
    try:
        cleaned = str(val).replace(",", "").replace("%", "").strip()
        if not cleaned:
            return default
        return float(cleaned)
    except Exception:
        return default


def get_recent_trading_days(count=220):
    end_dt = datetime.now()
    start_dt = end_dt - timedelta(days=int(count * 1.8) + 15)
    df = stock.get_market_ohlcv(start_dt.strftime("%Y%m%d"), end_dt.strftime("%Y%m%d"), "005930")
    if df is None or df.empty:
        raise RuntimeError("KRX 기준 거래일 조회에 실패했습니다.")
    df = df[df["거래량"] > 0]
    days = [d.strftime("%Y%m%d") for d in df.index[-count:]]
    if len(days) < 20:
        raise RuntimeError("충분한 거래일 데이터를 확보하지 못했습니다.")
    return days


def get_net_purchase_map(start_d, end_d, investor_name):
    """KRX 투자자별 순매수 수량/대금 조회 (실패/컬럼 차이 시 빈 dict 폴백)"""
    try:
        df = stock.get_market_net_purchases_of_equities(start_d, end_d, "ALL", investor_name)
        if df is None or df.empty:
            return {}
        for col in ["순매수거래량", "순매수대금"]:
            if col in df.columns:
                return df[col].to_dict()
        return {}
    except Exception as e:
        log(f"수급 조회({investor_name}) 스킵/폴백: {e}")
        return {}


def get_consecutive_buy_days(days_tail_6, ticker):
    """최근 5거래일(일별 전일비 기준) 기관/외국인 연속 순매수 일수 계산"""
    if len(days_tail_6) < 2:
        return 0
    inst_streak = 0
    for_streak = 0
    for i in range(len(days_tail_6) - 1, 0, -1):
        d_prev = days_tail_6[i - 1]
        d_curr = days_tail_6[i]
        step_offset = (len(days_tail_6) - 1) - i
        try:
            df_i = stock.get_market_trading_value_by_investor(d_prev, d_curr, ticker)
            if df_i is None or df_i.empty or "순매수" not in df_i.columns:
                break
            inst_val = safe_float(df_i.loc["기관합계", "순매수"], 0.0) if "기관합계" in df_i.index else 0.0
            for_val = safe_float(df_i.loc["외국인", "순매수"], 0.0) if "외국인" in df_i.index else 0.0

            if inst_val > 0 and inst_streak == step_offset:
                inst_streak += 1
            if for_val > 0 and for_streak == step_offset:
                for_streak += 1
            if inst_val <= 0 and for_val <= 0:
                break
        except Exception:
            break
    return max(inst_streak, for_streak)


def fetch_dart_overhang_map(bgn_de):
    """최근 3개월 내 CB/BW/유상증자 공시를 1회만 조회하여 기업명별 매핑"""
    if not DART_API_KEY:
        return {}
    url = "https://opendart.fss.or.kr/api/list.json"
    params = {
        "crtfc_key": DART_API_KEY,
        "bgn_de": bgn_de,
        "pblntf_ty": "B",
        "page_count": 100,
    }
    overhang_map = {}
    try:
        res = requests.get(url, params=params, timeout=5).json()
        if res.get("status") != "000":
            return {}
        keywords = ["전환사채", "신주인수권부사채", "유상증자", "교환사채"]
        for item in res.get("list", []):
            corp = str(item.get("corp_name", "")).strip()
            rep = str(item.get("report_nm", "")).strip()
            if corp and any(k in rep for k in keywords):
                overhang_map.setdefault(corp, set()).add(rep)
    except Exception as e:
        log(f"DART 일괄 조회 스킵: {e}")
    return overhang_map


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

    if not df_track.empty:
        for idx, row in df_track.iterrows():
            status = str(row.get("상태", "")).strip()
            if status in ["1차 목표 달성", "손절선 이탈(종가)", "추적종료(15일경과)"]:
                continue

            ticker = str(row.get("종목코드", "")).strip().zfill(6)
            rec_date = str(row.get("추천일", "")).strip()
            stop_price = safe_float(row.get("손절기준가"), 0.0)
            target_price = safe_float(row.get("1차목표가"), 0.0)

            if not ticker or not rec_date:
                continue

            try:
                df_p = stock.get_market_ohlcv(rec_date, today, ticker)
                if df_p is None or df_p.empty:
                    continue
                latest_close = safe_float(df_p["종가"].iloc[-1], 0.0)
                latest_high = safe_float(df_p["고가"].iloc[-1], 0.0)
                elapsed_days = len(df_p)

                margin_pct = round((latest_close - stop_price) / stop_price * 100, 2) if stop_price > 0 else 0.0

                if stop_price > 0 and latest_close <= stop_price:
                    new_status = "손절선 이탈(종가)"
                elif target_price > 0 and (latest_high >= target_price or latest_close >= target_price):
                    new_status = "1차 목표 달성"
                elif stop_price > 0 and latest_close <= stop_price * 1.03:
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

    if new_picks_df is not None and not new_picks_df.empty:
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
            cur_p = int(safe_float(r["현재가"], 0))
            stp_p = int(safe_float(r["손절기준가(15일저점)"], 0))
            tgt_p = int(safe_float(r["1차목표가(15일고점)"], 0))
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

    log(f"추적 시트 '{TRACK_SHEET_NAME}' 업데이트 완료! (총 {len(df_track)}건)")


def update_holdings_sheet(sh, today):
    """'내_보유종목' 탭의 현재가(F열), 상태(L열), 트레일링 포함 메모(M열)를 갱신 (수식 보존)"""
    try:
        ws_hold = sh.worksheet(HOLDINGS_SHEET_NAME)
    except gspread.WorksheetNotFound:
        log(f"'{HOLDINGS_SHEET_NAME}' 탭이 없어 스킵합니다.")
        return

    records = ws_hold.get_all_records()
    if not records:
        log(f"'{HOLDINGS_SHEET_NAME}' 탭에 등록된 보유 종목이 없습니다.")
        return

    start_d = (datetime.strptime(today, "%Y%m%d") - timedelta(days=30)).strftime("%Y%m%d")

    for row_idx, row in enumerate(records, start=2):
        raw_code = str(row.get("종목코드", "")).strip()
        if not raw_code:
            continue
        ticker = raw_code.zfill(6)

        try:
            avg_price = safe_float(row.get("평단가"), 0.0)
            stop_price = safe_float(row.get("손절기준가"), 0.0)
            tp1_price = safe_float(row.get("1차익절가"), 0.0)
            tp2_price = safe_float(row.get("2차익절가"), 0.0)

            df_p = stock.get_market_ohlcv(start_d, today, ticker)
            if df_p is None or df_p.empty:
                continue

            close_now = int(round(safe_float(df_p["종가"].iloc[-1], 0.0)))
            high_now = int(round(safe_float(df_p["고가"].iloc[-1], 0.0)))
            ret_pct = round((close_now - avg_price) / avg_price * 100, 2) if avg_price > 0 else 0.0

            ma5 = safe_float(df_p["종가"].iloc[-5:].mean(), float(close_now)) if len(df_p) >= 5 else float(close_now)
            high_15 = safe_float(df_p["고가"].iloc[-15:].max(), float(high_now)) if len(df_p) >= 15 else float(high_now)
            trailing_stop = int(round(max(stop_price, ma5, high_15 * 0.93)))

            if trailing_stop > 0 and close_now <= trailing_stop:
                status = "트레일링/손절선 이탈(경고)"
            elif tp2_price > 0 and (close_now >= tp2_price or high_now >= tp2_price):
                status = "2차 익절 도달"
            elif tp1_price > 0 and (close_now >= tp1_price or high_now >= tp1_price):
                status = "1차 익절 도달(50% 분할)"
            elif trailing_stop > 0 and close_now <= trailing_stop * 1.03:
                status = "트레일링/손절선 근접(-3% 이내)"
            elif close_now > avg_price:
                status = "수익권(트레일링구간)"
            else:
                status = "보유중(관찰)"

            formatted_date = f"{today[:4]}-{today[4:6]}-{today[6:]}"
            memo = (
                f"{formatted_date} 종가 {close_now:,}원 ({ret_pct:+.2f}%) / "
                f"기본손절 {int(stop_price):,}원 · 추적상향선 {trailing_stop:,}원 · 1차익절 {int(tp1_price):,}원"
            )

            ws_hold.update_acell(f"F{row_idx}", close_now)
            ws_hold.update(f"L{row_idx}:M{row_idx}", [[status, memo]])
            time.sleep(0.05)
        except Exception as e:
            log(f"보유종목({ticker}) 업데이트 오류: {e}")
            continue

    log(f"보유종목 시트 '{HOLDINGS_SHEET_NAME}' 업데이트 완료!")


def screen_stocks():
    if not GCP_SA_JSON:
        raise RuntimeError("GCP_SERVICE_ACCOUNT_JSON 환경 변수가 비어 있습니다.")

    days = get_recent_trading_days(210)
    today = days[-1]
    d_15 = days[-15]
    days_tail_6 = days[-6:]
    bgn_3m = (datetime.strptime(today, "%Y%m%d") - timedelta(days=90)).strftime("%Y%m%d")

    log(f"기준 거래일: {today} 데이터 스캔 시작...")

    bench_ret_15 = 0.0
    try:
        df_b = stock.get_market_ohlcv(d_15, today, "005930")
        if df_b is not None and len(df_b) >= 2:
            b_start = safe_float(df_b["종가"].iloc[0], 0.0)
            b_end = safe_float(df_b["종가"].iloc[-1], 0.0)
            if b_start > 0:
                bench_ret_15 = (b_end - b_start) / b_start * 100.0
    except Exception:
        bench_ret_15 = 0.0

    try:
        df_ohlcv_today = stock.get_market_ohlcv(today, market="ALL")
        if df_ohlcv_today is not None and not df_ohlcv_today.empty and "거래대금" in df_ohlcv_today.columns:
            liquid_df = df_ohlcv_today[df_ohlcv_today["거래대금"] >= 5_000_000_000].sort_values(
                by="거래대금", ascending=False
            )
            liquid_tickers = liquid_df.index.tolist()[:120]
        else:
            liquid_tickers = []
    except Exception as e:
        log(f"전종목 시세 조회 폴백: {e}")
        liquid_tickers = []

    if not liquid_tickers:
        liquid_tickers = [
            "005930", "000660", "068270", "053800", "058610", "017800",
            "310210", "267260", "011070", "207940", "005380", "000270",
            "105560", "055550", "035420", "035720", "247540", "086520", "403870", "437730",
        ]

    log(f"스캔 대상 유동성 상위 {len(liquid_tickers)}종목 조회 중...")
    inst_map = get_net_purchase_map(d_15, today, "기관합계")
    for_map = get_net_purchase_map(d_15, today, "외국인")
    overhang_map = fetch_dart_overhang_map(bgn_3m)

    group1_candidates = []
    group2_candidates = []

    for i, ticker in enumerate(liquid_tickers, start=1):
        if i % 25 == 0:
            log(f"진행률: {i}/{len(liquid_tickers)} 종목 분석 완료...")

        ticker = str(ticker).strip().zfill(6)
        inst_qty = int(safe_float(inst_map.get(ticker), 0))
        for_qty = int(safe_float(for_map.get(ticker), 0))

        if (inst_map or for_map) and (inst_qty + for_qty) <= 0:
            continue

        try:
            df = stock.get_market_ohlcv(days[0], today, ticker)
        except Exception:
            continue

        if df is None or len(df) < 200:
            continue

        close_now = safe_float(df["종가"].iloc[-1], 0.0)
        open_now = safe_float(df["시가"].iloc[-1], 0.0)
        high_now = safe_float(df["고가"].iloc[-1], 0.0)
        vol_now = safe_float(df["거래량"].iloc[-1], 0.0)

        if close_now <= 0 or vol_now <= 0:
            continue

        sma200 = safe_float(df["종가"].rolling(200).mean().iloc[-1], 0.0)
        sma20 = safe_float(df["종가"].rolling(20).mean().iloc[-1], 0.0)

        recent_15 = df.iloc[-15:]
        close_15_start = safe_float(recent_15["종가"].iloc[0], 0.0)
        stock_ret_15 = ((close_now - close_15_start) / close_15_start * 100.0) if close_15_start > 0 else 0.0
        rel_strength_15 = round(stock_ret_15 - bench_ret_15, 2)

        high_15 = safe_float(recent_15["고가"].max(), close_now)
        low_15 = safe_float(recent_15["저가"].min(), close_now)
        max_vol_15 = safe_float(recent_15["거래량"].max(), vol_now)
        min_vol_5 = safe_float(df["거래량"].iloc[-5:].min(), vol_now)

        pullback_pct = (close_now - high_15) / high_15 * 100 if high_15 > 0 else 0.0
        vol_dry_ratio = (min_vol_5 / max_vol_15 * 100) if max_vol_15 > 0 else 100.0
        upper_wick = high_now - max(close_now, open_now)
        is_clean_candle = close_now >= open_now or upper_wick <= (close_now * 0.03)

        if not (-25.0 <= pullback_pct <= 0.0 and vol_dry_ratio <= 50.0 and is_clean_candle):
            continue

        streak_days = get_consecutive_buy_days(days_tail_6, ticker)
        effective_stop = max(low_15, close_now * 0.92)

        try:
            name = stock.get_market_ticker_name(ticker) or ticker
        except Exception:
            name = ticker

        hits = overhang_map.get(name)
        overhang_str = (
            f"주의 ({', '.join(sorted(hits))})"
            if hits
            else ("API키 미설정" if not DART_API_KEY else "안전 (CB·유증 없음)")
        )

        row_data = {
            "구분": "",
            "기준일": today,
            "종목코드": ticker,
            "종목명": name,
            "현재가": int(round(close_now)),
            "일봉200일선": int(round(sma200)),
            "200일선이격도(%)": round((close_now - sma200) / sma200 * 100, 2) if sma200 > 0 else 0.0,
            "15일RS(%)": rel_strength_15,
            "5일연속수급일": streak_days,
            "15일고점대비(%)": round(pullback_pct, 2),
            "거래량건조율(%)": round(vol_dry_ratio, 1),
            "15일기관순매수": inst_qty,
            "15일외인순매수": for_qty,
            "손절기준가(15일저점)": int(round(effective_stop)),
            "1차목표가(15일고점)": int(round(high_15)),
            "DART오버행": overhang_str,
        }

        if sma200 > 0 and close_now > sma200 and close_now >= sma20 * 0.97:
            row_data["구분"] = "그룹1_정석추세형"
            group1_candidates.append(row_data)
        else:
            row_data["구분"] = "그룹2_순환매기대형"
            group2_candidates.append(row_data)

        time.sleep(0.03)

    columns = [
        "구분",
        "기준일",
        "종목코드",
        "종목명",
        "현재가",
        "일봉200일선",
        "200일선이격도(%)",
        "15일RS(%)",
        "5일연속수급일",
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
        df_g1 = df_g1.sort_values(
            by=["15일RS(%)", "5일연속수급일", "거래량건조율(%)"],
            ascending=[False, False, True],
        ).head(10)

    df_g2 = pd.DataFrame(group2_candidates, columns=columns)
    if not df_g2.empty:
        df_g2 = df_g2.sort_values(
            by=["15일RS(%)", "5일연속수급일", "거래량건조율(%)"],
            ascending=[False, False, True],
        ).head(10)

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

    log(f"구글 시트 '{SHEET_NAME}' 업데이트 완료! (총 {len(final_df)}종목)")

    update_tracking_sheet(sh, today, final_df)
    update_holdings_sheet(sh, today)


if __name__ == "__main__":
    screen_stocks()
