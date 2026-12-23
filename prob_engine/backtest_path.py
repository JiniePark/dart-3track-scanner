import json
import os
from datetime import datetime, timedelta

import numpy as np
import pandas as pd

STEP2_JSON = "data/prob_ledger/step2_supply_check.json"
OUTPUT_JSON = "data/prob_ledger/step3_backtest_summary.json"
LOOKBACK_DAYS = int(os.environ.get("BT_LOOKBACK_DAYS", "240"))
TP_PCT = float(os.environ.get("BT_TP_PCT", "0.05"))   # +5%
SL_PCT = float(os.environ.get("BT_SL_PCT", "0.06"))   # -6%
HOLD_DAYS = int(os.environ.get("BT_HOLD_DAYS", "10"))


def load_targets() -> list[dict]:
    env_val = os.environ.get("TARGET_STOCKS", "").strip()
    if env_val:
        return [
            {"stock_code": s.strip().zfill(6), "step1_status": "MANUAL", "combined_grade": "MANUAL"}
            for s in env_val.split(",")
            if s.strip()
        ]
    if not os.path.exists(STEP2_JSON):
        raise FileNotFoundError(f"{STEP2_JSON} 파일이 없습니다. Step 2를 먼저 실행하세요.")
    with open(STEP2_JSON, "r", encoding="utf-8") as f:
        s2 = json.load(f)
    return [
        {
            "stock_code": str(r["stock_code"]).zfill(6),
            "step1_status": r.get("step1_status", "UNKNOWN"),
            "combined_grade": r.get("combined_grade", "UNKNOWN"),
        }
        for r in s2.get("results", [])
    ]


def fetch_ohlcv(stock_code: str, start_ymd: str, end_ymd: str) -> pd.DataFrame:
    from pykrx import stock

    df = stock.get_market_ohlcv_by_date(start_ymd, end_ymd, stock_code)
    if df is None or df.empty:
        return pd.DataFrame()
    df = df.rename(
        columns={"시가": "Open", "고가": "High", "저가": "Low", "종가": "Close", "거래량": "Volume"}
    )
    return df[["Open", "High", "Low", "Close", "Volume"]].astype(float)


def calc_volatility_metrics(df: pd.DataFrame) -> dict:
    prev_close = df["Close"].shift(1)
    tr = pd.concat(
        [
            df["High"] - df["Low"],
            (df["High"] - prev_close).abs(),
            (df["Low"] - prev_close).abs(),
        ],
        axis=1,
    ).max(axis=1)

    atr_20 = float(tr.tail(20).mean())
    last_close = float(df["Close"].iloc[-1])
    ret = df["Close"].pct_change().dropna()
    gap = (df["Open"] / prev_close - 1.0).dropna()

    return {
        "last_date": df.index[-1].strftime("%Y-%m-%d"),
        "last_close": round(last_close, 0),
        "atr_20": round(atr_20, 0),
        "atr_20_pct": round((atr_20 / last_close) * 100, 2) if last_close else None,
        "suggested_sl_1_5x_atr": round(last_close - 1.5 * atr_20, 0),
        "suggested_sl_2_0x_atr": round(last_close - 2.0 * atr_20, 0),
        "max_1d_drop_pct": round(float(ret.min()) * 100, 2) if not ret.empty else None,
        "gap_down_5pct_count": int((gap <= -0.05).sum()),
        "avg_vol_20d": int(df["Volume"].tail(20).mean()),
    }


def run_path_backtest(df: pd.DataFrame, tp_pct: float, sl_pct: float, hold_days: int) -> dict:
    """
    모든 과거 거래일을 진입(T1_OPEN)으로 가정한 간단한 TP/SL 선후관계 검증.
    - conservative: 같은 날 TP/SL 동시 터치 시 SL 우선
    - optimistic:   같은 날 TP/SL 동시 터치 시 TP 우선
    """
    n_rows = len(df)
    if n_rows <= hold_days + 2:
        return {"sample_count": 0}

    outcomes_cons = []
    outcomes_opt = []
    both_touch_cnt = 0

    opens = df["Open"].to_numpy()
    highs = df["High"].to_numpy()
    lows = df["Low"].to_numpy()
    closes = df["Close"].to_numpy()

    for i in range(n_rows - hold_days - 1):
        entry = opens[i + 1]
        if entry <= 0 or np.isnan(entry):
            continue
        tp_price = entry * (1.0 + tp_pct)
        sl_price = entry * (1.0 - sl_pct)

        res_cons = None
        res_opt = None
        for d in range(1, hold_days + 1):
            hi = highs[i + d]
            lo = lows[i + d]
            hit_tp = hi >= tp_price
            hit_sl = lo <= sl_price
            if hit_tp and hit_sl:
                both_touch_cnt += 1
                res_cons = -sl_pct
                res_opt = tp_pct
                break
            if hit_sl:
                res_cons = -sl_pct
                res_opt = -sl_pct
                break
            if hit_tp:
                res_cons = tp_pct
                res_opt = tp_pct
                break

        if res_cons is None:
            ret_end = (closes[i + hold_days] / entry) - 1.0
            res_cons = float(ret_end)
            res_opt = float(ret_end)

        outcomes_cons.append(res_cons)
        outcomes_opt.append(res_opt)

    arr_c = np.array(outcomes_cons)
    arr_o = np.array(outcomes_opt)

    return {
        "entry_mode": "T1_OPEN",
        "tp_pct": round(tp_pct * 100, 1),
        "sl_pct": round(sl_pct * 100, 1),
        "hold_days": hold_days,
        "sample_count": int(len(arr_c)),
        "both_touch_count": int(both_touch_cnt),
        "win_rate_conservative_pct": round(float((arr_c > 0).mean()) * 100, 1),
        "avg_ret_conservative_pct": round(float(arr_c.mean()) * 100, 2),
        "win_rate_optimistic_pct": round(float((arr_o > 0).mean()) * 100, 1),
        "avg_ret_optimistic_pct": round(float(arr_o.mean()) * 100, 2),
    }


def main():
    os.makedirs(os.path.dirname(OUTPUT_JSON), exist_ok=True)
    targets = load_targets()

    end_dt = datetime.now()
    start_dt = end_dt - timedelta(days=LOOKBACK_DAYS)
    start_ymd, end_ymd = start_dt.strftime("%Y%m%d"), end_dt.strftime("%Y%m%d")

    results = []
    for t in targets:
        sc = t["stock_code"]
        df = fetch_ohlcv(sc, start_ymd, end_ymd)
        if df.empty:
            results.append({**t, "status": "NO_OHLCV"})
            continue
        vol = calc_volatility_metrics(df)
        bt = run_path_backtest(df, TP_PCT, SL_PCT, HOLD_DAYS)
        results.append({**t, "status": "OK", "volatility": vol, "backtest": bt})

    payload = {
        "updated_at": end_dt.strftime("%Y-%m-%d %H:%M:%S"),
        "target_count": len(results),
        "results": results,
    }
    with open(OUTPUT_JSON, "w", encoding="utf-8") as f:
        json.dump(payload, f, ensure_ascii=False, indent=2)

    print(f"[Step 3 자동화 완료] 대상 {len(results)}종목")
    for r in results:
        if r["status"] != "OK":
            print(f"- {r['stock_code']} | OHLCV 없음")
            continue
        v, b = r["volatility"], r["backtest"]
        print(
            f"- {r['stock_code']} | 종가={int(v['last_close']):,} | ATR20={int(v['atr_20']):,}({v['atr_20_pct']}%) "
            f"| SL(1.5ATR)={int(v['suggested_sl_1_5x_atr']):,} | 최대일하락={v['max_1d_drop_pct']}% "
            f"| 승률(보수)={b['win_rate_conservative_pct']}% | 평균수익={b['avg_ret_conservative_pct']}%"
        )


if __name__ == "__main__":
    main()
