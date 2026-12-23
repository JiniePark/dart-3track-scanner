import json
import os
from datetime import datetime

import pandas as pd

STEP1_JSON = "data/prob_ledger/step1_latest_summary.json"
STEP2_JSON = "data/prob_ledger/step2_supply_check.json"
STEP3_JSON = "data/prob_ledger/step3_backtest_summary.json"

ORDER_CSV = "data/prob_ledger/step4_order_sheet.csv"
PLAN_MD = "data/prob_ledger/step4_execution_plan.md"

STANDARD_ALLOC_PCT = float(os.environ.get("STANDARD_ALLOC_PCT", "4.0"))   # 표준 할당 비중(총자산 대비 %)
MAX_CAP_PCT = float(os.environ.get("MAX_CAP_PCT", "3.0"))                 # 단일 종목 상한(총자산 대비 %)
TIME_STOP_DAYS = int(os.environ.get("TIME_STOP_DAYS", "3"))               # 축소 완료 시한(거래일)


def round_krx_tick(price: float) -> int:
    """KRX 호가단위 반올림"""
    if price < 2_000:
        tick = 1
    elif price < 5_000:
        tick = 5
    elif price < 20_000:
        tick = 10
    elif price < 50_000:
        tick = 50
    elif price < 200_000:
        tick = 100
    elif price < 500_000:
        tick = 500
    else:
        tick = 1_000
    return int(round(price / tick) * tick)


def load_json(path: str) -> dict:
    if not os.path.exists(path):
        return {}
    with open(path, "r", encoding="utf-8") as f:
        return json.load(f)


def decide_target_ratio(step1_status: str, supply_grade: str, bt_avg_ret: float | None) -> tuple[float, str]:
    """
    표준 할당 대비 목표 비중(%) 결정:
    - TRIGGERED + 외인·기관 동반 매도 -> 50% 이하
    - TRIGGERED (또는 WATCH + 외인·기관 동반 매도) -> 50%~60%
    - WATCH + 백테스트 평균수익 음수 -> 75% (보수적 축소)
    - CLEAR + 양호 -> 100% (보유)
    """
    if step1_status == "TRIGGERED" and "HIGH_RISK" in supply_grade:
        return 50.0, "강제 축소 (공시 TRIGGERED + 수급 악화)"
    if step1_status == "TRIGGERED":
        return 50.0, "보수적 축소 (공시 TRIGGERED, 조달 조건 미확정)"
    if step1_status == "WATCH":
        if "CAUTION" in supply_grade:
            return 60.0, "비중 축소 (공시 WATCH + 수급 악화)"
        if bt_avg_ret is not None and bt_avg_ret < 0:
            return 75.0, "비중 축소 (공시 WATCH + 백테스트 기대값 음수)"
        return 85.0, "일부 축소 (공시 WATCH)"
    return 100.0, "보유 유지"


def main():
    os.makedirs(os.path.dirname(ORDER_CSV), exist_ok=True)
    s1 = load_json(STEP1_JSON)
    s2 = load_json(STEP2_JSON)
    s3 = load_json(STEP3_JSON)

    # Step 1 상태 매핑 (TRIGGERED 우선)
    s1_map: dict[str, dict] = {}
    for row in s1.get("triggered", []):
        sc = str(row["stock_code"]).zfill(6)
        s1_map[sc] = {"status": "TRIGGERED", "report_nm": row.get("report_nm", ""), "dart_url": row.get("dart_url", "")}
    for row in s1.get("watch", []):
        sc = str(row["stock_code"]).zfill(6)
        s1_map.setdefault(sc, {"status": "WATCH", "report_nm": row.get("report_nm", ""), "dart_url": row.get("dart_url", "")})

    # Step 2 매핑
    s2_map = {str(r["stock_code"]).zfill(6): r for r in s2.get("results", [])}
    # Step 3 매핑
    s3_map = {str(r["stock_code"]).zfill(6): r for r in s3.get("results", [])}

    all_codes = sorted(set(s1_map) | set(s2_map) | set(s3_map))
    rows = []
    md_lines = [
        f"# Stage 4 실전 주문 실행 게이트 ({datetime.now().strftime('%Y-%m-%d %H:%M')})",
        "",
        "Step 1(DART 원문) → Step 2(수급·지분) → Step 3(ATR·경로 백테스트) 통합 결과입니다.",
        "",
    ]

    for sc in all_codes:
        r1 = s1_map.get(sc, {"status": "CLEAR", "report_nm": "", "dart_url": ""})
        r2 = s2_map.get(sc, {})
        r3 = s3_map.get(sc, {})

        supply = r2.get("supply_20d", {})
        vol = r3.get("volatility", {})
        bt = r3.get("backtest", {})

        last_close = vol.get("last_close")
        sl_1_5 = vol.get("suggested_sl_1_5x_atr")
        sl_2_0 = vol.get("suggested_sl_2_0x_atr")
        avg_vol_20d = vol.get("avg_vol_20d")
        bt_avg_ret = bt.get("avg_ret_conservative_pct")

        target_ratio_pct, action_label = decide_target_ratio(
            r1["status"], r2.get("combined_grade", ""), bt_avg_ret
        )
        portfolio_cap_pct = round(min(MAX_CAP_PCT, STANDARD_ALLOC_PCT * (target_ratio_pct / 100.0)), 2)

        # KRX 호가단위 반올림 가격
        sell_limit_price = round_krx_tick(last_close * 1.018) if last_close else None  # 약 +1.8% 반등 분할매도
        sl_price_1_5 = round_krx_tick(sl_1_5) if sl_1_5 else None
        sl_price_2_0 = round_krx_tick(sl_2_0) if sl_2_0 else None
        # 분할 매도 비율: 표준 100% 보유 기준 축소분의 절반 즉시 / 절반 지정가
        trim_pct_total = round(max(0.0, 100.0 - target_ratio_pct), 1)
        trim_step1 = round(trim_pct_total / 2.0, 1)
        trim_step2 = round(trim_pct_total - trim_step1, 1)

        row = {
            "stock_code": sc,
            "step1_status": r1["status"],
            "foreign_net_20d": supply.get("foreign_net_20d"),
            "inst_net_20d": supply.get("inst_net_20d"),
            "last_close": int(last_close) if last_close else None,
            "atr_20_pct": vol.get("atr_20_pct"),
            "bt_win_rate_pct": bt.get("win_rate_conservative_pct"),
            "bt_avg_ret_pct": bt_avg_ret,
            "action": action_label,
            "target_ratio_of_std_pct": target_ratio_pct,
            "max_total_asset_pct": portfolio_cap_pct,
            "trim_step1_next_day_pctp": trim_step1,
            "trim_step2_limit_pctp": trim_step2,
            "trim_step2_limit_price": sell_limit_price,
            "time_stop_days": TIME_STOP_DAYS,
            "sl_1_5x_atr_price": sl_price_1_5,
            "sl_2_0x_atr_price": sl_price_2_0,
            "avg_vol_20d": avg_vol_20d,
            "dart_url": r1.get("dart_url", ""),
        }
        rows.append(row)

        md_lines.extend([
            f"## {sc} — {action_label}",
            f"* **목표 비중:** 표준 할당의 **{target_ratio_pct:.0f}%** (총자산의 **{portfolio_cap_pct:.2f}%** 이내)",
            f"* **분할 실행:** 다음 거래일 **{trim_step1:.1f}%p** 축소 / 잔여 **{trim_step2:.1f}%p**는 **{sell_limit_price:,}원** 이상 매도 ({TIME_STOP_DAYS}거래일 내 완료)" if sell_limit_price else "* **분할 실행:** 가격 데이터 확인 필요",
            f"* **변동성 손절선 (종가 기준):** 1차(`1.5×ATR`) **{sl_price_1_5:,}원** / 2차(`2.0×ATR`) **{sl_price_2_0:,}원**" if sl_price_1_5 and sl_price_2_0 else "* **변동성 손절선:** 확인 필요",
            f"* **근거 요약:** Step1 `{r1['status']}` | 외인20일 `{supply.get('foreign_net_20d')}` · 기관20일 `{supply.get('inst_net_20d')}` | 백테스트 승률 `{bt.get('win_rate_conservative_pct')}%` · 평균수익 `{bt_avg_ret}%`",
            f"* **공시 링크:** {r1.get('dart_url', '없음')}",
            "",
        ])

    pd.DataFrame(rows).to_csv(ORDER_CSV, index=False, encoding="utf-8-sig")
    with open(PLAN_MD, "w", encoding="utf-8") as f:
        f.write("\n".join(md_lines))

    print(f"[Step 4 자동화 완료] 대상 {len(rows)}종목 -> {ORDER_CSV}, {PLAN_MD}")
    for r in rows:
        print(
            f"- {r['stock_code']} | {r['action']} | 목표={r['target_ratio_of_std_pct']:.0f}% "
            f"| 1차축소={r['trim_step1_next_day_pctp']}%p | 2차지정가={r['trim_step2_limit_price']} "
            f"| SL(1.5ATR)={r['sl_1_5x_atr_price']}"
        )


if __name__ == "__main__":
    main()
