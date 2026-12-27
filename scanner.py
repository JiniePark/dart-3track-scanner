import argparse
import html
import json
import os
import re
import smtplib
import time
from concurrent.futures import ThreadPoolExecutor, as_completed
from datetime import date, datetime, timedelta
from email.header import Header
from email.mime.multipart import MIMEMultipart
from email.mime.text import MIMEText
from pathlib import Path
from typing import Any
from zoneinfo import ZoneInfo

import requests

try:
    import OpenDartReader
except ImportError:
    OpenDartReader = None

try:
    import pandas as pd
except ImportError:
    pd = None

from signal_report_builder import build_precision_signal_email

# ---------------------------------------------------------------------------
# 기본 설정 및 경로
# ---------------------------------------------------------------------------
KST = ZoneInfo("Asia/Seoul")
DART_API_KEY = os.environ.get("DART_API_KEY", "").strip()
NAVER_USER = os.environ.get("NAVER_USER", "").strip()
NAVER_PW = (
    os.environ.get("NAVER_PW", "").strip()
    or os.environ.get("NAVER_APP_PASS", "").strip()
)
TO_EMAIL = os.environ.get("TO_EMAIL", "").strip() or NAVER_USER

DART_LIST_URL = "https://opendart.fss.or.kr/api/list.json"
DART_VIEW_BASE = "https://dart.fss.or.kr/dsaf001/main.do?rcpNo="
NAVER_ITEM_URL = "https://finance.naver.com/item/main.naver?code="

CRITERIA_PATH = Path("criteria.json")
WATCHLIST_PATH = Path("data/watchlist.json")
CACHE_DIR = Path("cache")
CORP_EVAL_CACHE_PATH = CACHE_DIR / "corp_eval_cache.json"
ALERTED_CACHE_PATH = CACHE_DIR / "alerted_rcept_nos.json"
LATEST_CANDIDATES_PATH = CACHE_DIR / "latest_candidates.json"

EVAL_CACHE_TTL_DAYS = 7
MAX_WATCHLIST_SIZE = 30
WATCHLIST_EXPIRE_DAYS = 45

# 속도·API 한도 보호용 환경변수
MAX_NEW_EVAL_PER_RUN = int(os.environ.get("MAX_NEW_EVAL_PER_RUN", "80"))
MAX_SCAN_SECONDS = int(os.environ.get("MAX_SCAN_SECONDS", "420"))
MAX_QUOTE_WORKERS = int(os.environ.get("MAX_QUOTE_WORKERS", "8"))
MAX_QUOTE_FETCH = int(os.environ.get("MAX_QUOTE_FETCH", "80"))

SLOT_LABELS = {
    "MORNING": "장전 08:05",
    "AFTERNOON": "장중 13:10",
    "CLOSING": "장후 19:00",
}

# ---------------------------------------------------------------------------
# P-01 ~ P-08 시그널 분류 규칙
# ---------------------------------------------------------------------------
SIGNAL_RULES = [
    ("P-08C", "BEARISH", "상폐·영업정지·불성실", ("상장폐지", "영업정지", "감사의견", "불성실공시법인")),
    ("P-08D", "BEARISH", "공급계약 해지", ("공급계약해지", "판매ㆍ공급계약해지", "단일판매ㆍ공급계약해지")),
    ("P-08B", "BEARISH", "CB·BW 전환·물량", ("전환청구권행사", "신주인수권행사", "전환사채(해외전환사채")),
    ("P-08A", "BEARISH", "자사주 처분 물량", ("자기주식처분결정",)),
    ("P-07E", "BEARISH", "리픽싱·CB·BW 발행", ("전환사채권발행결정", "신주인수권부사채권발행결정")),
    ("P-01A", "BULLISH", "자사주 취득·소각", ("주식소각결정", "자기주식취득결정", "자기주식취득신탁계약체결결정")),
    ("P-01B", "BULLISH", "공개매수·상폐촉매", ("공개매수", "주식등의포괄적교환")),
    ("P-02A", "BULLISH", "단일판매·공급계약", ("단일판매ㆍ공급계약체결", "단일판매·공급계약체결")),
    ("P-03A", "BULLISH", "잠정실적·손익변동", ("연결재무제표기준영업(잠정)실적", "매출액또는손익구조30%")),
    ("P-04A", "BULLISH", "신규시설투자 증설", ("신규시설투자",)),
    ("P-04B", "CONTEXT", "5% 대량보유(일반)", ("주식등의대량보유상황보고서(일반)",)),
    ("P-04C", "CONTEXT", "임원·주요주주 소유", ("임원ㆍ주요주주특정증권등소유상황보고서", "임원·주요주주특정증권등소유상황보고서")),
    ("P-05A", "BULLISH", "기업가치제고(밸류업)", ("기업가치제고계획",)),
    ("P-05B", "BULLISH", "현금배당 확정·증액", ("현금ㆍ현물배당결정", "현금·현물배당결정")),
    ("P-06A", "CONTEXT", "유상증자 결정", ("유상증자결정",)),
    ("P-06B", "CONTEXT", "최대주주 변경", ("최대주주변경",)),
]

URGENT_KEYWORDS = ("공개매수", "포괄적교환", "상장폐지", "기업가치제고계획")
PEF_KEYWORDS = ("사모투자", "PEF", "파트너스", "인베스트먼트", "자산운용", "캐피탈", "펀드", "유한회사")


# ---------------------------------------------------------------------------
# JSON 및 날짜 유틸리티
# ---------------------------------------------------------------------------
def load_json(path: Path, default: Any) -> Any:
    if not path.exists():
        return default
    try:
        with path.open("r", encoding="utf-8") as f:
            return json.load(f)
    except Exception as e:
        print(f"[WARN] JSON 로드 실패({path}): {e}", flush=True)
        return default


def save_json(path: Path, data: Any) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    with path.open("w", encoding="utf-8") as f:
        json.dump(data, f, ensure_ascii=False, indent=2)


def normalize_text(s: str) -> str:
    return re.sub(r"\s+", "", str(s or "")).replace("ㆍ", "·")


def resolve_slot(raw_slot: str | None) -> str:
    s = (raw_slot or os.environ.get("RUN_SLOT", "") or "AUTO").strip().upper()
    if s in ("MORNING", "AFTERNOON", "CLOSING"):
        return s
    hour_kst = datetime.now(KST).hour
    if hour_kst < 11:
        return "MORNING"
    if hour_kst < 16:
        return "AFTERNOON"
    return "CLOSING"


def is_weekend_kst(d: date) -> bool:
    return d.weekday() >= 5  # 토(5), 일(6)


def get_week_start_monday(d: date) -> date:
    return d - timedelta(days=d.weekday())


def get_business_lookback_start(end_date: date, business_days: int = 3) -> date:
    """주말(토·일)을 제외하고 end_date 포함 기준 business_days 영업일 시작일을 반환."""
    cur = end_date
    counted = 0
    while True:
        if cur.weekday() < 5:
            counted += 1
            if counted >= business_days:
                return cur
        cur -= timedelta(days=1)


def compute_query_windows(
    now_date: date,
    lookback_days: int | None = None,
) -> dict[str, Any]:
    """
    - 주말(토·일): 해당 주 월요일 ~ 기준일 전체 공시 반영 (주간 일체)
    - 평일(일간 집계): 직전 3영업일 흐름 중심 반영
    - lookback_days 지정 시: 수동 재검증용으로 해당 일수 윈도우 적용
    """
    weekend = is_weekend_kst(now_date)
    week_monday = get_week_start_monday(now_date)
    biz3_start = get_business_lookback_start(now_date, business_days=3)

    if lookback_days is not None and lookback_days > 0:
        manual_start = now_date - timedelta(days=lookback_days - 1)
        sig_start = manual_start
        track_start = manual_start
        window_mode = f"MANUAL_{lookback_days}D"
    elif weekend:
        sig_start = week_monday
        track_start = week_monday
        window_mode = "WEEKEND_FULL_WEEK"
    else:
        sig_start = biz3_start
        track_start = min(biz3_start, now_date - timedelta(days=6))
        window_mode = "DAILY_3BIZ_FLOW"

    return {
        "window_mode": window_mode,
        "is_weekend": weekend,
        "sig_bgn": sig_start.strftime("%Y%m%d"),
        "track_bgn": track_start.strftime("%Y%m%d"),
        "week_monday": week_monday.strftime("%Y%m%d"),
        "biz3_start": biz3_start.strftime("%Y%m%d"),
    }


# ---------------------------------------------------------------------------
# OpenDART 공시 수집
# ---------------------------------------------------------------------------
def fetch_disclosures(bgn_de: str, end_de: str, max_pages: int = 50) -> tuple[list[dict], bool]:
    if not DART_API_KEY:
        print("[WARN] DART_API_KEY 미설정 -> 공시 조회 생략", flush=True)
        return [], False

    items: list[dict] = []
    quota_hit = False
    session = requests.Session()

    for page in range(1, max_pages + 1):
        params = {
            "crtfc_key": DART_API_KEY,
            "bgn_de": bgn_de,
            "end_de": end_de,
            "page_no": str(page),
            "page_count": "100",
            "last_reprt_at": "N",
        }
        try:
            resp = session.get(DART_LIST_URL, params=params, timeout=15)
            data = resp.json()
        except Exception as e:
            print(f"[WARN] DART list.json 요청 실패(page={page}): {e}", flush=True)
            break

        status = str(data.get("status", ""))
        if status == "013":
            break
        if status == "020":
            quota_hit = True
            print("[WARN] OpenDART 일일 요청 한도 초과(status=020)", flush=True)
            break
        if status != "000":
            print(f"[WARN] OpenDART 응답 오류(status={status}): {data.get('message')}", flush=True)
            break

        batch = data.get("list", [])
        if not batch:
            break

        for row in batch:
            stock_code = str(row.get("stock_code", "") or "").strip()
            corp_cls = str(row.get("corp_cls", "") or "").strip()
            if stock_code and corp_cls in ("Y", "K"):
                items.append(row)

        total_page = int(data.get("total_page", page) or page)
        if page >= total_page:
            break
        time.sleep(0.05)

    dedup: dict[str, dict] = {}
    for it in items:
        rcept_no = str(it.get("rcept_no", "")).strip()
        if rcept_no:
            dedup[rcept_no] = it

    return sorted(dedup.values(), key=lambda x: x.get("rcept_no", ""), reverse=True), quota_hit


# ---------------------------------------------------------------------------
# 시세/투자지표 병렬 조회 (네이버 금융)
# ---------------------------------------------------------------------------
def fetch_naver_quote(stock_code: str) -> dict[str, Any]:
    out = {"price": None, "change_pct": None, "pbr": None, "per": None, "div_yield": None}
    if not stock_code:
        return out
    try:
        url = f"{NAVER_ITEM_URL}{stock_code}"
        resp = requests.get(url, headers={"User-Agent": "Mozilla/5.0"}, timeout=4)
        if resp.status_code != 200:
            return out
        text = resp.text

        m_price = re.search(r'<p class="no_today">.*?<span class="blind">([\d,]+)</span>', text, re.S)
        if m_price:
            out["price"] = float(m_price.group(1).replace(",", ""))

        m_exday = re.search(r'<p class="no_exday">(.*?)</p>', text, re.S)
        if m_exday:
            ex_html = m_exday.group(1)
            m_pct = re.search(r'<span class="blind">([\d.]+)</span>\s*<span class="per">', ex_html, re.S)
            if m_pct:
                val = float(m_pct.group(1))
                if "ico minus" in ex_html or "nv_down" in ex_html:
                    val = -val
                out["change_pct"] = val

        m_per = re.search(r'id="_per">([\d.,]+)</em>', text)
        if m_per:
            out["per"] = float(m_per.group(1).replace(",", ""))

        m_pbr = re.search(r'id="_pbr">([\d.,]+)</em>', text)
        if m_pbr:
            out["pbr"] = float(m_pbr.group(1).replace(",", ""))

        m_dvr = re.search(r'id="_dvr">([\d.,]+)</em>', text)
        if m_dvr:
            out["div_yield"] = float(m_dvr.group(1).replace(",", ""))
    except Exception:
        pass
    return out


def fetch_quotes_parallel(codes: list[str]) -> dict[str, dict[str, Any]]:
    unique_codes = [c for c in dict.fromkeys(codes) if c][:MAX_QUOTE_FETCH]
    if not unique_codes:
        return {}
    result: dict[str, dict[str, Any]] = {}
    workers = min(MAX_QUOTE_WORKERS, len(unique_codes))
    with ThreadPoolExecutor(max_workers=workers) as ex:
        futures = {ex.submit(fetch_naver_quote, c): c for c in unique_codes}
        for fut in as_completed(futures):
            code = futures[fut]
            try:
                result[code] = fut.result()
            except Exception:
                result[code] = {}
    return result


# ---------------------------------------------------------------------------
# 시그널 분류 및 점수 계산
# ---------------------------------------------------------------------------
def classify_signal(report_nm: str) -> tuple[str, str, str] | None:
    norm = normalize_text(report_nm)
    for code, cat, label, keywords in SIGNAL_RULES:
        if any(normalize_text(kw) in norm for kw in keywords):
            return code, cat, label
    return None


def score_signal_row(pattern_code: str, category: str, quote: dict[str, Any]) -> dict[str, float]:
    pbr = quote.get("pbr")
    per = quote.get("per")
    dy = quote.get("div_yield")

    val_score = 2.0
    if pbr is not None:
        if pbr <= 0.4:
            val_score += 5.0
        elif pbr <= 0.7:
            val_score += 3.5
        elif pbr <= 1.0:
            val_score += 2.0
        elif pbr > 2.5:
            val_score -= 1.0
    if per is not None and 0 < per <= 10:
        val_score += 3.0
    elif per is not None and 10 < per <= 15:
        val_score += 1.5
    val_score = max(0.0, min(10.0, round(val_score, 1)))

    div_score = 0.0
    if dy is not None:
        if dy >= 6.0:
            div_score = 9.0
        elif dy >= 4.0:
            div_score = 7.0
        elif dy >= 2.5:
            div_score = 4.5
        elif dy >= 1.0:
            div_score = 2.5
    div_score = max(0.0, min(10.0, round(div_score, 1)))

    growth_map = {
        "P-01A": 7.5, "P-01B": 9.0, "P-02A": 6.5, "P-03A": 7.0,
        "P-04A": 6.0, "P-04B": 5.0, "P-04C": 4.5, "P-05A": 6.0,
        "P-05B": 6.5, "P-06A": 4.0, "P-06B": 5.0,
    }
    growth_score = growth_map.get(pattern_code, 1.0 if category == "BEARISH" else 3.0)
    total = round(val_score + div_score + growth_score, 1)

    return {
        "value_score": val_score,
        "div_score": div_score,
        "growth_score": growth_score,
        "total_score": total,
    }


def build_signal_rows(
    disclosures: list[dict],
    watchlist_codes: set[str],
    fetch_quotes: bool = True,
) -> list[dict]:
    matched_items: list[tuple[dict, tuple[str, str, str]]] = []
    for d in disclosures:
        matched = classify_signal(str(d.get("report_nm", "")).strip())
        if matched:
            matched_items.append((d, matched))

    if not matched_items:
        return []

    quote_cache: dict[str, dict[str, Any]] = {}
    if fetch_quotes:
        codes = [str(d.get("stock_code", "")).strip() for d, _ in matched_items]
        quote_cache = fetch_quotes_parallel(codes)

    rows: list[dict] = []
    for d, (pattern_code, category, pattern_label) in matched_items:
        stock_code = str(d.get("stock_code", "")).strip()
        quote = quote_cache.get(stock_code, {})
        scores = score_signal_row(pattern_code, category, quote)
        signal_dir = (
            "하락/주의" if category == "BEARISH"
            else ("상승" if category == "BULLISH" else "중립/추적")
        )
        rows.append({
            "corp_name": str(d.get("corp_name", "")).strip(),
            "stock_code": stock_code,
            "rcept_no": str(d.get("rcept_no", "")).strip(),
            "rcept_dt": str(d.get("rcept_dt", "")).strip(),
            "report_nm": str(d.get("report_nm", "")).strip(),
            "pattern_code": pattern_code,
            "pattern_label": pattern_label,
            "category": category,
            "signal_dir": signal_dir,
            "price": quote.get("price"),
            "change_pct": quote.get("change_pct"),
            "pbr": quote.get("pbr"),
            "per": quote.get("per"),
            "div_yield": quote.get("div_yield"),
            "is_holding": stock_code in watchlist_codes,
            **scores,
        })

    rows.sort(key=lambda x: (x["category"] == "BEARISH", -x["total_score"]))
    return rows


# ---------------------------------------------------------------------------
# 3-Track 정량 평가 및 최적화 캐시
# ---------------------------------------------------------------------------
def is_cache_fresh(entry: dict, today_dash: str) -> bool:
    ev_at = str(entry.get("evaluated_at", "")).strip()
    if not ev_at:
        return False
    try:
        dt = datetime.strptime(ev_at, "%Y-%m-%d").date()
        cur = datetime.strptime(today_dash, "%Y-%m-%d").date()
        return (cur - dt).days < EVAL_CACHE_TTL_DAYS
    except ValueError:
        return False


def _to_float(val: Any) -> float | None:
    if val is None:
        return None
    s = str(val).replace(",", "").strip()
    if not s or s in ("-", "N/A", "nan"):
        return None
    try:
        return float(s)
    except ValueError:
        return None


def evaluate_corp_financials(dart: Any, corp_code: str) -> dict[str, Any]:
    """속도 최적화: 3분기(11014) -> 사업보고서(11011) 순으로 당해/전년 연결·별도 조회."""
    info = {
        "debt_ratio": None,
        "net_cash_eok": None,
        "major_ratio": None,
        "pef_ratio": 0.0,
        "pef_name": "",
    }
    if not dart or not corp_code:
        return info

    year = datetime.now(KST).year
    reprt_order = ("11014", "11011")
    fs_df = None

    for y in (year, year - 1):
        for rcode in reprt_order:
            for fs_div in ("CFS", "OFS"):
                try:
                    df = dart.finstate_all(corp_code, y, reprt_code=rcode, fs_div=fs_div)
                    if df is not None and not df.empty:
                        fs_df = df
                        break
                except Exception:
                    continue
            if fs_df is not None:
                break
        if fs_df is not None:
            break

    if fs_df is not None and pd is not None:
        def _find_amt(kw: str) -> float | None:
            sub = fs_df[fs_df["account_nm"].astype(str).str.replace(" ", "", regex=False).str.contains(kw, na=False)]
            if not sub.empty:
                return _to_float(sub.iloc[0].get("thstrm_amount"))
            return None

        liab = _find_amt("부채총계")
        equity = _find_amt("자본총계")
        cash = _find_amt("현금및현금성자산") or 0.0
        st_fin = _find_amt("단기금융상품") or 0.0
        st_debt = _find_amt("단기차입금") or 0.0
        lt_debt = _find_amt("장기차입금") or 0.0
        bond = _find_amt("사채") or 0.0

        if liab is not None and equity and equity > 0:
            info["debt_ratio"] = round((liab / equity) * 100, 1)
        info["net_cash_eok"] = round((cash + st_fin - st_debt - lt_debt - bond) / 1e8, 0)

    try:
        ms_df = dart.major_shareholders(corp_code)
        if ms_df is not None and not ms_df.empty:
            total_maj = 0.0
            pef_sum = 0.0
            pef_names: list[str] = []
            for _, r in ms_df.iterrows():
                nm = str(r.get("nm", "") or "")
                ratio = _to_float(r.get("trmend_posesn_stock_qota_rt")) or 0.0
                if "계" in nm and len(nm) <= 3:
                    continue
                total_maj = max(total_maj, ratio)
                if any(k in nm for k in PEF_KEYWORDS):
                    pef_sum += ratio
                    pef_names.append(f"{nm}({ratio:.1f}%)")
            info["major_ratio"] = round(total_maj, 1)
            info["pef_ratio"] = round(pef_sum, 1)
            info["pef_name"] = ", ".join(pef_names[:2])
    except Exception:
        pass

    return info


def get_track_thresholds(criteria: dict) -> dict[str, dict[str, float]]:
    hp = criteria.get("hard_pass_tracks", {}) if isinstance(criteria, dict) else {}
    return {
        "Track A": {
            "min_major": float(hp.get("Track A", {}).get("min_major_ratio", 50.0)),
            "max_debt": float(hp.get("Track A", {}).get("max_debt_ratio", 100.0)),
            "min_net_cash": float(hp.get("Track A", {}).get("min_net_cash_eok", 0.0)),
        },
        "Track B": {
            "min_major": float(hp.get("Track B", {}).get("min_major_ratio", 25.0)),
            "min_pef": float(hp.get("Track B", {}).get("min_pef_ratio", 5.0)),
            "max_debt": float(hp.get("Track B", {}).get("max_debt_ratio", 120.0)),
        },
        "Track C": {
            "min_pef": float(hp.get("Track C", {}).get("min_pef_ratio", 30.0)),
            "max_debt": float(hp.get("Track C", {}).get("max_debt_ratio", 150.0)),
        },
    }


def run_three_track_scan(
    disclosures: list[dict],
    criteria: dict,
    today_dash: str,
    force_reeval: bool = False,
) -> dict[str, Any]:
    t_start = time.time()
    results: dict[str, Any] = {
        "urgent": [],
        "Track A": [],
        "Track B": [],
        "Track C": [],
        "evaluated_new": 0,
        "cache_hits": 0,
        "skipped_cap": 0,
        "missing_debt": 0,
        "missing_major": 0,
    }

    seen_urgent: set[str] = set()
    for d in disclosures:
        rep = str(d.get("report_nm", "")).strip()
        norm = normalize_text(rep)
        if not any(normalize_text(kw) in norm for kw in URGENT_KEYWORDS):
            continue
        rcept_no = str(d.get("rcept_no", "")).strip()
        if rcept_no in seen_urgent:
            continue
        seen_urgent.add(rcept_no)
        badge = "긴급 투자검토" if ("공개매수" in norm or "포괄적교환" in norm) else ("철회·주의" if "상장폐지" in norm else "보류·검증")
        results["urgent"].append({
            "corp_name": str(d.get("corp_name", "")).strip(),
            "stock_code": str(d.get("stock_code", "")).strip(),
            "rcept_no": rcept_no,
            "rcept_dt": str(d.get("rcept_dt", "")).strip(),
            "badge": badge,
            "desc": rep,
        })

    if not DART_API_KEY or OpenDartReader is None:
        print("[WARN] OpenDartReader 또는 DART_API_KEY 미사용 -> 3-Track 정량 평가 생략", flush=True)
        return results

    eval_cache = load_json(CORP_EVAL_CACHE_PATH, {})
    dart = OpenDartReader(DART_API_KEY)
    th = get_track_thresholds(criteria)

    candidate_map: dict[str, dict] = {}
    target_kw = ("대량보유상황보고서", "임원·주요주주특정증권", "임원ㆍ주요주주특정증권", "자기주식")
    for d in disclosures:
        rep = normalize_text(str(d.get("report_nm", "")))
        if any(normalize_text(k) in rep for k in target_kw):
            sc = str(d.get("stock_code", "")).strip()
            if sc and sc not in candidate_map:
                candidate_map[sc] = d

    for sc, d in candidate_map.items():
        cached = eval_cache.get(sc)
        if (
            not force_reeval
            and isinstance(cached, dict)
            and is_cache_fresh(cached, today_dash)
            and isinstance(cached.get("data"), dict)
        ):
            fin = cached["data"]
            results["cache_hits"] += 1
        else:
            if results["evaluated_new"] >= MAX_NEW_EVAL_PER_RUN or (time.time() - t_start) >= MAX_SCAN_SECONDS:
                results["skipped_cap"] += 1
                continue
            fin = evaluate_corp_financials(dart, str(d.get("corp_code", "")).strip())
            eval_cache[sc] = {"evaluated_at": today_dash, "data": fin}
            results["evaluated_new"] += 1

        maj = fin.get("major_ratio")
        pef = float(fin.get("pef_ratio") or 0.0)
        debt = fin.get("debt_ratio")
        ncash = fin.get("net_cash_eok")

        if debt is None:
            results["missing_debt"] += 1
        if maj is None:
            results["missing_major"] += 1

        pef_tag = f" [{fin.get('pef_name')}]" if fin.get("pef_name") else ""
        summary = (
            f"최대주주 {maj if maj is not None else '-'}% · "
            f"PEF/펀드 {pef:.1f}% · "
            f"부채비율 {debt if debt is not None else '-'}% · "
            f"순현금 {f'{int(ncash):,}억' if ncash is not None else '-'}{pef_tag}"
        )
        entry = {
            "corp_name": str(d.get("corp_name", "")).strip(),
            "stock_code": sc,
            "rcept_no": str(d.get("rcept_no", "")).strip(),
            "rcept_dt": str(d.get("rcept_dt", "")).strip(),
            "report_nm": str(d.get("report_nm", "")).strip(),
            "summary": summary,
            "major_ratio": maj,
            "pef_ratio": pef,
            "debt_ratio": debt,
            "net_cash_eok": ncash,
        }

        if (
            maj is not None and maj >= th["Track A"]["min_major"]
            and pef < 5.0
            and debt is not None and debt <= th["Track A"]["max_debt"]
            and ncash is not None and ncash >= th["Track A"]["min_net_cash"]
        ):
            results["Track A"].append(entry)
        elif (
            maj is not None and maj >= th["Track B"]["min_major"]
            and pef >= th["Track B"]["min_pef"]
            and debt is not None and debt <= th["Track B"]["max_debt"]
        ):
            results["Track B"].append(entry)
        elif (
            pef >= th["Track C"]["min_pef"]
            and debt is not None and debt <= th["Track C"]["max_debt"]
        ):
            results["Track C"].append(entry)

    save_json(CORP_EVAL_CACHE_PATH, eval_cache)
    print(
        f"[3-Track 완료] 신규={results['evaluated_new']} · 캐시={results['cache_hits']} · "
        f"상한스킵={results['skipped_cap']} · 결측(부채={results['missing_debt']},주주={results['missing_major']}) · "
        f"A/B/C={len(results['Track A'])}/{len(results['Track B'])}/{len(results['Track C'])} · "
        f"소요={time.time() - t_start:.1f}s",
        flush=True,
    )
    return results


# ---------------------------------------------------------------------------
# Watchlist 자동 갱신
# ---------------------------------------------------------------------------
def update_watchlist(three_track: dict[str, Any], today_dash: str) -> dict[str, int]:
    wl_data = load_json(WATCHLIST_PATH, [])
    wl_list = wl_data.get("items", []) if isinstance(wl_data, dict) else (wl_data if isinstance(wl_data, list) else [])
    by_code = {str(x.get("stock_code", "")): x for x in wl_list if isinstance(x, dict) and x.get("stock_code")}
    stats = {"total": 0, "added": 0, "updated": 0, "expired": 0, "trimmed": 0}

    today_dt = datetime.strptime(today_dash, "%Y-%m-%d").date()
    for code in list(by_code.keys()):
        seen = str(by_code[code].get("last_seen", today_dash))
        try:
            if (today_dt - datetime.strptime(seen, "%Y-%m-%d").date()).days > WATCHLIST_EXPIRE_DAYS:
                del by_code[code]
                stats["expired"] += 1
        except ValueError:
            pass

    for track_name in ("Track A", "Track B", "Track C"):
        for r in three_track.get(track_name, []):
            code = r["stock_code"]
            if code in by_code:
                by_code[code]["last_seen"] = today_dash
                by_code[code]["track"] = track_name
                stats["updated"] += 1
            else:
                by_code[code] = {
                    "stock_code": code,
                    "corp_name": r["corp_name"],
                    "track": track_name,
                    "rcept_no": r["rcept_no"],
                    "rcept_dt": r["rcept_dt"],
                    "last_seen": today_dash,
                }
                stats["added"] += 1

    ordered = sorted(by_code.values(), key=lambda x: str(x.get("last_seen", "")), reverse=True)
    if len(ordered) > MAX_WATCHLIST_SIZE:
        stats["trimmed"] = len(ordered) - MAX_WATCHLIST_SIZE
        ordered = ordered[:MAX_WATCHLIST_SIZE]

    stats["total"] = len(ordered)
    save_json(WATCHLIST_PATH, ordered)
    save_json(LATEST_CANDIDATES_PATH, {"updated_at": today_dash, "count": len(ordered), "items": ordered})
    return stats


# ---------------------------------------------------------------------------
# 기존 3-Track 브리핑 HTML (CLOSING 전용)
# ---------------------------------------------------------------------------
def build_track_section_html(title: str, bg_color: str, rows: list[dict], is_urgent: bool = False) -> str:
    if not rows:
        return (
            f"<h3 style='margin:20px 0 6px;padding:6px 10px;background:{bg_color};color:#fff;"
            f"border-radius:4px;font-size:14px'>{html.escape(title)} (0건)</h3>"
            f"<p style='font-size:12px;color:#666;margin:4px 0 12px'>금회 신규 포착 종목이 없습니다.</p>"
        )
    trs = []
    for r in rows:
        text_col = html.escape(str(r.get("desc", "") if is_urgent else f"{r.get('report_nm', '')} | {r.get('summary', '')}"))
        tag_col = html.escape(str(r.get("badge", "") if is_urgent else "기준점 통과"))
        code = html.escape(str(r.get("stock_code", "")))
        corp = html.escape(str(r.get("corp_name", "")))
        rcept_no = str(r.get("rcept_no", ""))
        rcept_dt = html.escape(str(r.get("rcept_dt", "-")))
        trs.append(
            f"<tr>"
            f"<td style='white-space:nowrap'><a href='{NAVER_ITEM_URL}{code}' style='color:#1d4ed8;font-weight:bold;text-decoration:none'>{corp}({code})</a></td>"
            f"<td style='white-space:nowrap;font-weight:bold'>{tag_col}</td>"
            f"<td><a href='{DART_VIEW_BASE}{rcept_no}' style='color:#111827'>{text_col}</a></td>"
            f"<td style='text-align:center;white-space:nowrap'>{rcept_dt}</td>"
            f"</tr>"
        )
    return (
        f"<h3 style='margin:20px 0 6px;padding:6px 10px;background:{bg_color};color:#fff;"
        f"border-radius:4px;font-size:14px'>{html.escape(title)} ({len(rows)}건)</h3>"
        f"<table border='1' cellspacing='0' cellpadding='6' style='border-collapse:collapse;font-size:12px;width:100%'>"
        f"<tr style='background:#f3f4f6'><th>종목</th><th>판단</th><th>공시 및 정량 지표</th><th>접수일</th></tr>"
        + "\n".join(trs)
        + "</table>"
    )


def build_html_report(
    rows: list[dict],
    three_track: dict[str, Any],
    mode_label: str,
    today_dash: str,
    window_note: str,
    wl_stats: dict[str, int],
) -> str:
    colors = {"BULLISH": "#15803d", "CONTEXT": "#7e22ce", "BEARISH": "#dc2626"}
    trs = []
    for r in rows:
        c = colors.get(r["category"], "#111827")
        price_str = f"{int(r['price']):,}" if r.get("price") else "-"
        pbr_str = f"{r['pbr']:.2f}" if r.get("pbr") is not None else "-"
        per_str = f"{r['per']:.1f}" if r.get("per") is not None else "-"
        dy_str = f"{r['div_yield']:.2f}%" if r.get("div_yield") is not None else "-"
        hold_badge = " <b>[WL]</b>" if r.get("is_holding") else ""
        trs.append(
            f"<tr>"
            f"<td><a href='{NAVER_ITEM_URL}{r['stock_code']}' style='color:#1d4ed8;font-weight:bold;text-decoration:none'>{html.escape(r['corp_name'])}({r['stock_code']})</a>{hold_badge}</td>"
            f"<td style='color:#7e22ce;font-weight:bold'>[{r['pattern_code']}] {html.escape(r['pattern_label'])}</td>"
            f"<td style='color:{c};font-weight:bold'>{html.escape(r['signal_dir'])}</td>"
            f"<td style='color:#1d4ed8;font-weight:bold;text-align:right'>{r['total_score']:.1f} / 30</td>"
            f"<td style='text-align:right'>{price_str}</td>"
            f"<td style='text-align:center'>{pbr_str} / {per_str} / {dy_str}</td>"
            f"<td style='text-align:center'>{r.get('rcept_dt', '-')}</td>"
            f"<td><a href='{DART_VIEW_BASE}{r['rcept_no']}' style='color:#111827'>{html.escape(r['report_nm'])}</a></td>"
            f"</tr>"
        )
    sig_table = "\n".join(trs) if trs else "<tr><td colspan='8'>포착된 시그널 공시가 없습니다.</td></tr>"

    sec_urgent = build_track_section_html("[긴급] 시장 전체 공개매수·상장폐지·포괄적교환·밸류업", "#b91c1c", three_track.get("urgent", []), is_urgent=True)
    sec_a = build_track_section_html("Track A: 오너 단독 상폐형", "#0f766e", three_track.get("Track A", []))
    sec_b = build_track_section_html("Track B: 컨소시엄 후보형", "#1d4ed8", three_track.get("Track B", []))
    sec_c = build_track_section_html("Track C: PEF 주도형", "#7e22ce", three_track.get("Track C", []))

    return f"""<!DOCTYPE html>
<html lang="ko"><head><meta charset="utf-8"><title>DART 3-Track 브리핑</title></head>
<body style="font-family:'Malgun Gothic',Arial,sans-serif;max-width:1040px;margin:0 auto;padding:16px;color:#111827;">
  <h2 style="margin:0 0 6px;color:#0f2747;border-bottom:2px solid #0f2747;padding-bottom:6px">
    [DART 3-Track] {html.escape(today_dash)} ({html.escape(mode_label)} 정기 브리핑)
  </h2>
  <p style="font-size:12px;color:#374151;margin:0 0 10px">
    {html.escape(window_note)}<br>
    Watchlist(data/watchlist.json): 총 {wl_stats['total']}종목 (신규 {wl_stats['added']}, 갱신 {wl_stats['updated']}, 만료 {wl_stats['expired']}, 상한제외 {wl_stats['trimmed']}) |
    3-Track 재무 평가: 신규 {three_track['evaluated_new']}종목 · 캐시 적중 {three_track['cache_hits']}종목 · 상한스킵 {three_track.get('skipped_cap', 0)}종목
  </p>
  {sec_urgent}
  {sec_a}
  {sec_b}
  {sec_c}
  <h3 style='margin:20px 0 6px;padding:6px 10px;background:#374151;color:#fff;border-radius:4px;font-size:14px'>
    P-01~P-08 공시 시그널 스캔 ({len(rows)}건)
  </h3>
  <table border='1' cellspacing='0' cellpadding='6' style='border-collapse:collapse;font-size:12px;width:100%'>
    <tr style='background:#f3f4f6'>
      <th>종목(네이버금융)</th><th>패턴</th><th>시그널</th><th>총점</th>
      <th>현재가</th><th>PBR/PER/배당</th><th>접수일</th><th>공시 원문 (DART)</th>
    </tr>
    {sig_table}
  </table>
</body></html>"""


# ---------------------------------------------------------------------------
# 네이버 SMTP 메일 발송
# ---------------------------------------------------------------------------
def send_email(subject: str, html_body: str) -> bool:
    if not NAVER_USER or not NAVER_PW:
        print("[WARN] NAVER_USER 또는 NAVER_PW 미설정 -> 메일 발송 생략", flush=True)
        return False

    msg = MIMEMultipart("alternative")
    msg["Subject"] = Header(subject, "utf-8")
    msg["From"] = NAVER_USER
    msg["To"] = TO_EMAIL
    msg.attach(MIMEText(html_body, "html", "utf-8"))

    try:
        with smtplib.SMTP_SSL("smtp.naver.com", 465, timeout=25) as server:
            server.login(NAVER_USER, NAVER_PW)
            server.sendmail(NAVER_USER, TO_EMAIL, msg.as_string())
        print(f"[INFO] 메일 발송 완료: {subject}", flush=True)
        return True
    except Exception as e:
        print(f"[ERROR] 메일 발송 실패({subject}): {type(e).__name__}: {e}", flush=True)
        return False


# ---------------------------------------------------------------------------
# 메인 실행
# ---------------------------------------------------------------------------
def main() -> None:
    t_main = time.time()
    parser = argparse.ArgumentParser()
    parser.add_argument("--mode", default="scheduled", choices=["scheduled", "realtime"])
    parser.add_argument("--slot", default="AUTO")
    parser.add_argument("--lookback-days", type=int, default=None)
    parser.add_argument("--force-reeval", action="store_true")
    parser.add_argument("--skip-alerted-dedup", action="store_true")
    args = parser.parse_args()

    mode = args.mode.strip().lower()
    run_slot = resolve_slot(args.slot)
    slot_label = SLOT_LABELS.get(run_slot, run_slot)
    now_kst = datetime.now(KST)
    now_date = now_kst.date()
    today_ymd = now_date.strftime("%Y%m%d")
    today_dash = now_date.strftime("%Y-%m-%d")

    force_reeval = args.force_reeval or (os.environ.get("FORCE_REEVAL", "").strip() == "1")
    skip_dedup = args.skip_alerted_dedup or (os.environ.get("SKIP_ALERTED_DEDUP", "").strip() == "1")
    env_lookback = os.environ.get("LOOKBACK_DAYS", "").strip()
    lookback_days = args.lookback_days if args.lookback_days is not None else (int(env_lookback) if env_lookback.isdigit() else None)
    is_manual_recheck = bool(force_reeval or skip_dedup or lookback_days is not None)

    print(
        f"[INFO] Running scanner | mode={mode} | slot={run_slot} ({slot_label}) | "
        f"date={today_dash} | force_reeval={force_reeval} | lookback={lookback_days}",
        flush=True,
    )

    criteria = load_json(CRITERIA_PATH, {})
    alerted_set = set(load_json(ALERTED_CACHE_PATH, []))
    wl_raw = load_json(WATCHLIST_PATH, [])
    watchlist_codes = {
        str(x.get("stock_code", "")) for x in (wl_raw if isinstance(wl_raw, list) else []) if isinstance(x, dict)
    }

    if mode == "realtime":
        disc_today, quota_hit = fetch_disclosures(today_ymd, today_ymd, max_pages=10)
        new_disc = disc_today if skip_dedup else [d for d in disc_today if str(d.get("rcept_no", "")) not in alerted_set]
        print(f"[INFO] realtime 당일={len(disc_today)}건 | 대상={len(new_disc)}건 | quota_hit={quota_hit}", flush=True)

        rows = build_signal_rows(new_disc, watchlist_codes, fetch_quotes=bool(new_disc))
        if not rows:
            print(f"[INFO] {today_dash} realtime 신규 포착 0건 -> 메일 미발송 종료", flush=True)
            return

        subject, body_html = build_precision_signal_email(
            rows=rows,
            three_track=None,
            slot_label=f"수시 {now_kst.strftime('%H:%M')} KST",
            today_dash=today_dash,
            prefix="[재검증] " if is_manual_recheck else "",
        )
        if send_email(subject, body_html):
            alerted_set.update(r["rcept_no"] for r in rows if r.get("rcept_no"))
            save_json(ALERTED_CACHE_PATH, sorted(alerted_set)[-3000:])
        return

    win = compute_query_windows(now_date, lookback_days=lookback_days)
    sig_bgn = win["sig_bgn"]
    track_bgn = win["track_bgn"]

    disclosures_win, quota_hit = fetch_disclosures(track_bgn, today_ymd, max_pages=60)
    today_cnt = sum(1 for d in disclosures_win if str(d.get("rcept_dt", "")) == today_ymd)
    sig_disc = [d for d in disclosures_win if str(d.get("rcept_dt", "")) >= sig_bgn]

    print(
        f"[INFO] scheduled 조회 완료 | mode={win['window_mode']} | "
        f"3-Track({track_bgn}~{today_ymd})={len(disclosures_win)}건 | "
        f"시그널({sig_bgn}~{today_ymd})={len(sig_disc)}건 | 당일={today_cnt}건 | quota_hit={quota_hit}",
        flush=True,
    )

    three_track = run_three_track_scan(disclosures_win, criteria, today_dash, force_reeval=force_reeval)
    wl_stats = update_watchlist(three_track, today_dash)
    print(f"[Watchlist 자동 갱신] {wl_stats}", flush=True)

    wl_updated = load_json(WATCHLIST_PATH, [])
    watchlist_codes = {
        str(x.get("stock_code", "")) for x in (wl_updated if isinstance(wl_updated, list) else []) if isinstance(x, dict)
    }

    rows = build_signal_rows(sig_disc, watchlist_codes, fetch_quotes=bool(sig_disc))

    prefix = "[재검증] " if is_manual_recheck else ""
    window_desc = (
        f"주간 전체({win['week_monday']}~{today_ymd})"
        if win["window_mode"] == "WEEKEND_FULL_WEEK"
        else f"3영업일 흐름({sig_bgn}~{today_ymd})"
    )

    # 1) 모든 정기 회차: 12/23 PDF 양식 [DART 시그널 포착] 메일 발송
    sig_subject, sig_html = build_precision_signal_email(
        rows=rows,
        three_track=three_track,
        slot_label=f"{slot_label} · {window_desc}",
        today_dash=today_dash,
        prefix=prefix,
    )
    send_email(sig_subject, sig_html)

    # 2) 장 마감(CLOSING) 때만 기존 [DART 3-Track] 브리핑 추가 발송
    if run_slot == "CLOSING":
        holiday_note = " (당일 공시 0건 · 휴장일/주말)" if today_cnt == 0 else ""
        window_note = (
            f"집계기준: {win['window_mode']} | 시그널 조회: {sig_bgn}~{today_ymd} | "
            f"3-Track 조회: {track_bgn}~{today_ymd} | 당일 공시: {today_cnt}건{holiday_note}"
        )
        track_cnt = (
            len(three_track["Track A"])
            + len(three_track["Track B"])
            + len(three_track["Track C"])
        )
        old_subject = (
            f"{prefix}[DART 3-Track {slot_label}] {today_dash} "
            f"시그널 {len(rows)}건 · 3-Track {track_cnt}건 · 긴급 {len(three_track['urgent'])}건"
        )
        old_html = build_html_report(rows, three_track, slot_label, today_dash, window_note, wl_stats)
        send_email(old_subject, old_html)

    alerted_set.update(r["rcept_no"] for r in rows if r.get("rcept_no"))
    save_json(ALERTED_CACHE_PATH, sorted(alerted_set)[-3000:])
    print(f"[DONE] 전체 소요시간: {time.time() - t_main:.1f}s", flush=True)


if __name__ == "__main__":
    main()
