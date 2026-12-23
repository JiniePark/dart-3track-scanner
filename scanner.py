import os
import re
import json
import time
import html
import math
import argparse
import smtplib
import requests
from concurrent.futures import ThreadPoolExecutor
from datetime import datetime, timedelta, timezone
from email.header import Header
from email.mime.multipart import MIMEMultipart
from email.mime.text import MIMEText
import pandas as pd

try:
    from opendartreader import OpenDartReader
except ImportError:
    import OpenDartReader as _odr
    OpenDartReader = _odr if callable(_odr) else getattr(_odr, "OpenDartReader")

KST = timezone(timedelta(hours=9))
DART_API_KEY = os.environ["DART_API_KEY"].strip()
NAVER_USER = os.environ["NAVER_USER"].strip()
NAVER_PW = os.environ["NAVER_PW"].strip()
TO_EMAIL = os.environ.get("TO_EMAIL", NAVER_USER).strip()

ALERT_STATE_PATH = "cache/alerted_rcept_nos.json"
HISTORY_30D_PATH = "cache/signal_history_30d.json"
LATEST_CANDIDATES_PATH = "cache/latest_candidates.json"
dart = OpenDartReader(DART_API_KEY)

# ==============================================================================
# 5색 한정 팔레트 (빨강 · 파랑 · 검정 · 초록 · 보라) + 보유종목 음영
# ==============================================================================
C_BLUE   = "#1d4ed8"  # 종목 링크, 핵심 수치, 총점
C_GREEN  = "#15803d"  # 강한 상승, 호재 시그널, 최우선 등급
C_RED    = "#dc2626"  # 하락/희석 경계, 악재 경보, 저득점 경고
C_PURPLE = "#7e22ce"  # 패턴 번호([P-xx]), 유효기간, 구루/저자 평가
C_BLACK  = "#111827"  # 일반 본문

BG_HELD_BEARISH = "#fee2e2"  # 보유/관심종목 하락 시그널 진한 빨강 음영
BG_MKT_BEARISH  = "#fef2f2"  # 시장 일반 하락 시그널 연한 빨강 음영
BG_SYNERGY_ROW  = "#f0fdf4"  # 연쇄공시·3-Track 교차돌파 최우선 음영


def load_json_safe(filepath, default_data):
    if not os.path.exists(filepath):
        return default_data
    try:
        with open(filepath, "r", encoding="utf-8") as f:
            content = f.read().strip()
            return json.loads(content) if content else default_data
    except Exception as e:
        print(f"⚠️ {filepath} 읽기 예외로 기본값 적용: {e}", flush=True)
        return default_data


DEFAULT_CRITERIA = {
    "daily_scan_days": 5,
    "max_corps_to_evaluate": 35,
    "require_positive_net_cash": True,
    "realtime_alert": {
        "min_contract_sales_ratio_pct": 10.0,
        "strong_contract_sales_ratio_pct": 20.0,
        "min_actionable_score_30": 15.0,
        "top_grade_score_30": 20.0,
        "intraday_overheat_pct": 15.0,
        "exclude_spac_and_reit": True,
        "alert_bearish_for_all_market": True,
    },
    "hard_pass_tracks": {
        "track_a_owner_delist": {"min_major_share_pct": 50.0, "max_debt_ratio_pct": 70.0, "min_net_cash_eok": 1.0},
        "track_b_consortium": {"min_major_share_pct": 27.0, "max_major_share_pct": 48.5, "min_external_fund_pct": 6.5, "max_debt_ratio_pct": 75.0, "min_net_cash_eok": 1.0},
        "track_c_pef_driven": {
            "min_pef_share_pct": 12.0,
            "min_net_cash_eok": 1.0,
            "exclude_simple_filing": True,
            "exclude_financial_sectors": True,
            "pef_keywords": ["사모", "PEF", "인베스트", "파트너스", "캐피탈", "에쿼티", "유한회사", "유암코", "Fund", "펀드"],
            "exclude_fund_names": ["삼성자산운용", "미래에셋자산운용", "KB자산운용", "한국투자신탁운용", "신한자산운용", "한화자산운용", "NH-Amundi", "키움투자자산운용", "교보악사자산운용"],
        },
    },
}

CRITERIA = load_json_safe("criteria.json", DEFAULT_CRITERIA)
WATCHLIST = load_json_safe("watchlist.json", [])

RT_CFG = CRITERIA.get("realtime_alert", DEFAULT_CRITERIA["realtime_alert"])
hp_cfg = CRITERIA.get("hard_pass_tracks", DEFAULT_CRITERIA["hard_pass_tracks"])
tc_cfg = hp_cfg.get("track_c_pef_driven", DEFAULT_CRITERIA["hard_pass_tracks"]["track_c_pef_driven"])
PEF_KEYWORDS = tc_cfg.get("pef_keywords", [])
EXCLUDE_FUNDS = tc_cfg.get("exclude_fund_names", [])
EXCLUDE_SIMPLE = tc_cfg.get("exclude_simple_filing", True)
EXCLUDE_FIN = tc_cfg.get("exclude_financial_sectors", True)


# ==============================================================================
# 7대 시그널 그룹 & 패턴 번호([P-01]~[P-08]) 정의
# ==============================================================================
SIGNAL_GROUPS = [
    {
        "group_id": "GRP_BUYBACK",
        "title": "[표 1] 자사주 소각·취득 시그널 (영구 주당가치 상승 및 주주환원 실행)",
        "header_color": C_GREEN,
        "regex": re.compile(r"(주식소각결정|자기주식\s*취득\s*결정|자기주식취득신탁계약체결)"),
        "category": "BULLISH",
        "default_pattern": "[P-01B] 자사주 신탁·취득형",
        "default_direction": "완만 상승",
        "horizon": "T+1 ~ T+60 (중기 1~3개월)",
        "base_win_rate": 66,
        "default_rationale": "자사주 매입 수급 유입 및 향후 소각 전환 시 EPS 영구 상승 기대",
        "guru_authors": "단융핑 · 워렌 버핏 · 이래학 저자",
    },
    {
        "group_id": "GRP_CONTRACT",
        "title": "[표 2] 대규모 단일판매·공급계약 시그널 (매출 10%↑ 유효수주 · 20%↑ 초대형수주)",
        "header_color": C_BLUE,
        "regex": re.compile(r"(단일판매ㆍ공급계약체결|단일판매\s*공급계약)"),
        "category": "BULLISH",
        "default_pattern": "[P-02B] 유효 수주(10%↑)형",
        "default_direction": "완만 상승",
        "horizon": "T+1 ~ T+20 (단기 1개월)",
        "base_win_rate": 62,
        "default_rationale": "최근 매출액 대비 10% 이상 본업 수주 확보로 차기 분기 매출·영업레버리지 확대",
        "guru_authors": "최고민수 저자 · 이래학 저자 · 피터 린치",
    },
    {
        "group_id": "GRP_EARNINGS_CAPEX",
        "title": "[표 3] 잠정실적·손익 30%(15%) 변경 & 신규시설투자 증설 시그널",
        "header_color": C_GREEN,
        "regex": re.compile(r"(영업\(잠정\)실적|매출액또는손익구조30%\(대규모법인은15%\)이상변경|신규시설투자등|유형자산취득결정)"),
        "category": "BULLISH",
        "default_pattern": "[P-03] 실적 턴어라운드·증설형",
        "default_direction": "강한 상승 (PEAD 추세)",
        "horizon": "최소 6개월 이상 (실적성장주)",
        "base_win_rate": 70,
        "default_rationale": "영업이익 급증 및 CAPA 증설이 중장기 이익 추정치 상향(PEAD)을 견인",
        "guru_authors": "최고민수 저자 · 필립 피셔 · 이래학 저자",
    },
    {
        "group_id": "GRP_STAKE_5PCT",
        "title": "[표 4] 공개매수 · 5% 대량보유(일반보고서·경영참여) 지배구조 시그널",
        "header_color": C_PURPLE,
        "regex": re.compile(r"(공개매수신고서|주식등의대량보유상황보고서\(일반\))"),
        "category": "BULLISH",
        "default_pattern": "[P-05B] 5% 일반보고·경영참여형",
        "default_direction": "완만 상승 / 수급유입",
        "horizon": "T+1 ~ T+20 (지배구조 이벤트)",
        "base_win_rate": 68,
        "default_rationale": "약식 제외 일반보고서(경영권 영향 목적) 제출로 지분 경쟁 및 주주행동주의 촉발",
        "guru_authors": "이래학 저자 · 리 루 · 세스 클라만",
    },
    {
        "group_id": "GRP_DIV_VALUEUP",
        "title": "[표 5] 기업가치제고(밸류업) · 현금배당 확대 시그널",
        "header_color": C_BLUE,
        "regex": re.compile(r"(기업가치제고계획|현금ㆍ현물배당결정)"),
        "category": "BULLISH",
        "default_pattern": "[P-06] 배당확대·밸류업 정착형",
        "default_direction": "완만 상승 (하방경직)",
        "horizon": "T+1 ~ 배당기준일",
        "base_win_rate": 67,
        "default_rationale": "현금배당 확정 및 기업가치제고 공시로 배당락 전후 기관·배당펀드 수급 유입",
        "guru_authors": "워렌 버핏 · 김수현 저자 · 이래학 저자",
    },
    {
        "group_id": "GRP_CONTEXT_MNA",
        "title": "[표 6] 제3자배정 유증 · PEF 최대주주변경 (전략적 자본유입 호재 판독)",
        "header_color": C_PURPLE,
        "regex": re.compile(r"(유상증자결정|전환사채권발행결정|신주인수권부사채권발행결정|최대주주변경)"),
        "category": "CONTEXT",
        "default_pattern": "[P-07D] 자본·지배구조 변동 확인형",
        "default_direction": "중립·관망 (기타사항 검증)",
        "horizon": "T+1 ~ T+20 (인수주체 확인)",
        "base_win_rate": 58,
        "default_rationale": "제3자배정(SI)·PEF 인수는 호재 반전, 주주배정·리픽싱 메자닌은 [표 7] 하락 경보로 자동 이관",
        "guru_authors": "최고민수 저자 · 김수현 저자 · 찰리 멍거",
    },
    {
        "group_id": "GRP_BEARISH",
        "title": "[표 7] 하락 · 지분희석 · 오버행 · 계약해지 경보 (보유종목 붉은 음영 긴급 점검)",
        "header_color": C_RED,
        "regex": re.compile(r"(자기주식처분결정|전환청구권행사|신주인수권행사|단일판매ㆍ공급계약해지|횡령ㆍ배임혐의발생|영업정지|회생절차개시신청|감사의견비적정|불성실공시법인지정)"),
        "category": "BEARISH",
        "default_pattern": "[P-08] 물량출회·희석·악재 경보형",
        "default_direction": "강한 하락 / 희석 위험",
        "horizon": "즉시 회피 / 보유종목 매도 검토 (T+1~T+60)",
        "base_win_rate": 78,
        "default_rationale": "지분 희석·자사주 시장 처분·전환물량 출회 및 계약 파기로 단·중기 하방 압력 극대화",
        "guru_authors": "김수현 저자 · 찰리 멍거 · 이래학 저자",
    },
]


def get_run_slot_label(kst_now: datetime) -> str:
    return "장전 08:30 KST 브리핑" if kst_now.hour < 12 else "장후 19:30 KST 브리핑"


def to_num(v):
    if pd.isna(v) or v is None:
        return 0.0
    s = str(v).replace(",", "").replace("%", "").strip()
    if s in ["", "-", "None", "nan"]:
        return 0.0
    try:
        return float(s)
    except ValueError:
        return 0.0


def parse_clean_float(raw):
    if raw is None:
        return None
    s = re.sub(r"[^0-9.\-]", "", str(raw))
    if s in ("", "-", "."):
        return None
    try:
        val = float(s)
        return None if (math.isnan(val) or math.isinf(val)) else val
    except ValueError:
        return None


def safe_dart_list(*args, **kwargs):
    try:
        res = dart.list(*args, **kwargs)
        return res if isinstance(res, pd.DataFrame) else pd.DataFrame()
    except Exception as e:
        print(f"⚠️ DART 조회 예외 무시 ({args}, {kwargs}): {e}", flush=True)
        return pd.DataFrame()


def load_alerted_rcept_nos(today_str: str) -> set:
    if not os.path.exists(ALERT_STATE_PATH):
        return set()
    try:
        with open(ALERT_STATE_PATH, "r", encoding="utf-8") as f:
            data = json.load(f)
        return set(data.get(today_str, []))
    except Exception:
        return set()


def save_alerted_rcept_nos(today_str: str, rcept_nos: set) -> None:
    os.makedirs(os.path.dirname(ALERT_STATE_PATH), exist_ok=True)
    payload = {today_str: sorted(list(rcept_nos))}
    with open(ALERT_STATE_PATH, "w", encoding="utf-8") as f:
        json.dump(payload, f, ensure_ascii=False, indent=2)


# ==============================================================================
# 후속 심층 검증(TradingAgents-KR / MCP) 연동용 최신 후보 종목 JSON 저장
# ==============================================================================
def save_latest_candidates(grouped_results: dict, track_hits: list, kst_now: datetime, mode: str) -> None:
    grp_cat_map = {g["group_id"]: g["category"] for g in SIGNAL_GROUPS}
    signals_out = []

    for gid, rows in grouped_results.items():
        cat = grp_cat_map.get(gid, "BULLISH")
        for r in rows:
            signals_out.append({
                "stock_code": r.get("stock_code"),
                "corp_name": r.get("corp_name"),
                "group_id": gid,
                "category": cat,
                "pattern_code": r.get("pattern_code"),
                "report_nm": r.get("report_nm"),
                "detail_tag": r.get("detail_tag"),
                "filed_at": r.get("filed_at"),
                "total_30": r.get("scores", {}).get("total_30"),
                "scores": r.get("scores", {}),
                "est_win_rate": r.get("est_win_rate"),
                "direction": r.get("direction"),
                "horizon": r.get("horizon"),
                "is_holding": r.get("is_holding", False),
                "has_synergy": r.get("has_synergy", False),
                "rationale": r.get("rationale"),
                "dart_url": r.get("dart_url"),
                "naver_url": r.get("naver_url"),
            })

    # realtime 모드에서 3-Track 스캔을 생략한 경우 기존 캐시의 tracks 유지
    effective_tracks = track_hits
    if not effective_tracks and mode == "realtime":
        prev_payload = load_json_safe(LATEST_CANDIDATES_PATH, {})
        effective_tracks = prev_payload.get("tracks", [])

    # 신규 시그널과 3-Track 결과가 모두 0건이면 기존 유효 후보 파일을 덮어쓰지 않고 유지
    if not signals_out and not effective_tracks:
        print(f"ℹ️ 신규 포착 및 3-Track 후보 0건 — 기존 {LATEST_CANDIDATES_PATH} 유지", flush=True)
        return

    # 상승 시그널을 총점 내림차순으로 정렬해 상위 후보를 쉽게 식별하도록 구성
    signals_out.sort(
        key=lambda x: (x["category"] != "BEARISH", x.get("total_30") or 0.0),
        reverse=True,
    )

    payload = {
        "updated_at_kst": kst_now.strftime("%Y-%m-%d %H:%M:%S"),
        "mode": mode,
        "signal_count": len(signals_out),
        "track_count": len(effective_tracks),
        "signals": signals_out,
        "tracks": effective_tracks,
    }

    os.makedirs(os.path.dirname(LATEST_CANDIDATES_PATH), exist_ok=True)
    with open(LATEST_CANDIDATES_PATH, "w", encoding="utf-8") as f:
        json.dump(payload, f, ensure_ascii=False, indent=2, default=str)

    print(f"✅ 최신 후보 종목 저장 완료: {LATEST_CANDIDATES_PATH} (시그널 {len(signals_out)}건 · 3-Track {len(effective_tracks)}건)", flush=True)


# ==============================================================================
# 30일 누적 공시 히스토리 관리 (연쇄 공시 시너지 & 무효화 반전 탐지)
# ==============================================================================
def load_30d_history(kst_now: datetime) -> dict:
    raw = load_json_safe(HISTORY_30D_PATH, {})
    cutoff = (kst_now - timedelta(days=30)).strftime("%Y-%m-%d")
    cleaned = {}
    for sc, events in raw.items():
        valid_ev = [e for e in events if str(e.get("date", "")) >= cutoff]
        if valid_ev:
            cleaned[sc] = valid_ev
    return cleaned


def save_30d_history(history_map: dict) -> None:
    os.makedirs(os.path.dirname(HISTORY_30D_PATH), exist_ok=True)
    with open(HISTORY_30D_PATH, "w", encoding="utf-8") as f:
        json.dump(history_map, f, ensure_ascii=False, indent=2)


def evaluate_sequential_synergy(stock_code: str, today_str: str, rcept_no: str, current_cat: str, history_map: dict) -> dict:
    past_events = [
        e for e in history_map.get(stock_code, [])
        if e.get("rcept_no") != rcept_no and e.get("date") != today_str
    ]
    if not past_events:
        return {"has_synergy": False, "bonus_score": 0.0, "win_rate_boost": 0, "note": ""}

    latest_prev = past_events[-1]
    prev_cat = latest_prev.get("category", "")
    prev_pat = latest_prev.get("pattern", "")
    prev_dt = latest_prev.get("date", "")

    if current_cat == "BULLISH" and prev_cat == "BULLISH":
        return {
            "has_synergy": True,
            "bonus_score": 4.0,
            "win_rate_boost": 8,
            "note": f"[🔥 연쇄공시 시너지] {prev_dt} '{prev_pat}'에 이은 후속 호재 결합 (승률 +8%p 상향)",
        }
    if current_cat == "BEARISH" and prev_cat == "BULLISH":
        return {
            "has_synergy": True,
            "bonus_score": 0.0,
            "win_rate_boost": 5,
            "note": f"[🚨 기존 호재 무효화 반전] {prev_dt} '{prev_pat}' 이후 악재·희석 공시 발생 — 즉시 청산 검토",
        }
    return {"has_synergy": False, "bonus_score": 0.0, "win_rate_boost": 0, "note": ""}


# ==============================================================================
# 네이버 금융 실시간 지표 수집 & 30점 만점(가치10 · 배당10 · 성장10) 평가 엔진
# ==============================================================================
def fetch_naver_stock_metrics(code: str) -> dict:
    out = {
        "price": None,
        "chg_pct": None,
        "per": None,
        "pbr": None,
        "div_yield": None,
        "roe": None,
        "rev_growth": None,
        "op_growth": None,
    }
    headers = {"User-Agent": "Mozilla/5.0"}
    try:
        b = requests.get(f"https://m.stock.naver.com/api/stock/{code}/basic", headers=headers, timeout=5).json()
        p = parse_clean_float(b.get("closePrice"))
        if p and p > 0:
            out["price"] = int(p)
        out["chg_pct"] = parse_clean_float(b.get("fluctuationsRatio"))
    except Exception:
        pass

    dps_fallback = None
    try:
        integ = requests.get(f"https://m.stock.naver.com/api/stock/{code}/integration", headers=headers, timeout=5).json()
        for item in (integ.get("totalInfos") or []):
            k = item.get("code") or item.get("key") or ""
            v = parse_clean_float(item.get("value"))
            if k == "per" and v is not None and 0 < v < 300:
                out["per"] = round(v, 2)
            elif k == "pbr" and v is not None and -100 < v < 80:
                out["pbr"] = round(v, 2)
            elif k in ("dividendYieldRatio", "dvr") and v is not None and 0 <= v <= 25:
                out["div_yield"] = round(v, 2)
            elif k == "dividend" and v is not None and v > 0:
                dps_fallback = v
            elif k == "roe" and v is not None and -100 <= v <= 200:
                out["roe"] = round(v, 1)

        deal_trend = (integ.get("financeInfo") or {}).get("rowList") or []
        col_list = (integ.get("financeInfo") or {}).get("trTitleList") or []
        if deal_trend and len(col_list) >= 2:
            for row in deal_trend:
                title = str(row.get("title") or "").strip()
                cols = row.get("columns") or {}
                vals = []
                for c_info in col_list:
                    ckey = c_info.get("key")
                    if ckey and ckey in cols:
                        fv = parse_clean_float((cols[ckey] or {}).get("value"))
                        if fv is not None:
                            vals.append(fv)
                if title == "ROE" and out["roe"] is None and vals:
                    out["roe"] = round(vals[-1], 1)
                elif title == "매출액" and len(vals) >= 2 and vals[-2] > 0:
                    out["rev_growth"] = round(((vals[-1] - vals[-2]) / abs(vals[-2])) * 100, 1)
                elif title == "영업이익" and len(vals) >= 2 and abs(vals[-2]) > 0:
                    out["op_growth"] = round(((vals[-1] - vals[-2]) / abs(vals[-2])) * 100, 1)
    except Exception:
        pass

    if out["div_yield"] is None and dps_fallback and out["price"] and out["price"] > 0:
        calc_dy = round((dps_fallback / out["price"]) * 100, 2)
        if 0 <= calc_dy <= 25:
            out["div_yield"] = calc_dy

    return out


def score_stock_30pt(metrics: dict, signal_group_id: str = "", bonus_score: float = 0.0) -> dict:
    pbr = metrics.get("pbr")
    per = metrics.get("per")
    dy = metrics.get("div_yield")
    roe = metrics.get("roe")
    rev_g = metrics.get("rev_growth")
    op_g = metrics.get("op_growth")

    if pbr is None or pbr <= 0:
        s_pbr = 0.0
    elif pbr <= 0.45:
        s_pbr = 5.0
    elif pbr <= 0.75:
        s_pbr = 4.3
    elif pbr <= 1.20:
        s_pbr = 3.5
    elif pbr <= 2.20:
        s_pbr = 2.4
    elif pbr <= 4.00:
        s_pbr = 1.3
    else:
        s_pbr = 0.5

    if per is None or per <= 0:
        s_per = 0.0
    elif per <= 7.0:
        s_per = 5.0
    elif per <= 11.0:
        s_per = 4.2
    elif per <= 15.0:
        s_per = 3.4
    elif per <= 22.0:
        s_per = 2.3
    elif per <= 35.0:
        s_per = 1.2
    else:
        s_per = 0.4
    val_10 = round(min(10.0, s_pbr + s_per), 1)

    eff_dy = min(15.0, dy) if (dy is not None and dy > 0) else 0.0
    s_dy = min(8.0, eff_dy * 1.25)
    s_ret_bonus = 2.0 if signal_group_id in ("GRP_BUYBACK", "GRP_DIV_VALUEUP") else (0.5 if eff_dy > 0 else 0.0)
    div_10 = round(min(10.0, s_dy + s_ret_bonus), 1)

    if roe is None or roe <= 0:
        s_roe = 0.0
    else:
        eff_roe = min(40.0, roe)
        if eff_roe >= 20.0:
            s_roe = 5.0
        elif eff_roe >= 15.0:
            s_roe = 4.2
        elif eff_roe >= 10.0:
            s_roe = 3.2
        elif eff_roe >= 5.0:
            s_roe = 2.0
        else:
            s_roe = 1.0

    g_cands = [g for g in (rev_g, op_g) if g is not None]
    if g_cands:
        best_g = max(g_cands)
        if best_g >= 30.0:
            s_g = 5.0
        elif best_g >= 15.0:
            s_g = 4.0
        elif best_g >= 5.0:
            s_g = 3.0
        elif best_g >= 0.0:
            s_g = 2.0
        else:
            s_g = 0.8
    else:
        s_g = 2.5 if signal_group_id in ("GRP_CONTRACT", "GRP_EARNINGS_CAPEX") else 1.0
    gro_10 = round(min(10.0, s_roe + s_g), 1)

    total_30 = round(min(30.0, val_10 + div_10 + gro_10 + bonus_score), 1)
    return {"val_10": val_10, "div_10": div_10, "gro_10": gro_10, "total_30": total_30}


# ==============================================================================
# OpenDART 공식 구조화 API 조회 & 공시 원문 정밀 파싱
# ==============================================================================
def query_opendart_structured_api(endpoint: str, corp_code: str, ymd_compact: str) -> list:
    if not corp_code:
        return []
    url = f"https://opendart.fss.or.kr/api/{endpoint}.json"
    params = {
        "crtfc_key": DART_API_KEY,
        "corp_code": corp_code,
        "bgn_de": ymd_compact,
        "end_de": ymd_compact,
    }
    try:
        r = requests.get(url, params=params, timeout=5).json()
        if r.get("status") == "000" and r.get("list"):
            return r["list"]
    except Exception:
        pass
    return []


def extract_filing_timestamp(rcept_no: str, fallback_date: str, kst_now: datetime) -> str:
    f_date = fallback_date
    if len(f_date) == 8 and f_date.isdigit():
        f_date = f"{f_date[:4]}-{f_date[4:6]}-{f_date[6:8]}"
    try:
        resp = requests.get(
            f"https://dart.fss.or.kr/dsaf001/main.do?rcpNo={rcept_no}",
            headers={"User-Agent": "Mozilla/5.0"},
            timeout=4,
        )
        if resp.status_code == 200:
            m = re.search(r"(20\d{2})[.\-/](\d{2})[.\-/](\d{2})\s+(\d{2}:\d{2})", resp.text)
            if m:
                return f"{m.group(1)}-{m.group(2)}-{m.group(3)} {m.group(4)} KST"
    except Exception:
        pass
    return f"{f_date} ({kst_now.strftime('%H:%M')} KST 포착)"


def inspect_disclosure_pattern(
    rcept_no: str,
    corp_code: str,
    ymd_compact: str,
    group_cfg: dict,
    report_nm: str,
    stock_metrics: dict,
) -> dict:
    gid = group_cfg["group_id"]
    pbr = stock_metrics.get("pbr")
    per = stock_metrics.get("per")
    dy = stock_metrics.get("div_yield")
    roe = stock_metrics.get("roe")

    val_tag = []
    if pbr is not None:
        val_tag.append(f"PBR {pbr:.2f}x")
    if per is not None:
        val_tag.append(f"PER {per:.1f}x")
    if dy is not None and dy > 0:
        val_tag.append(f"배당 {dy:.1f}%")
    if roe is not None:
        val_tag.append(f"ROE {roe:.1f}%")
    val_summary = f" [{' · '.join(val_tag)}]" if val_tag else ""

    res = {
        "pass_filter": True,
        "target_group_id": gid,
        "target_category": group_cfg["category"],
        "pattern_code": group_cfg["default_pattern"],
        "direction": group_cfg["default_direction"],
        "horizon": group_cfg["horizon"],
        "est_win_rate": group_cfg["base_win_rate"],
        "detail_tag": "",
        "rationale": group_cfg["default_rationale"] + val_summary,
    }

    clean_txt = ""
    try:
        raw_doc = dart.document(rcept_no)
        if raw_doc:
            clean_txt = re.sub(r"\s+", " ", re.sub(r"<[^>]+>", " ", str(raw_doc)))
    except Exception:
        clean_txt = ""

    if gid == "GRP_BUYBACK":
        retr_list = query_opendart_structured_api("stkRetrDecsn", corp_code, ymd_compact)
        aq_list = query_opendart_structured_api("stkAqDecsn", corp_code, ymd_compact)
        if retr_list or "소각" in report_nm or "소각" in clean_txt:
            amt_eok = ""
            if retr_list:
                raw_amt = to_num(retr_list[0].get("retr_amt"))
                if raw_amt > 0:
                    amt_eok = f" · 소각규모 {int(round(raw_amt / 100_000_000)):,}억"
            res["pattern_code"] = "[P-01A] 자사주 영구소각형"
            res["direction"] = "강한 상승 (영구소각)"
            res["horizon"] = "T+1 ~ T+60 (중기 1~3개월)"
            res["est_win_rate"] = 74
            res["detail_tag"] = f"소각 목적 확정{amt_eok}"
            res["rationale"] = f"유통주식수 영구 소각으로 EPS·ROE 즉각 상승 및 하방 안전마진 강화{val_summary}"
        else:
            amt_eok = ""
            if aq_list:
                raw_amt = to_num(aq_list[0].get("aq_expd_prc"))
                if raw_amt > 0:
                    amt_eok = f" · 취득규모 {int(round(raw_amt / 100_000_000)):,}억"
            res["pattern_code"] = "[P-01B] 자사주 신탁·취득형"
            res["direction"] = "완만 상승"
            res["horizon"] = "T+1 ~ T+60 (중기 1~3개월)"
            res["est_win_rate"] = 66
            res["detail_tag"] = f"자사주 취득{amt_eok}"
            res["rationale"] = f"자사주 매입 수급 유입으로 하방 경직성 확보 및 향후 소각 전환 여력 보유{val_summary}"

    elif gid == "GRP_CONTRACT":
        ratio = None
        for pat_re in [
            r"매출액\s*대비\s*\(?%?\)?\s*[:：]?\s*([0-9]+(?:\.[0-9]+)?)",
            r"매출액대비\s*\(%\)\s*([0-9]+(?:\.[0-9]+)?)",
            r"최근\s*매출액\s*대비\s*([0-9]+(?:\.[0-9]+)?)\s*%",
        ]:
            m = re.search(pat_re, clean_txt)
            if m:
                ratio = float(m.group(1))
                break

        if ratio is not None:
            min_rt = RT_CFG.get("min_contract_sales_ratio_pct", 10.0)
            strong_rt = RT_CFG.get("strong_contract_sales_ratio_pct", 20.0)
            if ratio < min_rt:
                res["pass_filter"] = False
                return res
            if ratio >= strong_rt:
                res["pattern_code"] = "[P-02A] 초대형 수주(20%↑)형"
                res["direction"] = "강한 상승 (어닝모멘텀)"
                res["horizon"] = "T+1 ~ T+20 (단기 1개월)"
                res["est_win_rate"] = 71
                res["detail_tag"] = f"매출 대비 {ratio:.1f}% (20%↑)"
                res["rationale"] = f"연매출의 {ratio:.1f}%에 달하는 초대형 수주로 차기 분기 영업레버리지 급증{val_summary}"
            else:
                res["pattern_code"] = "[P-02B] 유효 수주(10%↑)형"
                res["direction"] = "완만 상승"
                res["horizon"] = "T+1 ~ T+20 (단기 1개월)"
                res["est_win_rate"] = 62
                res["detail_tag"] = f"매출 대비 {ratio:.1f}% (10%↑)"
                res["rationale"] = f"연매출 10% 이상({ratio:.1f}%) 본업 수주 공시로 20거래일 내 수급 유입 기대{val_summary}"
        else:
            res["pattern_code"] = "[P-02B] 공급계약 체결(비율원문확인)형"
            res["detail_tag"] = "공급계약 공시"

    elif gid == "GRP_EARNINGS_CAPEX":
        if "시설" in report_nm or "유형자산" in report_nm:
            res["pattern_code"] = "[P-04] 설비투자·CAPA 증설형"
            res["direction"] = "완만 상승 (중기증설)"
            res["horizon"] = "T+20 ~ T+60 (1~3개월)"
            res["est_win_rate"] = 67
            res["detail_tag"] = "생산능력 확장 투자"
            res["rationale"] = f"신규 유형자산·설비 증설에 따른 중기 매출 외형 성장 및 시장점유율 확대{val_summary}"
        else:
            if "적자전환" in clean_txt or "적자지속" in clean_txt:
                res["pass_filter"] = False
                return res
            res["pattern_code"] = "[P-03] 잠정실적·손익 30%↑형"
            res["direction"] = "강한 상승 (PEAD 추세)"
            res["horizon"] = "최소 6개월 이상 (실적성장주)"
            res["est_win_rate"] = 72
            res["detail_tag"] = "이익 급증·흑자전환"
            res["rationale"] = f"손익구조 30%(15%) 이상 개선으로 기관·외국인 수급 및 6개월 실적 추세(PEAD) 진입{val_summary}"

    elif gid == "GRP_STAKE_5PCT":
        if "공개매수" in report_nm:
            res["pattern_code"] = "[P-05A] 공개매수 프리미엄형"
            res["direction"] = "강한 상승 (매수가수렴)"
            res["horizon"] = "T+1 ~ 공개매수 종료일"
            res["est_win_rate"] = 82
            res["detail_tag"] = "공개매수 신고"
            res["rationale"] = f"공개매수가 기준 하방 안전마진 확보 및 지배구조 개편 프리미엄 발생{val_summary}"
        else:
            m5_list = query_opendart_structured_api("majorstock", corp_code, ymd_compact)
            holder_txt = ""
            if m5_list:
                rep = str(m5_list[0].get("repror", "")).strip()
                stk = str(m5_list[0].get("stkrt", "")).strip()
                purp = str(m5_list[0].get("posesn_purps", "")).strip()
                if rep:
                    holder_txt = f" · {rep}({stk}% · {purp})"
            res["pattern_code"] = "[P-05B] 5% 일반보고·경영참여형"
            res["direction"] = "완만 상승 / 수급유입"
            res["horizon"] = "T+1 ~ T+20 (지배구조 이벤트)"
            res["est_win_rate"] = 68
            res["detail_tag"] = f"일반보고서(경영참여){holder_txt}"
            res["rationale"] = f"약식 제외 경영권 영향 목적 5% 공시로 지분 경쟁 및 주주환원 압력 부각{val_summary}"

    elif gid == "GRP_DIV_VALUEUP":
        if "기업가치제고" in report_nm:
            res["pattern_code"] = "[P-06A] 기업가치제고(밸류업)형"
            res["direction"] = "완만 상승 (저PBR해소)"
            res["horizon"] = "T+1 ~ T+60 (중기 리레이팅)"
            res["est_win_rate"] = 67
            res["detail_tag"] = "밸류업 본공시·이행현황"
            res["rationale"] = f"ROE 목표 및 주주환원율 상향 로드맵 제시로 저PBR 디스카운트 해소 기대{val_summary}"
        else:
            res["pattern_code"] = "[P-06B] 현금배당 확정·증액형"
            res["direction"] = "완만 상승 (하방경직)"
            res["horizon"] = "T+1 ~ 배당기준일"
            res["est_win_rate"] = 69
            res["detail_tag"] = "현금배당 결정"
            res["rationale"] = f"배당금 확정 공시로 배당기준일까지 안정적 배당수익률 및 하방 경직성 확보{val_summary}"

    elif gid == "GRP_CONTEXT_MNA":
        if "유상증자" in report_nm:
            piic_list = query_opendart_structured_api("piicDecsn", corp_code, ymd_compact)
            ic_mthn = str(piic_list[0].get("ic_mthn", "")) if piic_list else ""
            fd_fclt = to_num(piic_list[0].get("fdpp_fclt")) if piic_list else 0.0
            fd_op_debt = (to_num(piic_list[0].get("fdpp_op")) + to_num(piic_list[0].get("fdpp_dtrp"))) if piic_list else 0.0

            if "제3자배정" in ic_mthn or "제3자배정" in report_nm or "제3자배정" in clean_txt:
                res["pattern_code"] = "[P-07A] 제3자배정 SI·전략유입형"
                res["direction"] = "완만 상승 (제3자배정)"
                res["horizon"] = "T+1 ~ T+20 (납입일 전후)"
                res["est_win_rate"] = 66
                res["detail_tag"] = "제3자배정 유상증자"
                res["rationale"] = f"일반공모가 아닌 제3자배정 방식으로 전략적 투자자(SI) 자금 유입 및 시너지 기대{val_summary}"
            elif "주주배정" in ic_mthn or "일반공모" in ic_mthn or "주주배정" in clean_txt or (fd_op_debt > fd_fclt and fd_op_debt > 0):
                res["target_group_id"] = "GRP_BEARISH"
                res["target_category"] = "BEARISH"
                res["pattern_code"] = "[P-07C] 주주배정·채무상환 희석유증형"
                res["direction"] = "강한 하락 (지분희석)"
                res["horizon"] = "T+1 ~ T+60 (신주상장일 압박)"
                res["est_win_rate"] = 78
                res["detail_tag"] = f"희석성 유증({ic_mthn or '주주배정/운영·채무상환'})"
                res["rationale"] = f"설비투자가 아닌 주주배정·운영/채무상환 목적 유상증자로 기존 주주 가치 희석 및 권리락 하방 압력{val_summary}"
            else:
                res["pattern_code"] = "[P-07D] 유상증자 납입주체 확인형"
                res["direction"] = "중립·관망 (기타사항 검증)"
                res["horizon"] = "T+1 ~ T+20 (납입주체 확인)"
                res["est_win_rate"] = 56
                res["detail_tag"] = "배정대상자 확인 필요"
                res["rationale"] = f"공시 하단 '기타 투자판단에 참고할 사항'에서 제3자배정(SI) 여부와 보호예수 조건 검증 필요{val_summary}"

        elif "전환사채" in report_nm or "신주인수권부사채" in report_nm:
            cv_list = query_opendart_structured_api("cvbdIsDecsn", corp_code, ymd_compact)
            has_refix = bool(cv_list and to_num(cv_list[0].get("act_mktprcfl_cvprc_lwprc_base")) > 0)
            if has_refix or "리픽싱" in clean_txt or "전환가액의 조정" in clean_txt or "운영자금" in clean_txt:
                res["target_group_id"] = "GRP_BEARISH"
                res["target_category"] = "BEARISH"
                res["pattern_code"] = "[P-07E] 리픽싱 CB·BW 오버행형"
                res["direction"] = "하락 경계 (메자닌희석)"
                res["horizon"] = "T+5 ~ T+60 (오버행 압박)"
                res["est_win_rate"] = 76
                res["detail_tag"] = "리픽싱/운영자금 메자닌"
                res["rationale"] = f"전환가액 하향조정(리픽싱) 및 운영자금 목적 메자닌 발행으로 향후 잠재 매도물량 출회 경계{val_summary}"
            else:
                res["pattern_code"] = "[P-07D] 메자닌 발행조건 확인형"
                res["direction"] = "중립·관망 (콜옵션/금리 검증)"
                res["horizon"] = "T+1 ~ T+20"
                res["est_win_rate"] = 55
                res["detail_tag"] = "사채 발행조건 확인"
                res["rationale"] = f"표면·만기이자율 및 리픽싱 유무, 시설자금 투입 여부 검증 필요{val_summary}"

        elif "최대주주변경" in report_nm:
            if "사모" in clean_txt or "PEF" in clean_txt or "파트너스" in clean_txt or "인베스트" in clean_txt:
                res["pattern_code"] = "[P-07B] PEF·전략적 경영권 인수형"
                res["direction"] = "강한 상승 (PEF 바이아웃)"
                res["horizon"] = "T+5 ~ T+60 (1~3개월)"
                res["est_win_rate"] = 72
                res["detail_tag"] = "PEF/사모펀드 인수"
                res["rationale"] = f"사모펀드(PEF) 경영권 인수로 지배구조 개편 및 후속 주주가치 제고 기대{val_summary}"
            elif "투자조합" in clean_txt:
                res["target_group_id"] = "GRP_BEARISH"
                res["target_category"] = "BEARISH"
                res["pattern_code"] = "[P-07F] 투자조합 최대주주 변경 경보형"
                res["direction"] = "강한 하락 (머니게임 경계)"
                res["horizon"] = "T+1 ~ T+60 (즉시 회피)"
                res["est_win_rate"] = 80
                res["detail_tag"] = "투자조합 인수 경보"
                res["rationale"] = f"실체 불분명 투자조합 대상 최대주주 변경은 단기 변동성 후 급락 빈도가 높은 위험 패턴{val_summary}"
            else:
                res["pattern_code"] = "[P-07D] 최대주주 변경 주체 확인형"
                res["direction"] = "중립·관망 (인수주체 확인)"
                res["horizon"] = "T+1 ~ T+20"
                res["est_win_rate"] = 58
                res["detail_tag"] = "인수주체 자본력 검증"
                res["rationale"] = f"신규 최대주주의 본업 시너지 및 보호예수 기간 확인 필요{val_summary}"

    elif gid == "GRP_BEARISH":
        if "자기주식처분" in report_nm:
            res["pattern_code"] = "[P-08A] 자사주 시장처분 물량형"
            res["direction"] = "하락 경계 (물량출회)"
            res["horizon"] = "T+1 ~ T+20 (단기 수급압박)"
            res["est_win_rate"] = 75
            res["detail_tag"] = "자사주 처분 공시"
            res["rationale"] = f"소각이 아닌 자사주 처분은 유통주식수 증가로 단기 주가 하방 압력 유발{val_summary}"
        elif "전환청구" in report_nm or "신주인수권행사" in report_nm:
            res["pattern_code"] = "[P-08B] CB·BW 전환 물량폭탄형"
            res["direction"] = "강한 하락 (오버행 상장)"
            res["horizon"] = "상장예정일 전후 10거래일"
            res["est_win_rate"] = 77
            res["detail_tag"] = "전환청구 물량 출회"
            res["rationale"] = f"메자닌 주식 전환 청구로 신주 상장일 전후 차익실현 매물 폭탄 경계{val_summary}"
        elif "해지" in report_nm:
            res["pattern_code"] = "[P-08D] 공급계약 해지·불성실 위험형"
            res["direction"] = "강한 하락 (실적감소)"
            res["horizon"] = "T+1 ~ T+20 (즉시 회피)"
            res["est_win_rate"] = 82
            res["detail_tag"] = "수주계약 해지 공시"
            res["rationale"] = f"기존 공급계약 해지로 예상 매출 감소 및 불성실공시법인 지정 우려 동반{val_summary}"
        else:
            res["pattern_code"] = "[P-08C] 중대 경영·상폐 리스크형"
            res["direction"] = "강한 하락 / 거래정지 위험"
            res["horizon"] = "즉시 회피 / 보유종목 전량 청산"
            res["est_win_rate"] = 88
            res["detail_tag"] = "긴급 리스크 경보"
            res["rationale"] = f"영업정지·감사의견·불성실공시 등 기업가치 훼손 사유 발생으로 즉시 회피 권고{val_summary}"

    return res


# ==============================================================================
# 기존 Track A / B / C (공개매수 · 오너 · 컨소시엄 · PEF) 엄격 돌파 엔진
# ==============================================================================
def get_major_shareholder_pct(code):
    for yr, r_code in [(2026, "11014"), (2026, "11012"), (2025, "11011")]:
        try:
            hyslr = dart.report(code, "최대주주", yr, reprt_code=r_code)
            if hyslr is None or hyslr.empty:
                continue
            df = hyslr.copy()
            if "stock_knd" in df.columns:
                common_df = df[df["stock_knd"].astype(str).str.contains("보통", na=False)]
                if not common_df.empty:
                    df = common_df

            for col in ["nm", "relate", "stock_knd"]:
                if col in df.columns:
                    tot = df[df[col].astype(str).str.strip().isin(["계", "합계", "총계"])]
                    if not tot.empty:
                        val = max(to_num(x) for x in tot["trmend_posesn_stock_qota_rt"])
                        if val > 0:
                            return val

            if "trmend_posesn_stock_qota_rt" in df.columns:
                indiv = df[~df.get("nm", pd.Series([""] * len(df))).astype(str).str.contains("계|합계", na=False)]
                val_sum = round(sum(to_num(x) for x in indiv["trmend_posesn_stock_qota_rt"]), 2)
                if 0 < val_sum <= 100.0:
                    return val_sum
        except Exception:
            continue
    return 0.0


def is_financial_corp_name(name):
    if not EXCLUDE_FIN:
        return False
    return any(k in str(name) for k in ("증권", "은행", "화재", "해상", "생명", "캐피탈", "카드", "금융지주"))


def evaluate_corp_hard_pass(code, corp_name=""):
    if is_financial_corp_name(corp_name):
        return None, "", ""

    major_rt = get_major_shareholder_pct(code)

    fund_rt = 0.0
    fund_names = []
    try:
        m5 = dart.major_shareholders(code)
        if m5 is not None and not m5.empty and "repror" in m5.columns:
            latest_m5 = m5.drop_duplicates(subset=["repror"], keep="last")
            for _, r in latest_m5.iterrows():
                fnm = str(r.get("repror", "")).strip()
                rt = to_num(r.get("stkrt", 0))
                if any(ex in fnm for ex in EXCLUDE_FUNDS):
                    continue
                if any(k in fnm for k in PEF_KEYWORDS) and rt >= 5.0:
                    fund_rt += rt
                    fund_names.append(f"{fnm}({rt:.1f}%)")
    except Exception:
        pass

    cash, interest_debt, total_debt, equity = 0.0, 0.0, 0.0, 0.0
    for yr, r_code in [(2026, "11014"), (2025, "11011")]:
        for div in ["CFS", "OFS"]:
            try:
                fs = dart.finstate_all(code, yr, reprt_code=r_code, fs_div=div)
                if fs is not None and not fs.empty and "account_nm" in fs.columns:
                    def get_v(kws):
                        sub = fs[fs["account_nm"].astype(str).str.contains("|".join(kws), na=False)]
                        return to_num(sub.iloc[0]["thstrm_amount"]) if not sub.empty else 0.0

                    def sum_v(kws):
                        sub = fs[fs["account_nm"].astype(str).str.contains("|".join(kws), na=False)]
                        return sum(to_num(x) for x in sub["thstrm_amount"]) if not sub.empty else 0.0

                    cash = get_v(["현금및현금성자산", "단기금융상품", "단기금융자산"])
                    interest_debt = sum_v(["단기차입금", "유동성장기부채", "장기차입금", "사채"])
                    total_debt = get_v(["부채총계"])
                    equity = get_v(["지배기업의 소유주에게 귀속되는 자본", "자본총계"])
                    break
            except Exception:
                continue
        if equity > 0:
            break

    debt_ratio = round((total_debt / equity) * 100, 1) if equity > 0 else 999.0
    net_cash_eok = round((cash - interest_debt) / 100_000_000, 0)

    if CRITERIA.get("require_positive_net_cash", True) and net_cash_eok <= 0:
        return None, "", ""

    ta = hp_cfg.get("track_a_owner_delist", {})
    tb = hp_cfg.get("track_b_consortium", {})
    tc = hp_cfg.get("track_c_pef_driven", {})

    matched_track = None
    guru_note = ""

    if fund_rt >= tc.get("min_pef_share_pct", 12.0) and net_cash_eok >= tc.get("min_net_cash_eok", 1.0) and equity > 0:
        matched_track = "Track C (PEF주도)"
        guru_note = "리 루·단융핑: PEF 확고한 지분·순현금 안전마진 결합"
    elif (
        tb.get("min_major_share_pct", 27.0) <= major_rt <= tb.get("max_major_share_pct", 48.5)
        and fund_rt >= tb.get("min_external_fund_pct", 6.5)
        and debt_ratio <= tb.get("max_debt_ratio_pct", 75.0)
        and net_cash_eok >= tb.get("min_net_cash_eok", 1.0)
        and equity > 0
    ):
        matched_track = "Track B (컨소시엄)"
        guru_note = "리 루·버핏: 대주주-외부펀드 균형 및 순현금·저부채 충족"
    elif (
        major_rt >= ta.get("min_major_share_pct", 50.0)
        and debt_ratio <= ta.get("max_debt_ratio_pct", 70.0)
        and net_cash_eok >= ta.get("min_net_cash_eok", 1.0)
        and equity > 0
    ):
        matched_track = "Track A (오너단독)"
        guru_note = "멍거·버핏: 높은 오너 지배력·저부채·순현금 양수 엄격 돌파"

    summary = f"최대주주 {major_rt:.1f}% · PEF/펀드 {fund_rt:.1f}% · 부채비율 {debt_ratio}% · 순현금 {int(net_cash_eok):+,}억"
    if fund_names:
        summary += f" [{', '.join(fund_names)}]"
    return matched_track, summary, guru_note


def scan_3track_and_tender_offers(kst_now: datetime, lookback_days: int = 5) -> list:
    start_dt = (kst_now - timedelta(days=lookback_days)).strftime("%Y-%m-%d")
    max_eval = CRITERIA.get("max_corps_to_evaluate", 35)
    print(f"🔎 [scheduled] {start_dt}~ DART 공시 조회 중 (최대 {max_eval}개 종목 평가)...", flush=True)
    all_disc = safe_dart_list(start=start_dt)
    results = []
    seen_corps = set()

    if all_disc.empty or not {"stock_code", "report_nm", "rcept_no"}.issubset(all_disc.columns):
        return results

    all_disc["stock_code"] = all_disc["stock_code"].fillna("").astype(str).str.strip()
    all_disc["corp_name"] = all_disc["corp_name"].fillna("").astype(str).str.strip()
    all_disc["report_nm"] = all_disc["report_nm"].fillna("").astype(str).str.strip()
    all_disc["flr_nm"] = all_disc.get("flr_nm", pd.Series(["-"] * len(all_disc))).fillna("-").astype(str).str.strip()
    listed = all_disc[all_disc["stock_code"].str.len() == 6]

    tender_df = listed[listed["report_nm"].str.contains("공개매수|자진상폐", na=False)]
    for _, r in tender_df.iterrows():
        sc = r["stock_code"]
        rcp = str(r["rcept_no"]).strip()
        if sc in seen_corps:
            continue
        seen_corps.add(sc)
        results.append({
            "stock_code": sc,
            "corp_name": r["corp_name"],
            "track_badge": "[⚡ 공개매수·상폐촉매]",
            "report_nm": r["report_nm"],
            "metric_summary": f"주체: {r['flr_nm']} · 공개매수/자진상폐 프리미엄 및 하방 안전마진 검증",
            "direction": "강한 상승 (매수가수렴)",
            "horizon": "T+1 ~ 공개매수 결제일",
            "est_win_rate": 83,
            "rcept_dt": str(r["rcept_dt"]),
            "naver_url": f"https://finance.naver.com/item/main.naver?code={sc}",
            "dart_url": f"https://dart.fss.or.kr/dsaf001/main.do?rcpNo={rcp}",
        })

    trigger_df = listed[listed["report_nm"].str.contains("대량보유|자기주식|소유상황", na=False)]
    checked = {}
    for _, r in trigger_df.iterrows():
        sc = r["stock_code"]
        cname = r["corp_name"]
        rep_nm = r["report_nm"]
        flr_nm = r["flr_nm"]
        rcp = str(r["rcept_no"]).strip()

        if sc in seen_corps:
            continue
        if EXCLUDE_SIMPLE and ("대량보유" in rep_nm) and ("약식" in rep_nm):
            continue
        if any(ex in flr_nm for ex in EXCLUDE_FUNDS) and ("대량보유" in rep_nm):
            continue

        if sc not in checked:
            if len(checked) >= max_eval:
                checked[sc] = (None, "", "")
            else:
                checked[sc] = evaluate_corp_hard_pass(sc, cname)
                if len(checked) % 10 == 0:
                    print(f"   ... 3-Track 평가 진행: {len(checked)}/{max_eval}개 종목", flush=True)
            time.sleep(0.08)

        t_name, m_sum, g_note = checked[sc]
        if t_name:
            seen_corps.add(sc)
            results.append({
                "stock_code": sc,
                "corp_name": cname,
                "track_badge": f"[{t_name} 돌파]",
                "report_nm": rep_nm,
                "metric_summary": f"{m_sum} ({g_note})",
                "direction": "강한 상승 (지배구조촉매)",
                "horizon": "1 ~ 6개월 (공개매수·환원 추적)",
                "est_win_rate": 76,
                "rcept_dt": str(r["rcept_dt"]),
                "naver_url": f"https://finance.naver.com/item/main.naver?code={sc}",
                "dart_url": f"https://dart.fss.or.kr/dsaf001/main.do?rcpNo={rcp}",
            })

    print(f"✅ 3-Track 스캔 완료: {len(results)}종목 돌파", flush=True)
    return results


# ==============================================================================
# 메인 스캐너: 당일 7대 시그널 + 30일 연쇄공시 + 3-Track 교차검증
# ==============================================================================
def scan_all_signals_v3(kst_now: datetime, is_realtime_mode: bool = True):
    today_str = kst_now.strftime("%Y-%m-%d")
    ymd_compact = kst_now.strftime("%Y%m%d")

    already_alerted = load_alerted_rcept_nos(today_str)
    updated_alerted = set(already_alerted)
    history_30d = load_30d_history(kst_now)

    watchlist_codes = {str(item.get("code", "")).strip() for item in WATCHLIST if item.get("code")}
    exclude_spac = RT_CFG.get("exclude_spac_and_reit", True)
    bearish_all = RT_CFG.get("alert_bearish_for_all_market", True)

    # 1) realtime 모드에서는 무거운 7일치 3-Track 스캔 생략 (scheduled에서만 실행)
    if not is_realtime_mode:
        track_hits = scan_3track_and_tender_offers(kst_now, lookback_days=CRITERIA.get("daily_scan_days", 5))
    else:
        print("⚡ [realtime] 3-Track 전체 스캔 생략 — 당일 신규 시그널만 초고속 스캔", flush=True)
        track_hits = []
    track_corp_map = {t["stock_code"]: t["track_badge"] for t in track_hits}

    # 2) 당일 전체 공시 스캔
    print(f"🔎 당일({today_str}) DART 전체 공시 조회 중...", flush=True)
    all_today = safe_dart_list(start=today_str, end=today_str)
    grouped_results = {g["group_id"]: [] for g in SIGNAL_GROUPS}

    if all_today.empty or not {"stock_code", "report_nm", "rcept_no"}.issubset(all_today.columns):
        print("ℹ️ 당일 조회된 공시 없음", flush=True)
        return grouped_results, track_hits

    print(f"📄 당일 조회된 공시 건수: {len(all_today)}건", flush=True)

    all_today["stock_code"] = all_today["stock_code"].fillna("").astype(str).str.strip()
    all_today["corp_code"] = all_today.get("corp_code", pd.Series([""] * len(all_today))).fillna("").astype(str).str.strip()
    all_today["corp_name"] = all_today["corp_name"].fillna("").astype(str).str.strip()
    all_today["report_nm"] = all_today["report_nm"].fillna("").astype(str).str.strip()
    all_today["flr_nm"] = all_today.get("flr_nm", pd.Series(["-"] * len(all_today))).fillna("-").astype(str).str.strip()

    listed = all_today[all_today["stock_code"].str.len() == 6]
    candidates = []
    seen_group_corp = set()

    for _, r in listed.iterrows():
        rno = str(r["rcept_no"]).strip()
        sc = r["stock_code"]
        ccode = r["corp_code"]
        cname = r["corp_name"]
        rnm = r["report_nm"]
        flr = r["flr_nm"]

        if not rno:
            continue
        if is_realtime_mode and rno in already_alerted:
            continue
        if exclude_spac and ("스팩" in cname or "리츠" in cname):
            continue
        if EXCLUDE_SIMPLE and ("대량보유" in rnm) and ("약식" in rnm):
            continue
        if any(ex in flr for ex in EXCLUDE_FUNDS) and ("대량보유" in rnm):
            continue

        matched_grp = None
        for grp in SIGNAL_GROUPS:
            if grp["regex"].search(rnm):
                matched_grp = grp
                break
        if not matched_grp:
            continue

        dedup_key = (matched_grp["group_id"], sc)
        if dedup_key in seen_group_corp:
            updated_alerted.add(rno)
            continue

        seen_group_corp.add(dedup_key)
        candidates.append({
            "rcept_no": rno,
            "stock_code": sc,
            "corp_code": ccode,
            "corp_name": cname,
            "report_nm": rnm,
            "rcept_dt": str(r.get("rcept_dt", today_str)),
            "group_cfg": matched_grp,
            "is_holding": sc in watchlist_codes,
        })

    print(f"🎯 시그널 후보 추출: {len(candidates)}건", flush=True)
    if not candidates:
        return grouped_results, track_hits

    unique_codes = list({c["stock_code"] for c in candidates})
    metrics_map = {}
    with ThreadPoolExecutor(max_workers=8) as ex:
        for sc, m in zip(unique_codes, ex.map(fetch_naver_stock_metrics, unique_codes)):
            metrics_map[sc] = m

    ts_map = {}
    with ThreadPoolExecutor(max_workers=8) as ex:
        futs = {ex.submit(extract_filing_timestamp, c["rcept_no"], c["rcept_dt"], kst_now): c["rcept_no"] for c in candidates}
        for fut, rno in futs.items():
            ts_map[rno] = fut.result()

    for c in candidates:
        rno = c["rcept_no"]
        sc = c["stock_code"]
        ccode = c["corp_code"]
        cname = c["corp_name"]
        grp = c["group_cfg"]
        m = metrics_map.get(sc, {})

        pat_info = inspect_disclosure_pattern(rno, ccode, ymd_compact, grp, c["report_nm"], m)
        time.sleep(0.05)
        if not pat_info.get("pass_filter", True):
            continue

        target_gid = pat_info["target_group_id"]
        target_cat = pat_info["target_category"]

        if target_cat == "BEARISH" and not bearish_all and not c["is_holding"]:
            continue

        seq = evaluate_sequential_synergy(sc, today_str, rno, target_cat, history_30d)
        track_bonus = 3.0 if (sc in track_corp_map and target_cat == "BULLISH") else 0.0
        sc_30 = score_stock_30pt(m, target_gid, bonus_score=(seq["bonus_score"] + track_bonus))

        est_wr = min(92, pat_info["est_win_rate"] + seq["win_rate_boost"] + (4 if track_bonus > 0 else 0))
        filed_dt_str = ts_map.get(rno, c["rcept_dt"])

        extra_notes = []
        if seq["note"]:
            extra_notes.append(seq["note"])
        if sc in track_corp_map:
            extra_notes.append(f"[3-Track 교차검증] {track_corp_map[sc]} 재무·지배구조 기준 동시 충족")

        full_rationale = pat_info["rationale"]
        if extra_notes:
            full_rationale = " / ".join(extra_notes) + " · " + full_rationale

        updated_alerted.add(rno)
        history_30d.setdefault(sc, [])
        if not any(e.get("rcept_no") == rno for e in history_30d[sc]):
            history_30d[sc].append({
                "date": today_str,
                "rcept_no": rno,
                "pattern": pat_info["pattern_code"],
                "category": target_cat,
            })

        grouped_results[target_gid].append({
            "stock_code": sc,
            "corp_name": cname,
            "naver_url": f"https://finance.naver.com/item/main.naver?code={sc}",
            "dart_url": f"https://dart.fss.or.kr/dsaf001/main.do?rcpNo={rno}",
            "report_nm": c["report_nm"],
            "detail_tag": pat_info["detail_tag"],
            "pattern_code": pat_info["pattern_code"],
            "filed_at": filed_dt_str,
            "direction": pat_info["direction"],
            "horizon": pat_info["horizon"],
            "est_win_rate": est_wr,
            "rationale": full_rationale,
            "is_holding": c["is_holding"],
            "has_synergy": seq["has_synergy"] or (sc in track_corp_map),
            "metrics": m,
            "scores": sc_30,
        })

    for gid in grouped_results:
        if gid == "GRP_BEARISH":
            grouped_results[gid].sort(key=lambda x: (x["is_holding"], x["est_win_rate"]), reverse=True)
        else:
            grouped_results[gid].sort(key=lambda x: x["scores"]["total_30"], reverse=True)

    save_30d_history(history_30d)
    if is_realtime_mode and any(grouped_results.values()):
        save_alerted_rcept_nos(today_str, updated_alerted)

    return grouped_results, track_hits


# ==============================================================================
# HTML 리포트 렌더링 (5색 팔레트 · 보유종목 하락 음영 · 3-Track 통합)
# ==============================================================================
def generate_table_guru_commentary(group_cfg: dict, rows: list) -> str:
    if not rows:
        return ""
    top_rows = rows[:3]
    highlights = []
    for r in top_rows:
        sc = r["scores"]
        m = r["metrics"]
        pbr_txt = f"PBR {m['pbr']:.2f}배" if m.get("pbr") is not None else "PBR N/A"
        per_txt = f"PER {m['per']:.1f}배" if m.get("per") is not None else "PER N/A"
        dy_txt = f"배당률 {m['div_yield']:.1f}%" if (m.get("div_yield") is not None and m["div_yield"] > 0) else ""
        sub_metrics = ", ".join([x for x in (pbr_txt, per_txt, dy_txt) if x])
        detail_part = f"({r['detail_tag']})" if r.get("detail_tag") else ""
        highlights.append(
            f"<b style='color:{C_BLUE};'>{html.escape(r['corp_name'])}({r['stock_code']})</b>"
            f"[총점 <b style='color:{C_GREEN};'>{sc['total_30']}점</b> · 승률 <b style='color:{C_PURPLE};'>{r['est_win_rate']}%</b>, {sub_metrics}] {detail_part}"
        )

    gid = group_cfg["group_id"]
    authors = group_cfg["guru_authors"]

    if gid == "GRP_BEARISH":
        return (
            f"<b style='color:{C_RED};'>[{authors} 리스크 경보 평가]</b> 금일 포착된 하락·희석 경보군은 {', '.join(highlights)}입니다. "
            f"김수현 저자(『101가지 진실』)와 찰리 멍거의 리스크 관리 원칙상 주주배정·채무상환 유증([P-07C]), 리픽싱 CB([P-07E]), 자사주 시장 처분([P-08A])은 "
            f"<span style='color:{C_RED};font-weight:bold;'>단기~중기(T+1~T+60) 지분 희석과 수급 이탈이 통계적으로 검증된 구간</span>이므로 신규 진입을 차단하고 보유 시 즉각 비중 축소를 권고합니다."
        )
    return (
        f"<b style='color:{C_PURPLE};'>[{authors} 평가]</b> 본 시그널군에서는 {', '.join(highlights)} 종목이 최상위 순위를 기록했습니다. "
        f"실전 승률 70% 이상을 확보하려면 <span style='color:{C_GREEN};font-weight:bold;'>총점 15점 이상(최우선 20점↑)</span> 종목에 한해 "
        f"공시 익일 시초가 급등(+4%↑) 추격을 피하고 표에 명시된 <span style='color:{C_PURPLE};font-weight:bold;'>유효 보유기간</span> 동안 분할 대응하는 전략이 유효합니다."
    )


def render_signal_group_table_html(group_cfg: dict, rows: list) -> str:
    if not rows:
        return ""

    h_color = group_cfg["header_color"]
    cat = group_cfg["category"]
    min_act = RT_CFG.get("min_actionable_score_30", 15.0)
    top_grd = RT_CFG.get("top_grade_score_30", 20.0)
    overheat_pct = RT_CFG.get("intraday_overheat_pct", 15.0)

    tr_html = ""
    for idx, r in enumerate(rows, 1):
        sc = r["scores"]
        m = r["metrics"]
        tot = sc["total_30"]
        is_hold = r.get("is_holding", False)

        if cat == "BEARISH":
            row_bg = BG_HELD_BEARISH if is_hold else BG_MKT_BEARISH
        elif r.get("has_synergy"):
            row_bg = BG_SYNERGY_ROW
        else:
            row_bg = "#ffffff"

        if cat == "BEARISH":
            grade_badge = (
                f"<span style='color:{C_RED};font-weight:bold;'>[🚨 보유종목 긴급 청산경보]</span>"
                if is_hold else f"<span style='color:{C_RED};font-weight:bold;'>[⚠️ 하락·희석 회피경보]</span>"
            )
            tot_color = C_RED
        else:
            if tot >= top_grd:
                grade_badge = f"<span style='color:{C_GREEN};font-weight:bold;'>[★ 최우선 매수검토]</span>"
                tot_color = C_GREEN
            elif tot >= min_act:
                grade_badge = f"<span style='color:{C_BLUE};font-weight:bold;'>[○ 유효 매수검토]</span>"
                tot_color = C_BLUE
            else:
                grade_badge = f"<span style='color:{C_RED};font-weight:bold;'>[⚠️ 저득점·관망]</span>"
                tot_color = C_RED

        dir_color = C_RED if ("하락" in r["direction"] or "희석" in r["direction"]) else (C_GREEN if "강한" in r["direction"] else C_PURPLE)

        price_str = f"{m['price']:,}원" if m.get("price") else "N/A"
        chg_val = m.get("chg_pct")
        overheat_tag = ""
        if chg_val is not None:
            chg_color = C_GREEN if chg_val > 0 else (C_RED if chg_val < 0 else C_BLACK)
            chg_str = f"<span style='color:{chg_color};font-weight:bold;'>({chg_val:+.2f}%)</span>"
            if cat != "BEARISH" and chg_val >= overheat_pct:
                overheat_tag = f"<br><span style='color:{C_RED};font-size:11px;font-weight:bold;'>[⚠️ 당일급등 추격금지]</span>"
        else:
            chg_str = ""

        hold_tag = f" <span style='color:{C_RED};font-weight:bold;'>[보유/관심]</span>" if is_hold else ""
        detail_badge = f" <span style='color:{C_BLUE};font-weight:bold;'>[{html.escape(r['detail_tag'])}]</span>" if r.get("detail_tag") else ""

        tr_html += f"""
        <tr style="background-color:{row_bg};">
            <td style="padding:8px; border:1px solid #111827; text-align:center; color:{C_BLACK}; font-weight:bold;">{idx}</td>
            <td style="padding:8px; border:1px solid #111827; white-space:nowrap;">
                <a href="{r['naver_url']}" target="_blank" style="color:{C_BLUE}; text-decoration:underline; font-weight:bold;">{html.escape(r['corp_name'])}({r['stock_code']})</a>{hold_tag}<br>
                <span style="color:{C_BLACK}; font-size:12px;">{price_str} {chg_str}</span>{overheat_tag}
            </td>
            <td style="padding:8px; border:1px solid #111827; white-space:nowrap;">
                <span style="color:{C_PURPLE}; font-weight:bold;">{html.escape(r['pattern_code'])}</span><br>
                <span style="color:{C_BLACK}; font-size:12px;">발표: <b style="color:{C_BLUE};">{html.escape(r['filed_at'])}</b></span>
            </td>
            <td style="padding:8px; border:1px solid #111827; text-align:center; white-space:nowrap;">
                <span style="color:{tot_color}; font-size:14px; font-weight:bold;">{tot:.1f} / 30점</span><br>
                <span style="color:{C_BLACK}; font-size:11.5px;">가치 <b style="color:{C_BLUE};">{sc['val_10']:.1f}</b> · 배당 <b style="color:{C_GREEN};">{sc['div_10']:.1f}</b> · 성장 <b style="color:{C_PURPLE};">{sc['gro_10']:.1f}</b></span><br>
                <span style="font-size:11px;">{grade_badge}</span>
            </td>
            <td style="padding:8px; border:1px solid #111827;">
                <a href="{r['dart_url']}" target="_blank" style="color:{C_BLUE}; text-decoration:underline; font-weight:bold;">{html.escape(r['report_nm'])}</a>{detail_badge}<br>
                <span style="color:{C_BLACK}; font-size:12px;">• {html.escape(r['rationale'])}</span>
            </td>
            <td style="padding:8px; border:1px solid #111827; white-space:nowrap;">
                <span style="color:{dir_color}; font-weight:bold;">{html.escape(r['direction'])}</span><br>
                <span style="color:{C_PURPLE}; font-size:12px; font-weight:bold;">기간: {html.escape(r['horizon'])}</span><br>
                <span style="color:{C_BLUE}; font-size:11.5px; font-weight:bold;">통계승률: {r['est_win_rate']}%</span>
            </td>
        </tr>
        """

    commentary_html = generate_table_guru_commentary(group_cfg, rows)

    return f"""
    <div style="margin-top:26px;">
        <h3 style="margin-bottom:8px; padding:8px 12px; background-color:{h_color}; color:#ffffff; border-radius:4px; font-size:15px;">
            {html.escape(group_cfg['title'])} — 총 {len(rows)}종목
        </h3>
        <table style="border-collapse:collapse; width:100%; font-size:13px; color:{C_BLACK};">
            <thead>
                <tr style="background-color:#f8fafc; color:{C_BLACK};">
                    <th style="padding:8px; border:1px solid #111827; width:4%;">순위</th>
                    <th style="padding:8px; border:1px solid #111827; width:16%;">종목명(네이버금융)</th>
                    <th style="padding:8px; border:1px solid #111827; width:20%;">확인 패턴 · 발표일시</th>
                    <th style="padding:8px; border:1px solid #111827; width:18%;">종목점수 · 실행등급</th>
                    <th style="padding:8px; border:1px solid #111827;">공시제목(DART) 및 연쇄·원문 판단근거</th>
                    <th style="padding:8px; border:1px solid #111827; width:16%;">방향성 · 유효기간 · 승률</th>
                </tr>
            </thead>
            <tbody>{tr_html}</tbody>
        </table>
        <div style="margin-top:6px; padding:10px 12px; background-color:#ffffff; border:1px solid {h_color}; border-left:4px solid {h_color}; font-size:12.5px; color:{C_BLACK}; line-height:1.55;">
            {commentary_html}
        </div>
    </div>
    """


def render_3track_summary_table_html(track_hits: list) -> str:
    if not track_hits:
        return ""
    tr_html = ""
    for idx, t in enumerate(track_hits, 1):
        tr_html += f"""
        <tr style="background-color:#ffffff;">
            <td style="padding:8px; border:1px solid #111827; text-align:center; font-weight:bold;">{idx}</td>
            <td style="padding:8px; border:1px solid #111827; white-space:nowrap;">
                <a href="{t['naver_url']}" target="_blank" style="color:{C_BLUE}; text-decoration:underline; font-weight:bold;">{html.escape(t['corp_name'])}({t['stock_code']})</a>
            </td>
            <td style="padding:8px; border:1px solid #111827; white-space:nowrap;">
                <span style="color:{C_PURPLE}; font-weight:bold;">{html.escape(t['track_badge'])}</span><br>
                <span style="color:{C_BLACK}; font-size:12px;">발표일: <b style="color:{C_BLUE};">{html.escape(t['rcept_dt'])}</b></span>
            </td>
            <td style="padding:8px; border:1px solid #111827;">
                <a href="{t['dart_url']}" target="_blank" style="color:{C_BLUE}; text-decoration:underline; font-weight:bold;">{html.escape(t['report_nm'])}</a><br>
                <span style="color:{C_BLACK}; font-size:12px;">• {html.escape(t['metric_summary'])}</span>
            </td>
            <td style="padding:8px; border:1px solid #111827; white-space:nowrap;">
                <span style="color:{C_GREEN}; font-weight:bold;">{html.escape(t['direction'])}</span><br>
                <span style="color:{C_PURPLE}; font-size:12px; font-weight:bold;">기간: {html.escape(t['horizon'])}</span><br>
                <span style="color:{C_BLUE}; font-size:11.5px; font-weight:bold;">통계승률: {t['est_win_rate']}%</span>
            </td>
        </tr>
        """
    return f"""
    <div style="margin-top:26px;">
        <h3 style="margin-bottom:8px; padding:8px 12px; background-color:{C_PURPLE}; color:#ffffff; border-radius:4px; font-size:15px;">
            [표 0] 기존 공개매수 · Track A(오너) · Track B(컨소시엄) · Track C(PEF주도) 엄격 돌파군 (최근 7일 누적 {len(track_hits)}종목)
        </h3>
        <table style="border-collapse:collapse; width:100%; font-size:13px; color:{C_BLACK};">
            <thead>
                <tr style="background-color:#f8fafc; color:{C_BLACK};">
                    <th style="padding:8px; border:1px solid #111827; width:4%;">순번</th>
                    <th style="padding:8px; border:1px solid #111827; width:17%;">종목명(네이버금융)</th>
                    <th style="padding:8px; border:1px solid #111827; width:19%;">돌파 트랙 · 발표일</th>
                    <th style="padding:8px; border:1px solid #111827;">공시제목(DART) 및 순현금·지배구조 돌파 수치</th>
                    <th style="padding:8px; border:1px solid #111827; width:17%;">방향성 · 유효기간 · 승률</th>
                </tr>
            </thead>
            <tbody>{tr_html}</tbody>
        </table>
    </div>
    """


def send_v3_email(grouped_results: dict, track_hits: list, kst_now: datetime, is_realtime_mode: bool):
    total_cnt = sum(len(v) for v in grouped_results.values())
    if is_realtime_mode and total_cnt == 0:
        print("ℹ️ 신규 포착 시그널 0건 — 수시 알람 메일을 발송하지 않고 종료합니다.", flush=True)
        return

    today_str = kst_now.strftime("%Y-%m-%d")
    time_str = kst_now.strftime("%H:%M")

    held_bearish = [r for r in grouped_results.get("GRP_BEARISH", []) if r.get("is_holding")]
    bull_items = [
        item for gid, rows in grouped_results.items() if gid != "GRP_BEARISH"
        for item in rows
    ]
    bull_items.sort(key=lambda x: x["scores"]["total_30"], reverse=True)

    if held_bearish:
        lead = held_bearish[0]
        subject = f"[🚨 보유종목 하락경보] {lead['corp_name']}({lead['stock_code']}) 외 총 {total_cnt}건 ({time_str} KST)"
    elif bull_items:
        lead = bull_items[0]
        extra_cnt = f" 외 {total_cnt - 1}건" if total_cnt > 1 else ""
        subject = f"[DART 시그널 포착] {lead['corp_name']}({lead['stock_code']} · {lead['scores']['total_30']}점){extra_cnt} ({time_str} KST)"
    else:
        bear_list = grouped_results.get("GRP_BEARISH", [])
        lead = bear_list[0] if bear_list else {"corp_name": "시장점검", "stock_code": "DART"}
        subject = f"[DART 하락·희석 경보] {lead['corp_name']}({lead['stock_code']}) 외 {total_cnt - 1}건 ({time_str} KST)"

    summary_cells = ""
    if track_hits:
        summary_cells += f"""
        <td style="padding:8px; border:1px solid #111827; text-align:center;">
            <div style="font-size:11.5px; color:{C_BLACK}; font-weight:bold;">공개매수·3-Track(7일)</div>
            <div style="font-size:16px; color:{C_PURPLE}; font-weight:bold; margin-top:3px;">{len(track_hits)}종목</div>
        </td>
        """
    for grp in SIGNAL_GROUPS:
        cnt = len(grouped_results.get(grp["group_id"], []))
        if cnt > 0:
            short_lbl = grp["title"].split("]")[1].split("시그널")[0].split("경보")[0].split("(")[0].strip()
            summary_cells += f"""
            <td style="padding:8px; border:1px solid #111827; text-align:center;">
                <div style="font-size:11.5px; color:{C_BLACK}; font-weight:bold;">{html.escape(short_lbl)}</div>
                <div style="font-size:16px; color:{grp['header_color']}; font-weight:bold; margin-top:3px;">{cnt}종목</div>
            </td>
            """

    track_html = render_3track_summary_table_html(track_hits)
    tables_html = ""
    ordered_groups = list(SIGNAL_GROUPS)
    if held_bearish:
        bear_grp = [g for g in ordered_groups if g["group_id"] == "GRP_BEARISH"]
        other_grps = [g for g in ordered_groups if g["group_id"] != "GRP_BEARISH"]
        ordered_groups = bear_grp + other_grps

    for grp in ordered_groups:
        rows = grouped_results.get(grp["group_id"], [])
        if rows:
            tables_html += render_signal_group_table_html(grp, rows)

    mode_badge = "수시 실시간 포착" if is_realtime_mode else get_run_slot_label(kst_now)
    full_html = f"""
    <div style="font-family:'Malgun Gothic', Arial, sans-serif; max-width:1150px; margin:0 auto; color:{C_BLACK};">
        <h2 style="color:{C_BLUE}; border-bottom:2px solid {C_BLUE}; padding-bottom:8px; margin-bottom:8px;">
            📊 [{today_str} {time_str} KST · {mode_badge}] DART 시그널 유형별 정밀 포착 리포트 (당일 {total_cnt}종목 · 3-Track {len(track_hits)}종목)
        </h2>
        <p style="font-size:13px; color:{C_BLACK}; margin-top:4px; line-height:1.55;">
- <b style="color:{C_BLUE};">종목명 클릭</b> → 네이버 금융 / <b style="color:{C_BLUE};">공시제목 클릭</b> → DART 원문<br>
- <b style="color:{C_GREEN};">실전 승률 필터:</b> 총점 <b style="color:{C_GREEN};">20점↑ 최우선</b> · <b style="color:{C_BLUE};">15점↑ 유효</b> · <b style="color:{C_RED};">15점 미만 관망</b> | <b style="color:{C_RED};">하락·희석 시그널은 붉은 음영(보유종목 진한 빨강)</b>으로 구분 표시됩니다.
        </p>
        <table style="border-collapse:collapse; width:100%; margin:10px 0;">
            <tr>{summary_cells}</tr>
        </table>
        {tables_html}
        {track_html}
    </div>
    """

    msg = MIMEMultipart("alternative")
    msg["Subject"] = Header(subject, "utf-8")
    msg["From"] = NAVER_USER
    msg["To"] = TO_EMAIL
    msg.attach(MIMEText(full_html, "html", "utf-8"))

    with smtplib.SMTP_SSL("smtp.naver.com", 465, timeout=20) as server:
        server.login(NAVER_USER, NAVER_PW)
        server.sendmail(NAVER_USER, TO_EMAIL, msg.as_string())
    print(f"✅ [{today_str} {time_str} KST · {mode_badge}] 네이버 메일 발송 완료!", flush=True)


if __name__ == "__main__":
    parser = argparse.ArgumentParser()
    parser.add_argument("--mode", choices=["realtime", "scheduled"], default="scheduled")
    args = parser.parse_args()

    kst_now = datetime.now(KST)
    is_rt = (args.mode == "realtime")
    grouped_hits, track_hits = scan_all_signals_v3(kst_now, is_realtime_mode=is_rt)
    save_latest_candidates(grouped_hits, track_hits, kst_now, mode=args.mode)
    send_v3_email(grouped_hits, track_hits, kst_now, is_realtime_mode=is_rt)
