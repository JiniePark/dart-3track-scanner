import json
import os
from datetime import datetime, timedelta

import pandas as pd
import requests

DART_API_KEY = os.environ.get("DART_API_KEY", "").strip()
STEP1_SUMMARY_JSON = "data/prob_ledger/step1_latest_summary.json"
CORP_CACHE_JSON = "cache/corp_code_map.json"
OUTPUT_JSON = "data/prob_ledger/step2_supply_check.json"
LOOKBACK_DAYS = int(os.environ.get("SUPPLY_LOOKBACK_DAYS", "30"))
BASE_URL = "https://opendart.fss.or.kr/api"


def load_step1_targets() -> list[dict]:
    """Step 1 요약(triggered/watch)의 상태를 유지하면서 대상 종목 로드"""
    step1_map: dict[str, str] = {}
    if os.path.exists(STEP1_SUMMARY_JSON):
        with open(STEP1_SUMMARY_JSON, "r", encoding="utf-8") as f:
            s1 = json.load(f)
        for row in s1.get("triggered", []):
            step1_map[str(row["stock_code"]).zfill(6)] = "TRIGGERED"
        for row in s1.get("watch", []):
            sc = str(row["stock_code"]).zfill(6)
            step1_map.setdefault(sc, "WATCH")

    env_val = os.environ.get("TARGET_STOCKS", "").strip()
    if env_val:
        return [
            {
                "stock_code": s.strip().zfill(6),
                "step1_status": step1_map.get(s.strip().zfill(6), "CLEAR"),
            }
            for s in env_val.split(",")
            if s.strip()
        ]

    if not os.path.exists(STEP1_SUMMARY_JSON):
        raise FileNotFoundError(f"{STEP1_SUMMARY_JSON} 파일이 없습니다. Step 1을 먼저 실행하세요.")
    return [{"stock_code": sc, "step1_status": st} for sc, st in step1_map.items()]


def load_corp_map() -> dict[str, str]:
    if not os.path.exists(CORP_CACHE_JSON):
        return {}
    with open(CORP_CACHE_JSON, "r", encoding="utf-8") as f:
        return json.load(f)


def fetch_pykrx_supply(stock_code: str, start_ymd: str, end_ymd: str) -> dict:
    """pykrx로 최근 20거래일 외국인·기관 순매수 및 공매도 비중 조회"""
    result = {
        "status": "OK",
        "trading_days": 0,
        "foreign_net_20d": None,
        "inst_net_20d": None,
        "indiv_net_20d": None,
        "short_ratio_avg_pct": None,
        "errors": [],
    }
    try:
        from pykrx import stock
    except Exception as e:
        result["status"] = "UNAVAILABLE"
        result["errors"].append(f"pykrx import 실패: {e}")
        return result

    # 1) 투자자별 순매수 수량
    try:
        df_inv = stock.get_market_trading_volume_by_date(start_ymd, end_ymd, stock_code)
        if df_inv is not None and not df_inv.empty:
            df_tail = df_inv.tail(20)
            result["trading_days"] = int(len(df_tail))
            if "외국인합계" in df_tail.columns:
                result["foreign_net_20d"] = int(df_tail["외국인합계"].sum())
            if "기관합계" in df_tail.columns:
                result["inst_net_20d"] = int(df_tail["기관합계"].sum())
            if "개인" in df_tail.columns:
                result["indiv_net_20d"] = int(df_tail["개인"].sum())
    except Exception as e:
        result["errors"].append(f"수급 조회 실패: {e}")

    # 2) 공매도 비중
    try:
        df_short = stock.get_shorting_status_by_date(start_ymd, end_ymd, stock_code)
        if df_short is not None and not df_short.empty:
            df_st = df_short.tail(20)
            for col in ("비중", "공매도비중"):
                if col in df_st.columns:
                    vals = pd.to_numeric(df_st[col], errors="coerce").dropna()
                    if not vals.empty:
                        result["short_ratio_avg_pct"] = round(float(vals.mean()), 2)
                    break
    except Exception as e:
        result["errors"].append(f"공매도 조회 실패: {e}")

    if result["trading_days"] == 0:
        result["status"] = "NO_DATA"
    elif result["errors"] and result["foreign_net_20d"] is None:
        result["status"] = "PARTIAL_OR_FAILED"
    return result


def fetch_dart_ownership_events(api_key: str, corp_code: str) -> dict:
    """OpenDART 대량보유(majorstock)·임원/주요주주(elestock) 최신 보고서 요약"""
    out = {"majorstock_latest": None, "elestock_latest": None, "errors": []}
    if not api_key or not corp_code:
        out["errors"].append("DART_API_KEY 또는 corp_code 누락")
        return out

    for endpoint, key in (("majorstock.json", "majorstock_latest"), ("elestock.json", "elestock_latest")):
        try:
            r = requests.get(
                f"{BASE_URL}/{endpoint}",
                params={"crtfc_key": api_key, "corp_code": corp_code},
                timeout=15,
            ).json()
            if r.get("status") == "000" and r.get("list"):
                latest = sorted(r["list"], key=lambda x: x.get("rcept_dt", ""), reverse=True)[0]
                out[key] = {
                    "rcept_dt": latest.get("rcept_dt"),
                    "rcept_no": latest.get("rcept_no"),
                    "repror": latest.get("repror"),
                    "stkrt": latest.get("stkrt") or latest.get("sp_stock_lmp_rate"),
                    "stkrt_irds": latest.get("stkrt_irds") or latest.get("sp_stock_lmp_irds_rate"),
                }
        except Exception as e:
            out["errors"].append(f"{endpoint} 실패: {e}")
    return out


def decide_combined_grade(step1_status: str, supply: dict) -> str:
    """Step 1 공시 리스크 + Step 2 수급 결합 판정"""
    f_net = supply.get("foreign_net_20d")
    i_net = supply.get("inst_net_20d")
    double_sell = (f_net is not None and f_net < 0) and (i_net is not None and i_net < 0)

    if step1_status == "TRIGGERED" and double_sell:
        return "HIGH_RISK (공시 TRIGGERED + 외인·기관 동반 순매도 -> 50% 이하 강제 축소)"
    if step1_status == "TRIGGERED":
        return "CAUTION (공시 TRIGGERED -> 원문 조건 확정 전 보수적 축소 유지)"
    if step1_status == "WATCH" and double_sell:
        return "CAUTION (공시 WATCH + 외인·기관 동반 순매도)"
    return "NORMAL"


def main():
    os.makedirs(os.path.dirname(OUTPUT_JSON), exist_ok=True)
    targets = load_step1_targets()
    corp_map = load_corp_map()

    end_dt = datetime.now()
    start_dt = end_dt - timedelta(days=LOOKBACK_DAYS)
    start_ymd, end_ymd = start_dt.strftime("%Y%m%d"), end_dt.strftime("%Y%m%d")

    results = []
    for t in targets:
        sc = t["stock_code"]
        st = t["step1_status"]
        cc = corp_map.get(sc, "")
        supply = fetch_pykrx_supply(sc, start_ymd, end_ymd)
        ownership = fetch_dart_ownership_events(DART_API_KEY, cc)
        grade = decide_combined_grade(st, supply)

        results.append(
            {
                "stock_code": sc,
                "step1_status": st,
                "supply_20d": supply,
                "ownership": ownership,
                "combined_grade": grade,
            }
        )

    payload = {
        "updated_at": end_dt.strftime("%Y-%m-%d %H:%M:%S"),
        "target_count": len(results),
        "results": results,
    }
    with open(OUTPUT_JSON, "w", encoding="utf-8") as f:
        json.dump(payload, f, ensure_ascii=False, indent=2)

    print(f"[Step 2 자동화 완료] 대상 {len(results)}종목")
    for r in results:
        print(
            f"- {r['stock_code']} | Step1={r['step1_status']} "
            f"| 상태={r['supply_20d']['status']} "
            f"| 외인20일={r['supply_20d']['foreign_net_20d']} "
            f"| 기관20일={r['supply_20d']['inst_net_20d']} "
            f"| 공매도평균%={r['supply_20d']['short_ratio_avg_pct']} "
            f"| 판정={r['combined_grade']}"
        )


if __name__ == "__main__":
    main()
