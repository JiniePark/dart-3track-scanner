import argparse
import json
import os
import re
import smtplib
from concurrent.futures import ThreadPoolExecutor
from datetime import datetime, timedelta, timezone
from email.mime.multipart import MIMEMultipart
from email.mime.text import MIMEText

import requests

from prob_engine.watchlist_manager import load_watchlist, update_watchlist

KST = timezone(timedelta(hours=9))
DART_API_BASE = "https://opendart.fss.or.kr/api"
DART_VIEW_BASE = "https://dart.fss.or.kr/dsaf001/main.do?rcpNo="
NAVER_ITEM_URL = "https://finance.naver.com/item/main.naver?code="
NAVER_M_BASE = "https://m.stock.naver.com/api/stock"
ALERT_STATE_PATH = "cache/alerted_rcept_nos.json"

DART_API_KEY = os.environ.get("DART_API_KEY", "").strip()
NAVER_USER = os.environ.get("NAVER_USER", "").strip()
NAVER_PW = os.environ.get("NAVER_PW", "").strip()
TO_EMAIL = os.environ.get("TO_EMAIL", "").strip() or NAVER_USER

# 시그널 정규표현식 패턴 마스터
SIGNAL_PATTERNS = [
    {
        "code": "P-01",
        "category": "BULLISH",
        "label": "자사주 소각·취득",
        "signal_dir": "강한 상승",
        "horizon": "T+1 ~ T+60",
        "regex": re.compile(r"(주식소각결정|자기주식\s*취득\s*결정|자기주식취득신탁계약체결)"),
        "note": "소각 목적 여부 및 취득금액/시총 비율 확인",
    },
    {
        "code": "P-02",
        "category": "BULLISH",
        "label": "단일판매·공급계약",
        "signal_dir": "강한 상승",
        "horizon": "T+1 ~ T+20",
        "regex": re.compile(r"(단일판매ㆍ공급계약체결|단일판매\s*공급계약)"),
        "note": "매출액 대비 10% 이상(대형 20% 이상) 및 선급금 유무 확인",
    },
    {
        "code": "P-03",
        "category": "BULLISH",
        "label": "잠정실적·손익변경",
        "signal_dir": "상승",
        "horizon": "T+1 ~ T+60",
        "regex": re.compile(r"(영업\(잠정\)실적|매출액또는손익구조30%\(대규모법인은15%\)이상변경)"),
        "note": "영업이익 YoY +30% 이상 및 본업 성장 여부 확인",
    },
    {
        "code": "P-04",
        "category": "BULLISH",
        "label": "신규시설투자·증설",
        "signal_dir": "상승",
        "horizon": "T+20 ~ T+60",
        "regex": re.compile(r"(신규시설투자등|유형자산취득결정)"),
        "note": "자기자본 10% 이상 및 자체 현금 조달 여부 확인",
    },
    {
        "code": "P-05",
        "category": "BULLISH",
        "label": "공개매수·5% 대량보유",
        "signal_dir": "상승",
        "horizon": "T+1 ~ T+20",
        "regex": re.compile(r"(공개매수신고서|주식등의대량보유상황보고서)"),
        "note": "보유목적 '경영권 영향' 또는 기관 신규 5% 돌파 확인",
    },
    {
        "code": "P-06",
        "category": "BULLISH",
        "label": "밸류업·현금배당",
        "signal_dir": "상승",
        "horizon": "T+1 ~ 배당기준일",
        "regex": re.compile(r"(기업가치제고계획|현금ㆍ현물배당결정|배당기준일결정)"),
        "note": "배당성향 상향·시가배당률 4% 이상 여부 확인",
    },
    {
        "code": "P-07",
        "category": "CONTEXT",
        "label": "유상증자·CB·최대주주변경",
        "signal_dir": "조건부 분기",
        "horizon": "T+1 ~ T+60",
        "regex": re.compile(r"(유상증자결정|전환사채권발행결정|신주인수권부사채권발행결정|최대주주변경)"),
        "note": "배정방식(제3자/SI vs 주주배정/리픽싱CB) 원문 검증 필수",
    },
    {
        "code": "P-08",
        "category": "BEARISH",
        "label": "자사주처분·전환청구·중대악재 경보",
        "signal_dir": "하락·경보",
        "horizon": "즉시 점검",
        "regex": re.compile(r"(자기주식처분결정|전환청구권행사|횡령ㆍ배임혐의발생|영업정지|감사의견비적정|불성실공시법인지정)"),
        "note": "희석 물량 및 재무·거래정지 리스크 즉시 점검",
    },
]

SESSION = requests.Session()
SESSION.headers.update({"User-Agent": "Mozilla/5.0"})


def safe_float(val) -> float | None:
    if val is None:
        return None
    s = str(val).replace(",", "").replace("배", "").replace("%", "").replace("원", "").replace("억", "").strip()
    if not s or s in ("-", "N/A", "nan"):
        return None
    try:
        return float(s)
    except ValueError:
        return None


def load_alerted_set(today_str: str) -> set[str]:
    if not os.path.exists(ALERT_STATE_PATH):
        return set()
    try:
        with open(ALERT_STATE_PATH, "r", encoding="utf-8") as f:
            data = json.load(f)
        return set(data.get(today_str, []))
    except Exception:
        return set()


def save_alerted_set(today_str: str, rcept_nos: set[str]) -> None:
    os.makedirs(os.path.dirname(ALERT_STATE_PATH), exist_ok=True)
    with open(ALERT_STATE_PATH, "w", encoding="utf-8") as f:
        json.dump({today_str: sorted(rcept_nos)}, f, ensure_ascii=False, indent=2)


def fetch_kr_metrics(stock_code: str) -> dict:
    out = {"price": None, "chg_pct": None, "per": None, "pbr": None, "div_yield": None, "roe": None}
    try:
        r1 = SESSION.get(f"{NAVER_M_BASE}/{stock_code}/basic", timeout=8).json()
        out["price"] = safe_float(r1.get("closePrice"))
        out["chg_pct"] = safe_float(r1.get("fluctuationsRatio"))
    except Exception:
        pass
    try:
        r2 = SESSION.get(f"{NAVER_M_BASE}/{stock_code}/integration", timeout=8).json()
        for item in (r2.get("totalInfos") or []):
            k = item.get("code", "")
            v = safe_float(item.get("value"))
            if k == "per":
                out["per"] = v
            elif k == "pbr":
                out["pbr"] = v
            elif k == "dividendYieldRatio":
                out["div_yield"] = v
            elif k == "roe":
                out["roe"] = v
    except Exception:
        pass
    return out


def score_30pt(metrics: dict, signal_category: str) -> dict:
    """가치(10) + 배당(10) + 성장(10) = 총점 30점 만점 간이 정량 채점"""
    if signal_category == "BEARISH":
        return {"value_pts": 0.0, "div_pts": 0.0, "growth_pts": 0.0, "total_score": 0.0}

    pbr = metrics.get("pbr")
    per = metrics.get("per")
    dy = metrics.get("div_yield")
    roe = metrics.get("roe")
    chg = metrics.get("chg_pct")

    # 1) 가치 10점 (PBR 5 + PER 5)
    pbr_pts = 0.0
    if pbr is not None and pbr > 0:
        pbr_pts = 5.0 if pbr <= 0.4 else (4.0 if pbr <= 0.7 else (3.0 if pbr <= 1.0 else (1.5 if pbr <= 1.5 else 0.5)))
    per_pts = 0.0
    if per is not None and per > 0:
        per_pts = 5.0 if per <= 7.0 else (4.0 if per <= 10.0 else (3.0 if per <= 15.0 else (1.5 if per <= 22.0 else 0.5)))
    val_pts = round(pbr_pts + per_pts, 1)

    # 2) 배당 10점
    div_pts = round(min(10.0, max(0.0, (dy or 0.0) * 1.8)), 1) if (dy is not None and dy > 0) else 0.0

    # 3) 성장 10점 (ROE 7 + 당일 추세 3)
    roe_pts = round(min(7.0, max(0.0, (roe or 0.0) * 0.45)), 1) if (roe is not None and roe > 0) else 0.0
    mom_pts = 3.0 if (chg is not None and chg > 2.0) else (2.0 if (chg is not None and chg >= 0) else 0.5)
    gro_pts = round(min(10.0, roe_pts + mom_pts), 1)

    total = round(min(30.0, val_pts + div_pts + gro_pts), 1)
    return {"value_pts": val_pts, "div_pts": div_pts, "growth_pts": gro_pts, "total_score": total}


def fetch_dart_list(bgn_de: str, end_de: str, max_pages: int = 8) -> list[dict]:
    if not DART_API_KEY:
        print("[WARN] DART_API_KEY 미설정")
        return []
    rows = []
    for page in range(1, max_pages + 1):
        try:
            res = SESSION.get(
                f"{DART_API_BASE}/list.json",
                params={
                    "crtfc_key": DART_API_KEY,
                    "bgn_de": bgn_de,
                    "end_de": end_de,
                    "page_no": page,
                    "page_count": 100,
                },
                timeout=15,
            ).json()
            if res.get("status") != "000":
                break
            items = res.get("list") or []
            if not items:
                break
            rows.extend(items)
            if len(items) < 100:
                break
        except Exception:
            break
    return rows


def match_disclosures(disclosures: list[dict], today_str: str, watchlist_codes: set[str], realtime: bool) -> tuple[list[dict], set[str]]:
    already_alerted = load_alerted_set(today_str) if realtime else set()
    updated_alerted = set(already_alerted)
    dedup_map: dict[tuple[str, str], dict] = {}

    for d in disclosures:
        rno = str(d.get("rcept_no") or "").strip()
        sc = str(d.get("stock_code") or "").strip().zfill(6)
        cname = str(d.get("corp_name") or "").strip()
        rnm = str(d.get("report_nm") or "").strip()
        rdt = str(d.get("rcept_dt") or "").strip()

        if len(sc) != 6 or sc == "000000" or "스팩" in cname or not rno:
            continue
        if realtime and rno in already_alerted:
            continue

        matched_pat = None
        for pat in SIGNAL_PATTERNS:
            if pat["regex"].search(rnm):
                matched_pat = pat
                break
        if not matched_pat:
            continue

        is_holding = sc in watchlist_codes
        # 하락/경보 공시는 watchlist 등록 종목만 포착
        if matched_pat["category"] == "BEARISH" and not is_holding:
            continue

        key = (sc, matched_pat["code"])
        # 동일 종목·패턴 중복 시 최신 접수번호(rcept_no) 우선 유지
        prev = dedup_map.get(key)
        if prev is None or rno > prev["rcept_no"]:
            dedup_map[key] = {
                "stock_code": sc,
                "corp_name": cname,
                "report_nm": rnm,
                "rcept_dt": rdt,
                "rcept_no": rno,
                "pattern_code": matched_pat["code"],
                "pattern_label": matched_pat["label"],
                "category": matched_pat["category"],
                "signal_dir": matched_pat["signal_dir"],
                "horizon": matched_pat["horizon"],
                "note": matched_pat["note"],
                "is_holding": is_holding,
            }
        updated_alerted.add(rno)

    return list(dedup_map.values()), updated_alerted


def enrich_and_score(hits: list[dict]) -> list[dict]:
    if not hits:
        return []

    def _worker(h: dict) -> dict:
        m = fetch_kr_metrics(h["stock_code"])
        s = score_30pt(m, h["category"])
        return {**h, **m, **s}

    with ThreadPoolExecutor(max_workers=8) as ex:
        enriched = list(ex.map(_worker, hits))

    enriched.sort(key=lambda x: (x["category"] != "BEARISH", x["total_score"]), reverse=True)
    return enriched


def build_html_report(rows: list[dict], mode_label: str, today_dash: str, wl_stats: dict) -> str:
    colors = {"BULLISH": "#15803d", "CONTEXT": "#7e22ce", "BEARISH": "#dc2626"}
    trs = []
    for r in rows:
        c = colors.get(r["category"], "#111827")
        price_str = f"{int(r['price']):,}" if r.get("price") else "-"
        pbr_str = f"{r['pbr']:.2f}" if r.get("pbr") is not None else "-"
        per_str = f"{r['per']:.1f}" if r.get("per") is not None else "-"
        dy_str = f"{r['div_yield']:.2f}%" if r.get("div_yield") is not None else "-"
        hold_badge = " [WL]" if r.get("is_holding") else ""
        trs.append(
            f"<tr>"
            f"<td><a href='{NAVER_ITEM_URL}{r['stock_code']}' style='color:#1d4ed8;font-weight:bold;text-decoration:none'>{r['corp_name']}({r['stock_code']})</a>{hold_badge}</td>"
            f"<td style='color:#7e22ce;font-weight:bold'>[{r['pattern_code']}] {r['pattern_label']}</td>"
            f"<td style='color:{c};font-weight:bold'>{r['signal_dir']}</td>"
            f"<td style='color:#1d4ed8;font-weight:bold;text-align:right'>{r['total_score']:.1f} / 30</td>"
            f"<td style='text-align:right'>{price_str}</td>"
            f"<td style='text-align:center'>{pbr_str} / {per_str} / {dy_str}</td>"
            f"<td><a href='{DART_VIEW_BASE}{r['rcept_no']}' style='color:#111827'>{r['report_nm']}</a></td>"
            f"</tr>"
        )
    table_body = "\n".join(trs) if trs else "<tr><td colspan='7'>포착된 공시가 없습니다.</td></tr>"
    return f"""
    <html><body style="font-family:Arial,sans-serif;color:#111827">
      <h2 style="color:#1d4ed8">[DART 3-Track 스캐너] {today_dash} ({mode_label})</h2>
      <p>포착 <b>{len(rows)}건</b> | Watchlist 갱신: 총 <b>{wl_stats['total']}</b>종목 (신규 {wl_stats['added']}, 갱신 {wl_stats['updated']}, 만료 {wl_stats['expired']}, 상한제외 {wl_stats['trimmed']})</p>
      <table border="1" cellspacing="0" cellpadding="6" style="border-collapse:collapse;font-size:13px;width:100%">
        <tr style="background:#f3f4f6">
          <th>종목 (네이버금융)</th><th>패턴</th><th>시그널</th><th>총점</th><th>현재가</th><th>PBR / PER / 배당</th><th>공시 원문 (DART)</th>
        </tr>
        {table_body}
      </table>
    </body></html>
    """


def send_email(subject: str, html_body: str) -> None:
    if not (NAVER_USER and NAVER_PW and TO_EMAIL):
        print("[WARN] 메일 환경변수 미설정으로 발송 생략")
        return
    msg = MIMEMultipart("alternative")
    msg["Subject"] = subject
    msg["From"] = NAVER_USER
    msg["To"] = TO_EMAIL
    msg.attach(MIMEText(html_body, "html", "utf-8"))
    with smtplib.SMTP_SSL("smtp.naver.com", 465, timeout=20) as smtp:
        smtp.login(NAVER_USER, NAVER_PW)
        smtp.sendmail(NAVER_USER, [TO_EMAIL], msg.as_string())
    print(f"[INFO] 메일 발송 완료: {subject}")


def main():
    parser = argparse.ArgumentParser()
    parser.add_argument("--mode", choices=["realtime", "scheduled"], default="scheduled")
    args = parser.parse_args()

    now_kst = datetime.now(KST)
    today_str = now_kst.strftime("%Y%m%d")
    today_dash = now_kst.strftime("%Y-%m-%d")
    bgn_str = today_str if args.mode == "realtime" else (now_kst - timedelta(days=2)).strftime("%Y%m%d")

    watchlist_items = load_watchlist()
    watchlist_codes = {str(x.get("stock_code", "")).zfill(6) for x in watchlist_items}

    raw_list = fetch_dart_list(bgn_str, today_str)
    hits, updated_alerted = match_disclosures(
        raw_list, today_str, watchlist_codes, realtime=(args.mode == "realtime")
    )

    if args.mode == "realtime" and not hits:
        print(f"[INFO] {today_dash} realtime 신규 포착 0건 -> 메일 미발송 종료")
        return

    all_scored_rows = enrich_and_score(hits)

    # 15점 이상 상승 전망 종목을 data/watchlist.json에 자동 누적·상한(30) 관리
    wl_candidates = [
        {
            "stock_code": row.get("stock_code"),
            "name": row.get("corp_name", ""),
            "score": row.get("total_score", 0),
            "pattern": row.get("pattern_code", ""),
            "signal": row.get("signal_dir", ""),
            "rcept_no": row.get("rcept_no", ""),
            "report_nm": row.get("report_nm", ""),
            "note": row.get("note", ""),
        }
        for row in all_scored_rows
    ]
    wl_stats = update_watchlist(wl_candidates)
    print(f"[Watchlist 자동 갱신] {wl_stats}")

    if args.mode == "realtime":
        save_alerted_set(today_str, updated_alerted)

    mode_label = "실시간 수시" if args.mode == "realtime" else "정기 브리핑"
    html = build_html_report(all_scored_rows, mode_label, today_dash, wl_stats)
    subject = f"[DART 3-Track {mode_label}] {today_dash} 포착 {len(all_scored_rows)}건"
    send_email(subject, html)


if __name__ == "__main__":
    main()
