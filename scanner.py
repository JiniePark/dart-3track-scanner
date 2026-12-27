import argparse
import html as html_lib
import json
import os
import re
import smtplib
import threading
import time
from concurrent.futures import ThreadPoolExecutor
from datetime import datetime, timedelta, timezone
from email.header import Header
from email.mime.multipart import MIMEMultipart
from email.mime.text import MIMEText

import pandas as pd
import requests
from requests.adapters import HTTPAdapter
from urllib3.util.retry import Retry

from prob_engine.watchlist_manager import load_watchlist, update_watchlist

# OpenDartReader 안전 임포트 (3-Track 정량 평가용)
try:
    from opendartreader import OpenDartReader
except ImportError:
    try:
        import OpenDartReader as _odr
        OpenDartReader = _odr if callable(_odr) else getattr(_odr, "OpenDartReader", None)
    except Exception:
        OpenDartReader = None

KST = timezone(timedelta(hours=9))
DART_API_BASE = "https://opendart.fss.or.kr/api"
DART_VIEW_BASE = "https://dart.fss.or.kr/dsaf001/main.do?rcpNo="
NAVER_ITEM_URL = "https://finance.naver.com/item/main.naver?code="
NAVER_M_BASE = "https://m.stock.naver.com/api/stock"

ALERT_STATE_PATH = "cache/alerted_rcept_nos.json"
LATEST_CANDIDATES_PATH = "cache/latest_candidates.json"
CORP_EVAL_CACHE_PATH = "cache/corp_eval_cache.json"
CRITERIA_PATH = "criteria.json"

DART_API_KEY = os.environ.get("DART_API_KEY", "").strip()
NAVER_USER = os.environ.get("NAVER_USER", "").strip()
NAVER_PW = os.environ.get("NAVER_PW", "").strip()
TO_EMAIL = os.environ.get("TO_EMAIL", "").strip() or NAVER_USER

ALERT_KEEP_DAYS = 7
EVAL_CACHE_TTL_DAYS = 14
EVAL_CACHE_PRUNE_DAYS = 60
MORNING_MAX_NEW_EVAL = 15

SLOT_CONFIG = {
    "MORNING": ("morning", "장전 08:05"),
    "AFTERNOON": ("afternoon", "오후 13:10"),
    "CLOSING": ("evening", "장후 19:00"),
}

DEFAULT_CRITERIA = {
    "daily_scan_days": 5,
    "max_corps_to_evaluate": 30,
    "require_positive_net_cash": True,
    "realtime_alert": {
        "min_actionable_score_30": 15.0,
        "exclude_spac_and_reit": True,
        "alert_bearish_for_all_market": True,
    },
    "hard_pass_tracks": {
        "track_a_owner_delist": {
            "min_major_share_pct": 50.0,
            "max_debt_ratio_pct": 70.0,
            "min_net_cash_eok": 1.0,
        },
        "track_b_consortium": {
            "min_major_share_pct": 27.0,
            "max_major_share_pct": 48.5,
            "min_external_fund_pct": 6.5,
            "max_debt_ratio_pct": 75.0,
            "min_net_cash_eok": 1.0,
        },
        "track_c_pef_driven": {
            "min_pef_share_pct": 12.0,
            "min_net_cash_eok": 1.0,
            "exclude_simple_filing": True,
            "exclude_financial_sectors": True,
            "pef_keywords": [
                "사모", "PEF", "인베스트", "파트너스", "캐피탈",
                "에쿼티", "유한회사", "유암코", "Fund", "펀드",
            ],
            "exclude_fund_names": [
                "삼성자산운용", "미래에셋자산운용", "KB자산운용",
                "한국투자신탁운용", "신한자산운용", "한화자산운용",
                "NH-Amundi", "키움투자자산운용", "교보악사자산운용",
            ],
        },
    },
}

NON_PEF_ENTITY_KEYWORDS = ("대부",)

# 시그널 정규표현식 패턴 마스터 (ㆍ/· 및 공백 양쪽 허용)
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
        "regex": re.compile(r"(단일판매\s*[ㆍ·]?\s*공급계약\s*체결|단일판매\s*공급계약)"),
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
        "note": "보유목적 '경영권 영향' 또는 PEF·기관 신규 5% 돌파 확인",
    },
    {
        "code": "P-06",
        "category": "BULLISH",
        "label": "밸류업·현금배당",
        "signal_dir": "상승",
        "horizon": "T+1 ~ 배당기준일",
        "regex": re.compile(r"(기업가치제고계획|현금\s*[ㆍ·]?\s*현물\s*배당결정|현금배당결정|배당기준일결정)"),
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
        "regex": re.compile(
            r"(자기주식처분결정|전환청구권행사|횡령\s*[ㆍ·]?\s*배임혐의발생|"
            r"영업정지|감사의견비적정|불성실공시법인지정|상장폐지)"
        ),
        "note": "희석 물량 및 재무·거래정지 리스크 즉시 점검",
    },
]

_DEBT_EXACT = frozenset({
    "단기차입금", "유동성장기차입금", "유동성장기부채",
    "유동성사채", "유동성전환사채", "유동성신주인수권부사채",
    "장기차입금", "사채", "전환사채", "신주인수권부사채", "교환사채",
})
_DEBT_EXCLUDE = (
    "할인발행차금", "할증발행차금", "전환권조정", "신주인수권조정",
    "현재가치할인", "이자", "리스", "상환", "증가", "감소", "합계", "총계",
)

_THREAD_LOCAL = threading.local()


def get_session() -> requests.Session:
    if not hasattr(_THREAD_LOCAL, "session"):
        s = requests.Session()
        s.headers.update({"User-Agent": "Mozilla/5.0"})
        retry = Retry(
            total=2,
            backoff_factor=0.3,
            status_forcelist=(429, 500, 502, 503, 504),
            allowed_methods=("GET",),
            raise_on_status=False,
        )
        adapter = HTTPAdapter(max_retries=retry, pool_connections=16, pool_maxsize=16)
        s.mount("https://", adapter)
        s.mount("http://", adapter)
        _THREAD_LOCAL.session = s
    return _THREAD_LOCAL.session


def ensure_parent_dir(path: str) -> None:
    parent = os.path.dirname(path)
    if parent:
        os.makedirs(parent, exist_ok=True)


def load_json_safe(filepath: str, default_data):
    if not os.path.exists(filepath):
        return default_data
    try:
        with open(filepath, "r", encoding="utf-8") as f:
            content = f.read().strip()
        return json.loads(content) if content else default_data
    except Exception as e:
        print(f"[WARN] {filepath} 읽기 예외 -> 기본값 사용: {e}")
        return default_data


def save_json_safe(filepath: str, data) -> None:
    ensure_parent_dir(filepath)
    tmp_path = f"{filepath}.tmp.{os.getpid()}"
    try:
        with open(tmp_path, "w", encoding="utf-8") as f:
            json.dump(data, f, ensure_ascii=False, indent=2)
            f.flush()
            os.fsync(f.fileno())
        os.replace(tmp_path, filepath)
    except Exception:
        if os.path.exists(tmp_path):
            try:
                os.remove(tmp_path)
            except OSError:
                pass
        raise


def esc(val) -> str:
    return html_lib.escape(str(val if val is not None else ""), quote=True)


def deep_merge(base: dict, override: dict) -> dict:
    merged = json.loads(json.dumps(base))
    for k, v in override.items():
        if isinstance(v, dict) and isinstance(merged.get(k), dict):
            merged[k] = deep_merge(merged[k], v)
        else:
            merged[k] = v
    return merged


def get_track_cfg(criteria: dict, track_key: str) -> dict:
    """criteria.json의 hard_pass_tracks.<track_key> 또는 구버전 최상위 키 호환 조회."""
    hp = criteria.get("hard_pass_tracks", {})
    if isinstance(hp, dict) and isinstance(hp.get(track_key), dict):
        return hp[track_key]
    if isinstance(criteria.get(track_key), dict):
        return criteria[track_key]
    return DEFAULT_CRITERIA["hard_pass_tracks"].get(track_key, {})


def safe_float(val) -> float | None:
    if val is None:
        return None
    s = (
        str(val)
        .replace(",", "")
        .replace("배", "")
        .replace("%", "")
        .replace("원", "")
        .replace("억", "")
        .strip()
    )
    if not s or s in ("-", "N/A", "nan", "None"):
        return None
    try:
        return float(s)
    except ValueError:
        return None


def to_num(v) -> float:
    val = safe_float(v)
    return val if val is not None else 0.0


def norm_acct_name(name) -> str:
    return re.sub(r"\s+", "", str(name or "")).strip()


def resolve_slot_info(raw_slot: str, now_kst: datetime) -> tuple[str, str, bool]:
    slot = (raw_slot or "AUTO").strip().upper()
    if slot in SLOT_CONFIG:
        session_key, label = SLOT_CONFIG[slot]
        return session_key, label, session_key == "morning"
    if now_kst.hour < 11:
        return SLOT_CONFIG["MORNING"][0], SLOT_CONFIG["MORNING"][1], True
    if now_kst.hour < 16:
        return SLOT_CONFIG["AFTERNOON"][0], SLOT_CONFIG["AFTERNOON"][1], False
    return SLOT_CONFIG["CLOSING"][0], SLOT_CONFIG["CLOSING"][1], False


def load_criteria() -> dict:
    raw = load_json_safe(CRITERIA_PATH, {})
    if not isinstance(raw, dict):
        return DEFAULT_CRITERIA
    return deep_merge(DEFAULT_CRITERIA, raw)


def is_excluded_corp_name(cname: str, criteria: dict) -> bool:
    rt_cfg = criteria.get("realtime_alert", {})
    if rt_cfg.get("exclude_spac_and_reit", True):
        return ("스팩" in cname) or ("리츠" in cname)
    return "스팩" in cname


def is_excluded_fund_name(fnm: str, excl_funds: tuple[str, ...]) -> bool:
    if any(ex in fnm for ex in excl_funds):
        return True
    if any(kw in fnm for kw in NON_PEF_ENTITY_KEYWORDS):
        return True
    return False


def get_watchlist_codes_safe() -> set[str]:
    try:
        items = load_watchlist() or []
    except Exception as e:
        print(f"[WARN] load_watchlist 예외: {e}")
        return set()
    if isinstance(items, dict):
        for k in ("watchlist", "items", "stocks"):
            if isinstance(items.get(k), list):
                items = items[k]
                break
        else:
            items = []
    codes = set()
    for x in items:
        if isinstance(x, dict):
            raw = str(x.get("stock_code") or x.get("code") or "").strip()
        else:
            raw = str(x).strip()
        if raw.isdigit():
            codes.add(raw.zfill(6))
    return codes


# ---------------------------------------------------------------------------
# 중복 알림 상태 (최근 7일 키 보존)
# ---------------------------------------------------------------------------
def load_alerted_state() -> dict[str, list[str]]:
    data = load_json_safe(ALERT_STATE_PATH, {})
    return data if isinstance(data, dict) else {}


def get_recent_alerted_set(state: dict[str, list[str]]) -> set[str]:
    seen = set()
    for vals in state.values():
        if isinstance(vals, list):
            seen.update(str(v).strip() for v in vals if v)
    return seen


def save_alerted_state(
    state: dict[str, list[str]],
    today_str: str,
    new_rcept_nos: set[str],
    now_kst: datetime,
) -> None:
    cutoff = (now_kst - timedelta(days=ALERT_KEEP_DAYS)).strftime("%Y%m%d")
    pruned: dict[str, list[str]] = {}
    for k, vals in state.items():
        if k >= cutoff and isinstance(vals, list):
            pruned[k] = sorted({str(v).strip() for v in vals if v})
    existing_today = set(pruned.get(today_str, []))
    pruned[today_str] = sorted(existing_today | {str(v).strip() for v in new_rcept_nos if v})
    save_json_safe(ALERT_STATE_PATH, pruned)


# ---------------------------------------------------------------------------
# OpenDART 전체 공시 수집 (단일 패스로 시그널 & 3-Track 공용)
# ---------------------------------------------------------------------------
def fetch_dart_list(bgn_de: str, end_de: str, max_pages: int = 40) -> tuple[list[dict], bool]:
    if not DART_API_KEY:
        print("[WARN] DART_API_KEY 미설정")
        return [], False
    rows: list[dict] = []
    quota_hit = False
    session = get_session()

    for page in range(1, max_pages + 1):
        try:
            resp = session.get(
                f"{DART_API_BASE}/list.json",
                params={
                    "crtfc_key": DART_API_KEY,
                    "bgn_de": bgn_de,
                    "end_de": end_de,
                    "page_no": page,
                    "page_count": 100,
                },
                timeout=15,
            )
            resp.raise_for_status()
            res = resp.json()
        except Exception as e:
            print(f"[WARN] OpenDART list.json page={page} 예외: {e}")
            break

        status = res.get("status")
        if status == "013":
            break
        if status == "020":
            print(f"[ERROR] OpenDART 일일 호출 한도 초과(020) - page={page}에서 중단")
            quota_hit = True
            break
        if status != "000":
            print(f"[WARN] OpenDART list.json status={status} msg={res.get('message')}")
            break

        items = res.get("list") or []
        if not items:
            break
        rows.extend(items)

        total_page = int(res.get("total_page") or 0)
        if (total_page and page >= total_page) or len(items) < 100:
            break
        if page == max_pages:
            print(f"[WARN] fetch_dart_list max_pages({max_pages}) 도달 (total_page={total_page})")
        time.sleep(0.08)

    return rows, quota_hit


# ---------------------------------------------------------------------------
# Engine 1: P-01 ~ P-08 시그널 스캔 & 네이버 정량 30점 채점
# ---------------------------------------------------------------------------
def fetch_kr_metrics(stock_code: str) -> dict:
    session = get_session()
    out = {"price": None, "chg_pct": None, "per": None, "pbr": None, "div_yield": None, "roe": None}
    try:
        r1 = session.get(f"{NAVER_M_BASE}/{stock_code}/basic", timeout=8)
        if r1.status_code == 200:
            d1 = r1.json()
            out["price"] = safe_float(d1.get("closePrice"))
            out["chg_pct"] = safe_float(d1.get("fluctuationsRatio"))
    except Exception:
        pass
    try:
        r2 = session.get(f"{NAVER_M_BASE}/{stock_code}/integration", timeout=8)
        if r2.status_code == 200:
            d2 = r2.json()
            for item in (d2.get("totalInfos") or []):
                k = item.get("code", "")
                if k == "per":
                    out["per"] = safe_float(item.get("value"))
                elif k == "pbr":
                    out["pbr"] = safe_float(item.get("value"))
                elif k == "dividendYieldRatio":
                    out["div_yield"] = safe_float(item.get("value"))
                elif k == "roe":
                    out["roe"] = safe_float(item.get("value"))
    except Exception:
        pass
    return out


def score_30pt(metrics: dict, signal_category: str) -> dict:
    if signal_category == "BEARISH":
        return {"value_pts": 0.0, "div_pts": 0.0, "growth_pts": 0.0, "total_score": 0.0}

    pbr = metrics.get("pbr")
    per = metrics.get("per")
    dy = metrics.get("div_yield")
    roe = metrics.get("roe")
    chg = metrics.get("chg_pct")

    pbr_pts = 0.0
    if pbr is not None and pbr > 0:
        pbr_pts = 5.0 if pbr <= 0.4 else (4.0 if pbr <= 0.7 else (3.0 if pbr <= 1.0 else (1.5 if pbr <= 1.5 else 0.5)))
    per_pts = 0.0
    if per is not None and per > 0:
        per_pts = 5.0 if per <= 7.0 else (4.0 if per <= 10.0 else (3.0 if per <= 15.0 else (1.5 if per <= 22.0 else 0.5)))
    val_pts = round(pbr_pts + per_pts, 1)

    div_pts = round(min(10.0, max(0.0, dy * 1.8)), 1) if (dy is not None and dy > 0) else 0.0

    roe_pts = round(min(7.0, max(0.0, roe * 0.45)), 1) if (roe is not None and roe > 0) else 0.0
    mom_pts = 3.0 if (chg is not None and chg > 2.0) else (2.0 if (chg is not None and chg >= 0) else 0.5)
    gro_pts = round(min(10.0, roe_pts + mom_pts), 1)

    total = round(min(30.0, val_pts + div_pts + gro_pts), 1)
    return {"value_pts": val_pts, "div_pts": div_pts, "growth_pts": gro_pts, "total_score": total}


def match_disclosures(
    disclosures: list[dict],
    signal_bgn_de: str,
    already_alerted: set[str],
    watchlist_codes: set[str],
    criteria: dict,
    realtime: bool,
) -> tuple[list[dict], set[str]]:
    tc_cfg = get_track_cfg(criteria, "track_c_pef_driven")
    exclude_simple = tc_cfg.get("exclude_simple_filing", True)
    exclude_funds = tuple(tc_cfg.get("exclude_fund_names", DEFAULT_CRITERIA["hard_pass_tracks"]["track_c_pef_driven"]["exclude_fund_names"]))
    alert_bearish_all = bool(criteria.get("realtime_alert", {}).get("alert_bearish_for_all_market", False))

    updated_alerted: set[str] = set()
    dedup_map: dict[tuple[str, str], dict] = {}

    for d in disclosures:
        rdt = str(d.get("rcept_dt") or "").strip()
        if rdt and rdt < signal_bgn_de:
            continue

        rno = str(d.get("rcept_no") or "").strip()
        raw_sc = str(d.get("stock_code") or "").strip()
        cname = str(d.get("corp_name") or "").strip()
        rnm = re.sub(r"\s+", " ", str(d.get("report_nm") or "")).strip()
        flr_nm = str(d.get("flr_nm") or "").strip()

        if not raw_sc.isdigit() or len(raw_sc) != 6 or raw_sc == "000000" or is_excluded_corp_name(cname, criteria) or not rno:
            continue
        sc = raw_sc.zfill(6)

        if realtime and rno in already_alerted:
            continue

        matched_pat = None
        for pat in SIGNAL_PATTERNS:
            if pat["regex"].search(rnm):
                matched_pat = pat
                break
        if not matched_pat:
            continue

        if matched_pat["code"] == "P-05" and "대량보유" in rnm:
            if exclude_simple and "약식" in rnm:
                continue
            if is_excluded_fund_name(flr_nm, exclude_funds):
                continue

        is_holding = sc in watchlist_codes
        if matched_pat["category"] == "BEARISH" and not is_holding and not (realtime and alert_bearish_all):
            continue

        key = (sc, matched_pat["code"])
        prev = dedup_map.get(key)
        if prev is None or rno > prev["rcept_no"]:
            dedup_map[key] = {
                "stock_code": sc,
                "corp_name": cname,
                "report_nm": rnm,
                "flr_nm": flr_nm,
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

    cat_rank = {"BEARISH": 2, "BULLISH": 1, "CONTEXT": 0}
    enriched.sort(key=lambda x: (cat_rank.get(x["category"], 0), x["total_score"]), reverse=True)
    return enriched


# ---------------------------------------------------------------------------
# Engine 2: 3-Track 정량 지배구조 스캔 (scheduled 전용 + 캐싱)
# ---------------------------------------------------------------------------
def build_period_candidates(now_kst: datetime) -> list[tuple[int, str]]:
    """현재 월 기준으로 제출 가능성이 높은 정기보고서 후보만 우선 반환."""
    y = now_kst.year
    m = now_kst.month
    if m >= 11:
        return [(y, "11014"), (y, "11012"), (y, "11013"), (y - 1, "11011")]
    if m >= 8:
        return [(y, "11012"), (y, "11013"), (y - 1, "11011"), (y - 1, "11014")]
    if m >= 5:
        return [(y, "11013"), (y - 1, "11011"), (y - 1, "11014")]
    if m >= 3:
        return [(y - 1, "11011"), (y - 1, "11014"), (y - 1, "11012")]
    return [(y - 1, "11014"), (y - 1, "11012"), (y - 2, "11011")]


def classify_urgent_action(report_nm: str, flr_nm: str) -> tuple[str, str]:
    clean_rnm = re.sub(r"\s+", " ", report_nm).strip()
    if "공개매수" in clean_rnm:
        return "긴급 투자검토", f"{clean_rnm} (공개매수자: {flr_nm})"
    if "포괄적교환" in clean_rnm or "합병" in clean_rnm:
        return "조건 정밀검토", f"{clean_rnm} (제출: {flr_nm})"
    if "상장폐지" in clean_rnm or "불성실공시" in clean_rnm or "매매거래정지" in clean_rnm:
        if "자진" in clean_rnm:
            return "긴급 투자검토", f"{clean_rnm} (자진상폐 트랙)"
        return "철회·주의", f"{clean_rnm} (시장조치·부실리스크: {flr_nm})"
    if "기업가치제고" in clean_rnm:
        return "보류·검증", f"{clean_rnm} (소각·배당 구체성 확인)"
    return "공시 확인필요", f"{clean_rnm} ({flr_nm})"


def get_major_shareholder_pct(dart_client, code: str, periods: list[tuple[int, str]]) -> tuple[float, str]:
    for yr, r_code in periods:
        try:
            hyslr = dart_client.report(code, "최대주주", yr, reprt_code=r_code)
        except Exception as e:
            if "020" in str(e):
                raise
            continue
        if hyslr is None or not isinstance(hyslr, pd.DataFrame) or hyslr.empty:
            continue
        if "trmend_posesn_stock_qota_rt" not in hyslr.columns:
            continue

        df = hyslr
        if "stock_knd" in df.columns:
            common_df = df[df["stock_knd"].astype(str).str.contains("보통", na=False)]
            if not common_df.empty:
                df = common_df

        for col in ("nm", "relate", "stock_knd"):
            if col in df.columns:
                tot = df[df[col].astype(str).str.strip().isin(["계", "합계", "총계"])]
                if not tot.empty:
                    vals = [to_num(x) for x in tot["trmend_posesn_stock_qota_rt"]]
                    val = max(vals) if vals else 0.0
                    if 0 < val <= 100.0:
                        return round(val, 2), f"{yr}_{r_code}"

        if "nm" in df.columns:
            indiv = df[~df["nm"].astype(str).str.contains("계|합계|총계", na=False)]
        else:
            indiv = df
        val_sum = round(sum(to_num(x) for x in indiv["trmend_posesn_stock_qota_rt"]), 2)
        if 0 < val_sum <= 100.0:
            return val_sum, f"{yr}_{r_code}"
    return 0.0, ""


def extract_bs_metrics(dart_client, code: str, periods: list[tuple[int, str]]) -> tuple[float, float, str]:
    for yr, r_code in periods:
        for div in ("CFS", "OFS"):
            try:
                fs = dart_client.finstate_all(code, yr, reprt_code=r_code, fs_div=div)
            except Exception as e:
                if "020" in str(e):
                    raise
                continue
            if fs is None or not isinstance(fs, pd.DataFrame) or fs.empty or "account_nm" not in fs.columns:
                continue

            bs = fs[fs["sj_div"] == "BS"] if "sj_div" in fs.columns else fs
            if bs.empty or "thstrm_amount" not in bs.columns:
                continue

            acct_map: dict[str, float] = {}
            for raw_nm, raw_amt in zip(bs["account_nm"], bs["thstrm_amount"]):
                nm = norm_acct_name(raw_nm)
                if nm and nm not in acct_map:
                    acct_map[nm] = to_num(raw_amt)

            total_debt = acct_map.get("부채총계", 0.0)
            equity = (
                acct_map.get("지배기업의소유주에게귀속되는자본")
                or acct_map.get("지배기업소유주지분")
                or acct_map.get("자본총계", 0.0)
            )
            if equity <= 0:
                continue

            cash = acct_map.get("현금및현금성자산", 0.0)
            st_fin = acct_map.get("단기금융상품", 0.0) or acct_map.get("단기금융자산", 0.0)
            total_cash = cash + st_fin

            has_curr_lt_detail = ("유동성장기차입금" in acct_map) or ("유동성사채" in acct_map)
            interest_debt = 0.0
            for nm, amt in acct_map.items():
                if amt <= 0 or any(ex in nm for ex in _DEBT_EXCLUDE):
                    continue
                if nm == "유동성장기부채" and has_curr_lt_detail:
                    continue
                if nm in _DEBT_EXACT:
                    interest_debt += amt

            debt_ratio = round((total_debt / equity) * 100, 1)
            net_cash_eok = round((total_cash - interest_debt) / 100_000_000, 0)
            return debt_ratio, net_cash_eok, f"{yr}_{r_code}_{div}"

    return 999.0, 0.0, ""


def extract_fund_pct(dart_client, code: str, criteria: dict) -> tuple[float, list[str]]:
    tc = get_track_cfg(criteria, "track_c_pef_driven")
    pef_kw = tuple(tc.get("pef_keywords", DEFAULT_CRITERIA["hard_pass_tracks"]["track_c_pef_driven"]["pef_keywords"]))
    excl = tuple(tc.get("exclude_fund_names", DEFAULT_CRITERIA["hard_pass_tracks"]["track_c_pef_driven"]["exclude_fund_names"]))
    fund_rt = 0.0
    fund_names: list[str] = []
    try:
        m5 = dart_client.major_shareholders(code)
    except Exception as e:
        if "020" in str(e):
            raise
        return 0.0, []
    if m5 is None or not isinstance(m5, pd.DataFrame) or m5.empty:
        return 0.0, []
    if "repror" not in m5.columns or "stkrt" not in m5.columns:
        return 0.0, []

    latest_m5 = m5.drop_duplicates(subset=["repror"], keep="last")
    for raw_fnm, raw_rt in zip(latest_m5["repror"], latest_m5["stkrt"]):
        fnm = str(raw_fnm or "").strip()
        rt = to_num(raw_rt)
        if is_excluded_fund_name(fnm, excl):
            continue
        if rt >= 5.0 and any(k in fnm for k in pef_kw):
            fund_rt += rt
            fund_names.append(f"{fnm}({rt:.1f}%)")
    return round(fund_rt, 2), fund_names


def decide_track(
    major_rt: float,
    fund_rt: float,
    debt_ratio: float,
    net_cash_eok: float,
    equity_ok: bool,
    criteria: dict,
) -> str | None:
    ta = get_track_cfg(criteria, "track_a_owner_delist")
    tb = get_track_cfg(criteria, "track_b_consortium")
    tc = get_track_cfg(criteria, "track_c_pef_driven")
    req_pos_cash = bool(criteria.get("require_positive_net_cash", True))

    def _cash_ok(cfg: dict) -> bool:
        min_nc = float(cfg.get("min_net_cash_eok", 1.0 if req_pos_cash else -1e12))
        if req_pos_cash and min_nc <= 0:
            min_nc = 1.0
        return net_cash_eok >= min_nc

    if (
        fund_rt >= float(tc.get("min_pef_share_pct", 12.0))
        and (major_rt < 25.0 or fund_rt >= 25.0)
        and equity_ok
        and _cash_ok(tc)
    ):
        return "Track C"

    if (
        float(tb.get("min_major_share_pct", 27.0)) <= major_rt <= float(tb.get("max_major_share_pct", 48.5))
        and fund_rt >= float(tb.get("min_external_fund_pct", 6.5))
        and debt_ratio <= float(tb.get("max_debt_ratio_pct", 75.0))
        and equity_ok
        and _cash_ok(tb)
    ):
        return "Track B"

    if (
        major_rt >= float(ta.get("min_major_share_pct", 50.0))
        and debt_ratio <= float(ta.get("max_debt_ratio_pct", 70.0))
        and equity_ok
        and _cash_ok(ta)
    ):
        return "Track A"

    return None


def is_cache_fresh(date_str: str, today_dash: str, ttl_days: int = EVAL_CACHE_TTL_DAYS) -> bool:
    if not date_str:
        return False
    try:
        dt = datetime.strptime(date_str, "%Y-%m-%d").date()
        cur = datetime.strptime(today_dash, "%Y-%m-%d").date()
        return (cur - dt).days < ttl_days
    except ValueError:
        return False


def prune_eval_cache(eval_cache: dict, today_dash: str) -> dict:
    pruned = {}
    for code, entry in eval_cache.items():
        if not isinstance(entry, dict):
            continue
        ref_date = entry.get("bs_evaluated_at") or entry.get("evaluated_at") or ""
        if is_cache_fresh(ref_date, today_dash, ttl_days=EVAL_CACHE_PRUNE_DAYS):
            pruned[code] = entry
    return pruned


def run_three_track_scan(
    disclosures: list[dict],
    criteria: dict,
    now_kst: datetime,
    is_morning: bool,
) -> dict:
    results = {"urgent": [], "Track A": [], "Track B": [], "Track C": [], "evaluated_new": 0, "cache_hits": 0}
    if not DART_API_KEY or OpenDartReader is None:
        print("[WARN] OpenDartReader 또는 DART_API_KEY 미사용 -> 3-Track 정량 평가 생략")
        return results

    dart_client = OpenDartReader(DART_API_KEY)
    raw_cache = load_json_safe(CORP_EVAL_CACHE_PATH, {})
    today_dash = now_kst.strftime("%Y-%m-%d")
    eval_cache = prune_eval_cache(raw_cache if isinstance(raw_cache, dict) else {}, today_dash)

    periods = build_period_candidates(now_kst)
    tc = get_track_cfg(criteria, "track_c_pef_driven")
    excl_funds = tuple(tc.get("exclude_fund_names", DEFAULT_CRITERIA["hard_pass_tracks"]["track_c_pef_driven"]["exclude_fund_names"]))
    excl_simple = tc.get("exclude_simple_filing", True)
    max_new_eval = MORNING_MAX_NEW_EVAL if is_morning else int(criteria.get("max_corps_to_evaluate", 30))

    seen_urgent_corp: set[str] = set()
    seen_track_corp: dict[str, set[str]] = {"Track A": set(), "Track B": set(), "Track C": set()}
    refreshed_m5_codes: set[str] = set()
    quota_hit = False

    for d in disclosures:
        raw_sc = str(d.get("stock_code") or "").strip()
        if not raw_sc.isdigit() or len(raw_sc) != 6 or raw_sc == "000000":
            continue
        code = raw_sc.zfill(6)
        cname = str(d.get("corp_name") or "").strip()
        rnm = re.sub(r"\s+", " ", str(d.get("report_nm") or "")).strip()
        flr_nm = str(d.get("flr_nm") or "-").strip()
        rcp = str(d.get("rcept_no") or "").strip()
        rdt = str(d.get("rcept_dt") or "").strip()
        if not rcp or is_excluded_corp_name(cname, criteria):
            continue

        if any(k in rnm for k in ("공개매수", "상장폐지", "포괄적교환", "기업가치제고")):
            badge, desc = classify_urgent_action(rnm, flr_nm)
            urgent_key = f"{code}:{badge}"
            if urgent_key not in seen_urgent_corp:
                seen_urgent_corp.add(urgent_key)
                results["urgent"].append({
                    "stock_code": code,
                    "corp_name": cname,
                    "badge": badge,
                    "desc": desc,
                    "rcept_dt": rdt,
                    "rcept_no": rcp,
                })

        if not any(k in rnm for k in ("대량보유", "자기주식", "소유상황", "기업가치제고")):
            continue
        if excl_simple and ("대량보유" in rnm) and ("약식" in rnm):
            continue
        if ("대량보유" in rnm) and is_excluded_fund_name(flr_nm, excl_funds):
            continue

        cached = eval_cache.get(code)
        bs_date = (cached.get("bs_evaluated_at") or cached.get("evaluated_at") or "") if isinstance(cached, dict) else ""
        has_fresh_bs = isinstance(cached, dict) and is_cache_fresh(bs_date, today_dash)
        force_m5_refresh = ("대량보유" in rnm) and (code not in refreshed_m5_codes)

        metric = None
        if has_fresh_bs and not force_m5_refresh:
            metric = cached
            results["cache_hits"] += 1
        elif not quota_hit and (results["evaluated_new"] < max_new_eval or has_fresh_bs):
            try:
                if has_fresh_bs:
                    major_rt = to_num(cached.get("major_rt"))
                    debt_ratio = to_num(cached.get("debt_ratio", 999.0))
                    net_cash_eok = to_num(cached.get("net_cash_eok", 0.0))
                    equity_ok = bool(cached.get("equity_ok", False))
                    fs_tag = cached.get("fs_tag", "")
                    new_bs_date = bs_date
                    results["cache_hits"] += 1
                else:
                    major_rt, _ = get_major_shareholder_pct(dart_client, code, periods)
                    debt_ratio, net_cash_eok, fs_tag = extract_bs_metrics(dart_client, code, periods)
                    equity_ok = bool(fs_tag)
                    new_bs_date = today_dash
                    results["evaluated_new"] += 1

                fund_rt, fund_names = extract_fund_pct(dart_client, code, criteria)
                refreshed_m5_codes.add(code)

                metric = {
                    "evaluated_at": today_dash,
                    "bs_evaluated_at": new_bs_date,
                    "major_rt": major_rt,
                    "fund_rt": fund_rt,
                    "fund_names": fund_names,
                    "debt_ratio": debt_ratio,
                    "net_cash_eok": net_cash_eok,
                    "equity_ok": equity_ok,
                    "fs_tag": fs_tag,
                }
                eval_cache[code] = metric
                time.sleep(0.12)
            except Exception as e:
                if "020" in str(e):
                    print("[ERROR] OpenDART 020 한도 초과로 3-Track 추가 평가 중단")
                    quota_hit = True
                else:
                    print(f"[WARN] 3-Track 평가 예외({code}): {e}")
                continue
        else:
            continue

        matched_track = decide_track(
            to_num(metric.get("major_rt")),
            to_num(metric.get("fund_rt")),
            to_num(metric.get("debt_ratio", 999.0)),
            to_num(metric.get("net_cash_eok", 0.0)),
            bool(metric.get("equity_ok", False)),
            criteria,
        )

        if matched_track and code not in seen_track_corp[matched_track]:
            seen_track_corp[matched_track].add(code)
            fnames = metric.get("fund_names") or []
            summary = (
                f"최대주주 {to_num(metric.get('major_rt')):.1f}% · "
                f"PEF/펀드 {to_num(metric.get('fund_rt')):.1f}% · "
                f"부채비율 {to_num(metric.get('debt_ratio', 999.0)):.1f}% · "
                f"순현금 {int(to_num(metric.get('net_cash_eok'))):,}억"
            )
            if fnames:
                summary += f" [{', '.join(fnames)}]"
            results[matched_track].append({
                "stock_code": code,
                "corp_name": cname,
                "report_nm": rnm,
                "summary": summary,
                "rcept_dt": rdt,
                "rcept_no": rcp,
            })

    save_json_safe(CORP_EVAL_CACHE_PATH, eval_cache)
    return results


# ---------------------------------------------------------------------------
# HTML 리포트 & 메일 발송
# ---------------------------------------------------------------------------
def build_track_section_html(title: str, bg_color: str, rows: list[dict], is_urgent: bool = False) -> str:
    safe_title = esc(title)
    if not rows:
        return (
            f"<h3 style='margin:20px 0 6px;padding:6px 10px;background:{bg_color};color:#fff;"
            f"border-radius:4px;font-size:14px'>{safe_title} (0건)</h3>"
            f"<p style='font-size:12px;color:#666;margin:4px 0 12px'>금회 신규 포착 종목이 없습니다.</p>"
        )
    trs = []
    for r in rows:
        text_col = esc(r["desc"] if is_urgent else f"{r['report_nm']} | {r['summary']}")
        tag_col = esc(r["badge"] if is_urgent else "기준점 통과")
        sc = esc(r["stock_code"])
        rcp = esc(r["rcept_no"])
        trs.append(
            f"<tr>"
            f"<td style='white-space:nowrap'><a href='{NAVER_ITEM_URL}{sc}' style='color:#1d4ed8;font-weight:bold;text-decoration:none'>{esc(r['corp_name'])}({sc})</a></td>"
            f"<td style='white-space:nowrap;font-weight:bold'>{tag_col}</td>"
            f"<td><a href='{DART_VIEW_BASE}{rcp}' style='color:#111827'>{text_col}</a></td>"
            f"<td style='text-align:center;white-space:nowrap'>{esc(r['rcept_dt'])}</td>"
            f"</tr>"
        )
    return (
        f"<h3 style='margin:20px 0 6px;padding:6px 10px;background:{bg_color};color:#fff;"
        f"border-radius:4px;font-size:14px'>{safe_title} ({len(rows)}건)</h3>"
        f"<table border='1' cellspacing='0' cellpadding='6' style='border-collapse:collapse;font-size:12px;width:100%'>"
        f"<tr style='background:#f3f4f6'><th>종목</th><th>판단</th><th>공시 및 정량 지표</th><th>접수일</th></tr>"
        + "\n".join(trs)
        + "</table>"
    )


def build_html_report(
    rows: list[dict],
    three_track: dict | None,
    mode_label: str,
    today_dash: str,
    window_note: str,
    wl_stats: dict,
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
        sc = esc(r["stock_code"])
        rcp = esc(r["rcept_no"])
        trs.append(
            f"<tr>"
            f"<td><a href='{NAVER_ITEM_URL}{sc}' style='color:#1d4ed8;font-weight:bold;text-decoration:none'>{esc(r['corp_name'])}({sc})</a>{hold_badge}</td>"
            f"<td style='color:#7e22ce;font-weight:bold'>[{esc(r['pattern_code'])}] {esc(r['pattern_label'])}</td>"
            f"<td style='color:{c};font-weight:bold'>{esc(r['signal_dir'])}</td>"
            f"<td style='color:#1d4ed8;font-weight:bold;text-align:right'>{r['total_score']:.1f} / 30</td>"
            f"<td style='text-align:right'>{price_str}</td>"
            f"<td style='text-align:center'>{pbr_str} / {per_str} / {dy_str}</td>"
            f"<td style='text-align:center'>{esc(r.get('rcept_dt', '-'))}</td>"
            f"<td><a href='{DART_VIEW_BASE}{rcp}' style='color:#111827'>{esc(r['report_nm'])}</a></td>"
            f"</tr>"
        )
    sig_table = "\n".join(trs) if trs else "<tr><td colspan='8'>포착된 시그널 공시가 없습니다.</td></tr>"

    track_html = ""
    if three_track is not None:
        track_html = (
            f"<p style='font-size:12px;color:#4b5563;margin-top:16px'>"
            f"3-Track 재무 평가: 신규 <b>{three_track.get('evaluated_new', 0)}</b>종목 · 캐시 적중 <b>{three_track.get('cache_hits', 0)}</b>종목"
            f"</p>"
            + build_track_section_html("[긴급] 시장 전체 공개매수·상장폐지·포괄적교환·밸류업", "#d93025", three_track.get("urgent", []), is_urgent=True)
            + build_track_section_html("Track A: 오너 단독 상폐형", "#1a73e8", three_track.get("Track A", []))
            + build_track_section_html("Track B: 컨소시엄 후보형", "#00897b", three_track.get("Track B", []))
            + build_track_section_html("Track C: PEF 주도형", "#5e35b1", three_track.get("Track C", []))
        )

    return f"""
    <html><body style="font-family:'Malgun Gothic',Arial,sans-serif;color:#111827;max-width:1040px">
      <h2 style="color:#0f2747;border-bottom:2px solid #0f2747;padding-bottom:6px">[DART 시그널 포착] {esc(today_dash)} ({esc(mode_label)})</h2>
      <p style="font-size:13px">{window_note}</p>
      <p style="font-size:13px">
        시그널 포착 <b>{len(rows)}건</b> |
        Watchlist(data/watchlist.json): 총 <b>{wl_stats.get('total', 0)}</b>종목
        (신규 {wl_stats.get('added', 0)}, 갱신 {wl_stats.get('updated', 0)}, 만료 {wl_stats.get('expired', 0)},
        상한제외 {wl_stats.get('trimmed', 0)}, 기준미달 {wl_stats.get('skipped', 0)})
      </p>
      {track_html}
      <h3 style="margin:22px 0 6px;padding:6px 10px;background:#1e3a8a;color:#fff;border-radius:4px;font-size:14px">P-01~P-08 공시 시그널 스캔 ({len(rows)}건)</h3>
      <table border="1" cellspacing="0" cellpadding="6" style="border-collapse:collapse;font-size:12px;width:100%">
        <tr style="background:#f3f4f6">
          <th>종목 (네이버금융)</th><th>패턴</th><th>시그널</th><th>총점</th><th>현재가</th><th>PBR / PER / 배당</th><th>접수일</th><th>공시 원문 (DART)</th>
        </tr>
        {sig_table}
      </table>
    </body></html>
    """


def send_email(subject: str, html_body: str) -> bool:
    if not (NAVER_USER and NAVER_PW and TO_EMAIL):
        print("[WARN] 메일 환경변수 미설정으로 발송 생략")
        return False
    msg = MIMEMultipart("alternative")
    msg["Subject"] = Header(subject, "utf-8")
    msg["From"] = NAVER_USER
    msg["To"] = TO_EMAIL
    msg.attach(MIMEText(html_body, "html", "utf-8"))
    with smtplib.SMTP_SSL("smtp.naver.com", 465, timeout=20) as smtp:
        smtp.login(NAVER_USER, NAVER_PW)
        smtp.sendmail(NAVER_USER, [TO_EMAIL], msg.as_string())
    print(f"[INFO] 메일 발송 완료: {subject}")
    return True


def main():
    parser = argparse.ArgumentParser()
    parser.add_argument("--mode", choices=["realtime", "scheduled"], default="scheduled")
    parser.add_argument("--slot", choices=["AUTO", "MORNING", "AFTERNOON", "CLOSING"], default="AUTO")
    args = parser.parse_args()

    now_kst = datetime.now(KST)
    today_str = now_kst.strftime("%Y%m%d")
    today_dash = now_kst.strftime("%Y-%m-%d")
    is_realtime = args.mode == "realtime"
    session_key, slot_label, is_morning = resolve_slot_info(args.slot, now_kst)

    criteria = load_criteria()
    watchlist_codes = get_watchlist_codes_safe()
    alert_state = load_alerted_state()
    already_alerted = get_recent_alerted_set(alert_state)

    if is_realtime:
        fetch_bgn_str = today_str
        signal_bgn_str = today_str
    else:
        track_days = int(criteria.get("daily_scan_days", 5))
        fetch_bgn_str = (now_kst - timedelta(days=track_days)).strftime("%Y%m%d")
        sig_days = 3 if now_kst.weekday() == 0 else 2
        signal_bgn_str = (now_kst - timedelta(days=sig_days)).strftime("%Y%m%d")

    raw_list, quota_hit = fetch_dart_list(fetch_bgn_str, today_str, max_pages=40)
    today_raw_cnt = sum(1 for d in raw_list if str(d.get("rcept_dt") or "") == today_str)
    print(f"[INFO] OpenDART 조회({fetch_bgn_str}~{today_str}) 총 {len(raw_list)}건 | 당일 {today_raw_cnt}건 | slot={slot_label} | quota_hit={quota_hit}")

    hits, new_rcept_nos = match_disclosures(
        raw_list,
        signal_bgn_de=signal_bgn_str,
        already_alerted=already_alerted,
        watchlist_codes=watchlist_codes,
        criteria=criteria,
        realtime=is_realtime,
    )

    if is_realtime and not hits:
        print(f"[INFO] {today_dash} realtime 신규 포착 0건 -> 메일 미발송 종료")
        return

    all_scored_rows = enrich_and_score(hits)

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
        if row.get("category") == "BULLISH"
    ]
    wl_stats = update_watchlist(wl_candidates) or {}
    print(f"[Watchlist 자동 갱신] {wl_stats}")

    three_track = None
    if not is_realtime:
        three_track = run_three_track_scan(raw_list, criteria, now_kst, is_morning=is_morning)
        track_cnt = (
            len(three_track.get("Track A", []))
            + len(three_track.get("Track B", []))
            + len(three_track.get("Track C", []))
        )
        save_json_safe(
            LATEST_CANDIDATES_PATH,
            {
                "updated_at": now_kst.strftime("%Y-%m-%d %H:%M:%S"),
                "mode": args.mode,
                "session": session_key,
                "slot_label": slot_label,
                "scan_window": {"fetch_bgn": fetch_bgn_str, "signal_bgn": signal_bgn_str, "end": today_str},
                "today_raw_count": today_raw_cnt,
                "counts": {
                    "signals": len(all_scored_rows),
                    "urgent": len(three_track.get("urgent", [])),
                    "track_a": len(three_track.get("Track A", [])),
                    "track_b": len(three_track.get("Track B", [])),
                    "track_c": len(three_track.get("Track C", [])),
                    "track_total": track_cnt,
                },
                "signals": all_scored_rows,
                "three_track": three_track,
            },
        )

    if is_realtime:
        mode_label = "실시간 수시"
        subject = f"[DART 시그널 포착] {today_dash} 실시간 신규 {len(all_scored_rows)}건"
        window_note = f"조회기간: <b>{today_str}</b> (당일 공시 {today_raw_cnt}건)"
    else:
        mode_label = f"{slot_label} 정기 브리핑"
        track_cnt = (
            len(three_track.get("Track A", []))
            + len(three_track.get("Track B", []))
            + len(three_track.get("Track C", []))
        )
        urgent_cnt = len(three_track.get("urgent", []))
        subject = f"[DART 시그널 포착] {today_dash} {slot_label} · 시그널 {len(all_scored_rows)}건 · 3-Track {track_cnt}건 · 긴급 {urgent_cnt}건"
        holiday_tag = " (당일 공시 0건 · 휴장일 가능)" if today_raw_cnt == 0 else ""
        window_note = (
            f"시그널 조회: <b>{signal_bgn_str}~{today_str}</b> | "
            f"3-Track 조회: <b>{fetch_bgn_str}~{today_str}</b> | "
            f"당일 공시: <b>{today_raw_cnt}건</b>{holiday_tag}"
        )

    html = build_html_report(all_scored_rows, three_track, mode_label, today_dash, window_note, wl_stats)
    sent = send_email(subject, html)
    if sent or not (NAVER_USER and NAVER_PW and TO_EMAIL):
        save_alerted_state(alert_state, today_str, new_rcept_nos, now_kst)


if __name__ == "__main__":
    main()
