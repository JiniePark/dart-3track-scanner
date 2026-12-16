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
dart = OpenDartReader(DART_API_KEY)

# ==============================================================================
# 5색 한정 팔레트 (빨강 · 파랑 · 검정 · 초록 · 보라)
# ==============================================================================
C_BLUE   = "#1d4ed8"  # 종목 링크, 핵심 수치, 총점
C_GREEN  = "#15803d"  # 강한 상승, 호재 시그널, 고득점(20점↑)
C_RED    = "#dc2626"  # 하락/희석 경계, 악재 경보, 저득점 경고
C_PURPLE = "#7e22ce"  # 패턴 번호([P-xx]), 유효기간, 구루/저자 평가 헤더
C_BLACK  = "#111827"  # 일반 텍스트 및 설명


def load_json_safe(filepath, default_data):
    if not os.path.exists(filepath):
        return default_data
    try:
        with open(filepath, "r", encoding="utf-8") as f:
            content = f.read().strip()
            return json.loads(content) if content else default_data
    except Exception as e:
        print(f"⚠️ {filepath} 읽기 예외로 기본값 적용: {e}")
        return default_data


DEFAULT_CRITERIA = {
    "daily_scan_days": 7,
    "max_corps_to_evaluate": 80,
    "require_positive_net_cash": True,
    "realtime_alert": {
        "min_contract_sales_ratio_pct": 10.0,
        "strong_contract_sales_ratio_pct": 20.0,
        "exclude_spac_and_reit": True,
        "alert_bearish_for_all_market": False,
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
# 시그널 유형별 그룹 & 패턴 번호([P-01]~[P-08]) 정의
# ==============================================================================
SIGNAL_GROUPS = [
    {
        "group_id": "GRP_BUYBACK",
        "title": "[표 1] 자사주 소각·취득 시그널 (영구 주당가치 상승 및 주주환원 실행)",
        "header_color": C_GREEN,
        "regex": re.compile(r"(주식소각결정|자기주식\s*취득\s*결정|자기주식취득신탁계약체결)"),
        "category": "BULLISH",
        "default_pattern": "[P-01B] 자사주 신탁·취득형",
        "default_direction": "강한 상승",
        "horizon": "T+1 ~ T+60 (중기 리레이팅)",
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
        "default_direction": "강한 상승",
        "horizon": "T+1 ~ T+20 (단기~1개월)",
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
        "default_direction": "상승 (PEAD 추세)",
        "horizon": "최소 6개월 이상 (실적성장주)",
        "default_rationale": "영업이익 급증 및 CAPA 증설이 중장기 이익 추정치 상향(PEAD)을 견인",
        "guru_authors": "최고민수 저자 · 필립 피셔 · 이래학 저자",
    },
    {
        "group_id": "GRP_STAKE_5PCT",
        "title": "[표 4] 공개매수 · 5% 대량보유(일반보고서·경영참여) 지배구조 시그널",
        "header_color": C_PURPLE,
        "regex": re.compile(r"(공개매수신고서|주식등의대량보유상황보고서\(일반\))"),
        "category": "BULLISH",
        "default_pattern": "[P-05B] 5% 일반보고·지분경쟁형",
        "default_direction": "상승 / 수급유입",
        "horizon": "T+1 ~ T+20 (지배구조 이벤트)",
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
        "default_direction": "상승 (하방경직)",
        "horizon": "T+1 ~ 배당기준일",
        "default_rationale": "현금배당 확정 및 기업가치제고 공시로 배당락 전후 기관·배당펀드 수급 유입",
        "guru_authors": "워렌 버핏 · 김수현 저자 · 이래학 저자",
    },
    {
        "group_id": "GRP_CONTEXT_MNA",
        "title": "[표 6] 유상증자 · CB · 최대주주변경 (제3자배정 호재 vs 희석 악재 맥락 판독)",
        "header_color": C_PURPLE,
        "regex": re.compile(r"(유상증자결정|전환사채권발행결정|신주인수권부사채권발행결정|최대주주변경)"),
        "category": "CONTEXT",
        "default_pattern": "[P-07C] 자본·지배구조 변동 맥락형",
        "default_direction": "조건부 분기 (호재/악재)",
        "horizon": "T+1 ~ T+60 (기타사항 확인)",
        "default_rationale": "제3자배정(SI)·PEF 인수는 호재 반전, 주주배정·리픽싱 메자닌은 희석 경계",
        "guru_authors": "최고민수 저자 · 김수현 저자 · 찰리 멍거",
    },
    {
        "group_id": "GRP_BEARISH",
        "title": "[표 7] 자사주 처분 · 전환청구 오버행 · 중대 악재 경보 (보유종목 긴급 점검)",
        "header_color": C_RED,
        "regex": re.compile(r"(자기주식처분결정|전환청구권행사|신주인수권행사|횡령ㆍ배임혐의발생|영업정지|회생절차개시신청|감사의견비적정|불성실공시법인지정)"),
        "category": "BEARISH",
        "default_pattern": "[P-08] 물량출회·오버행·악재 경보형",
        "default_direction": "하락 / 희석 위험",
        "horizon": "즉시 회피 / 매도 검토",
        "default_rationale": "자사주 시장 처분 및 대규모 전환물량 상장에 따른 수급 압박·가치 훼손 경계",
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
        print(f"⚠️ DART 조회 예외 무시 ({args}, {kwargs}): {e}")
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
# 네이버 금융 실시간 지표 수집 & 30점 만점(가치10 · 배당10 · 성장10) 평가 엔진
# ==============================================================================
def fetch_naver_stock_metrics(code: str) -> dict:
    """
    네이버 금융 모바일 API로 현재가, PER, PBR, 시가배당률, ROE, 매출/이익 성장률 수집
    """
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
        b = requests.get(f"https://m.stock.naver.com/api/stock/{code}/basic", headers=headers, timeout=6).json()
        p = parse_clean_float(b.get("closePrice"))
        if p and p > 0:
            out["price"] = int(p)
        out["chg_pct"] = parse_clean_float(b.get("fluctuationsRatio"))
    except Exception:
        pass

    dps_fallback = None
    try:
        integ = requests.get(f"https://m.stock.naver.com/api/stock/{code}/integration", headers=headers, timeout=6).json()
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

        # 최근 연간/분기 재무추이에서 ROE 및 매출·영업이익 성장률 보완 추출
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


def score_stock_30pt(metrics: dict, signal_group_id: str = "") -> dict:
    """
    [가치주 10점 + 배당주 10점 + 성장주 10점 = 총점 30점 만점]
    - 가치주(10점): PBR(5.0점, 자본잠식<=0 자동 0점) + PER(5.0점)
    - 배당주(10점): 시가배당률(8.0점) + 주주환원 촉매 보너스(2.0점)
    - 성장주(10점): ROE(5.0점, >40% 캡 적용) + 매출/영업이익 성장률(5.0점)
    """
    pbr = metrics.get("pbr")
    per = metrics.get("per")
    dy = metrics.get("div_yield")
    roe = metrics.get("roe")
    rev_g = metrics.get("rev_growth")
    op_g = metrics.get("op_growth")

    # 1. 가치주 관점 (10점)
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

    # 2. 배당주 관점 (10점)
    eff_dy = min(15.0, dy) if (dy is not None and dy > 0) else 0.0
    s_dy = min(8.0, eff_dy * 1.25)
    s_ret_bonus = 2.0 if signal_group_id in ("GRP_BUYBACK", "GRP_DIV_VALUEUP") else (0.5 if eff_dy > 0 else 0.0)
    div_10 = round(min(10.0, s_dy + s_ret_bonus), 1)

    # 3. 성장주 관점 (10점)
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

    total_30 = round(val_10 + div_10 + gro_10, 1)
    return {
        "val_10": val_10,
        "div_10": div_10,
        "gro_10": gro_10,
        "total_30": total_30,
    }


# ==============================================================================
# 공시 원문 파싱: 발표 시각(YYYY-MM-DD HH:MM) & 패턴별 세부 수치/판단 근거 추출
# ==============================================================================
def extract_filing_timestamp(rcept_no: str, fallback_date: str) -> str:
    """
    DART 접수 원문 페이지(main.do)에서 실제 공시 발표 날짜·시간(YYYY-MM-DD HH:MM) 추출
    """
    f_date = fallback_date
    if len(f_date) == 8 and f_date.isdigit():
        f_date = f"{f_date[:4]}-{f_date[4:6]}-{f_date[6:8]}"
    try:
        resp = requests.get(
            f"https://dart.fss.or.kr/dsaf001/main.do?rcpNo={rcept_no}",
            headers={"User-Agent": "Mozilla/5.0"},
            timeout=5,
        )
        if resp.status_code == 200:
            m = re.search(r"(20\d{2})[.\-/](\d{2})[.\-/](\d{2})\s+(\d{2}:\d{2})", resp.text)
            if m:
                return f"{m.group(1)}-{m.group(2)}-{m.group(3)} {m.group(4)}"
    except Exception:
        pass
    return f"{f_date} (장중/마감 공시)"


def inspect_disclosure_pattern(rcept_no: str, group_cfg: dict, report_nm: str, stock_metrics: dict) -> dict:
    """
    공시 본문과 종목 재무 지표를 결합하여 패턴 번호([P-xx]) 및 구체적 판단 근거 생성
    """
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
        "pattern_code": group_cfg["default_pattern"],
        "direction": group_cfg["default_direction"],
        "horizon": group_cfg["horizon"],
        "detail_tag": "",
        "rationale": group_cfg["default_rationale"] + val_summary,
    }

    try:
        raw_doc = dart.document(rcept_no)
        clean_txt = re.sub(r"\s+", " ", re.sub(r"<[^>]+>", " ", str(raw_doc or "")))

        if gid == "GRP_BUYBACK":
            if "소각" in report_nm or "소각" in clean_txt:
                res["pattern_code"] = "[P-01A] 자사주 영구소각형"
                res["direction"] = "강한 상승 (영구소각)"
                res["detail_tag"] = "소각 목적 확정"
                res["rationale"] = f"단순 신탁이 아닌 유통주식수 영구 소각 공시로 EPS·ROE 즉각 개선{val_summary}"
            else:
                res["pattern_code"] = "[P-01B] 자사주 신탁·취득형"
                res["detail_tag"] = "자사주 취득/신탁"
                res["rationale"] = f"자사주 직접·신탁 매입으로 하방 경직성 확보 및 추후 소각 여력 보유{val_summary}"

        elif gid == "GRP_CONTRACT":
            m = re.search(r"매출액\s*대비\s*\(?%?\)?\s*[:：]?\s*([0-9]+(?:\.[0-9]+)?)", clean_txt)
            if m:
                ratio = float(m.group(1))
                min_rt = RT_CFG.get("min_contract_sales_ratio_pct", 10.0)
                strong_rt = RT_CFG.get("strong_contract_sales_ratio_pct", 20.0)
                if ratio < min_rt:
                    res["pass_filter"] = False
                    return res
                if ratio >= strong_rt:
                    res["pattern_code"] = "[P-02A] 초대형 수주(20%↑)형"
                    res["direction"] = "강한 상승 (어닝모멘텀)"
                    res["detail_tag"] = f"매출 대비 {ratio:.1f}% (20%↑)"
                    res["rationale"] = f"연매출의 {ratio:.1f}%에 달하는 초대형 수주로 차기 분기 실적 점프 확실시{val_summary}"
                else:
                    res["pattern_code"] = "[P-02B] 유효 수주(10%↑)형"
                    res["detail_tag"] = f"매출 대비 {ratio:.1f}% (10%↑)"
                    res["rationale"] = f"연매출 10% 이상({ratio:.1f}%) 본업 수주 공시로 단기 20거래일 수급 유입 기대{val_summary}"

        elif gid == "GRP_EARNINGS_CAPEX":
            if "시설" in report_nm or "유형자산" in report_nm:
                res["pattern_code"] = "[P-04] 설비투자·CAPA 증설형"
                res["horizon"] = "T+20 ~ T+60 (1~3개월)"
                res["detail_tag"] = "생산능력 확장 투자"
                res["rationale"] = f"신규 설비 증설에 따른 중기 매출 외형 성장 및 영업레버리지 확대{val_summary}"
            else:
                if "적자전환" in clean_txt or "적자지속" in clean_txt:
                    res["pass_filter"] = False
                    return res
                res["pattern_code"] = "[P-03] 잠정실적·손익 30%↑형"
                res["detail_tag"] = "이익 급증·흑자전환"
                res["rationale"] = f"손익구조 30%(15%) 이상 개선 공시로 최소 6개월 실적 추세(PEAD) 진입{val_summary}"

        elif gid == "GRP_STAKE_5PCT":
            if "공개매수" in report_nm:
                res["pattern_code"] = "[P-05A] 공개매수 프리미엄형"
                res["direction"] = "강한 상승 (매수가수렴)"
                res["detail_tag"] = "공개매수 공시"
                res["rationale"] = f"공개매수 단가 기준 하방 안전마진 확보 및 지배구조 개편 프리미엄 발생{val_summary}"
            else:
                res["pattern_code"] = "[P-05B] 5% 일반보고·경영참여형"
                res["detail_tag"] = "일반보고서(경영참여)"
                res["rationale"] = f"단순투자가 아닌 경영권 영향 목적 5% 일반보고로 지분 경쟁·환원 압력 부각{val_summary}"

        elif gid == "GRP_DIV_VALUEUP":
            if "기업가치제고" in report_nm:
                res["pattern_code"] = "[P-06A] 기업가치제고(밸류업)형"
                res["detail_tag"] = "밸류업 본공시·예고"
                res["rationale"] = f"ROE 목표 및 주주환원율 상향 로드맵 제시로 저PBR 디스카운트 해소 기대{val_summary}"
            else:
                res["pattern_code"] = "[P-06B] 현금배당 확정·증액형"
                res["detail_tag"] = "현금배당 결정"
                res["rationale"] = f"배당금 확정 공시로 배당기준일까지 안정적 배당수익률 확보{val_summary}"

        elif gid == "GRP_CONTEXT_MNA":
            if "제3자배정" in report_nm or "제3자배정" in clean_txt:
                res["pattern_code"] = "[P-07A] 제3자배정 SI·전략유입형"
                res["direction"] = "조건부 상승 (제3자배정)"
                res["detail_tag"] = "제3자배정 유상증자"
                res["rationale"] = f"일반공모가 아닌 제3자배정 방식으로 전략적 투자자(SI) 자금 유입 및 시너지 기대{val_summary}"
            elif "사모" in clean_txt or "PEF" in clean_txt or "파트너스" in clean_txt:
                res["pattern_code"] = "[P-07B] PEF·경영권 인수형"
                res["direction"] = "조건부 상승 (PEF인수)"
                res["detail_tag"] = "PEF/사모펀드 연관"
                res["rationale"] = f"사모펀드(PEF) 경영권 참여로 지배구조 개선 및 기업가치 제고 드라이브 기대{val_summary}"
            elif "주주배정" in clean_txt or "리픽싱" in clean_txt or "전환가액의 조정" in clean_txt:
                res["pattern_code"] = "[P-07C] 주주배정·리픽싱 희석형"
                res["direction"] = "하락 경계 (지분희석)"
                res["detail_tag"] = "희석·리픽싱 주의"
                res["rationale"] = f"주주배정 유증 또는 전환가 조정(리픽싱) 조항 포함으로 기존 주주 희석 경계{val_summary}"
            else:
                res["pattern_code"] = "[P-07D] 최대주주·자본변동 확인형"
                res["detail_tag"] = "기타사항 인수주체 검증"
                res["rationale"] = f"공시 하단 '기타 투자판단에 참고할 사항'에서 인수 주체 자본력 및 자금용도 검증 필요{val_summary}"

        elif gid == "GRP_BEARISH":
            if "자기주식처분" in report_nm:
                res["pattern_code"] = "[P-08A] 자사주 시장처분 물량형"
                res["detail_tag"] = "자사주 처분 공시"
                res["rationale"] = f"소각이 아닌 자사주 처분은 유통물량 증가로 단기 수급 압박 유발{val_summary}"
            elif "전환청구" in report_nm or "신주인수권행사" in report_nm:
                res["pattern_code"] = "[P-08B] CB·BW 전환 물량폭탄형"
                res["detail_tag"] = "전환청구 물량 출회"
                res["rationale"] = f"메자닌 주식 전환 청구로 신주 상장일 전후 매도 물량(오버행) 출회 경계{val_summary}"
            else:
                res["pattern_code"] = "[P-08C] 중대 경영·상폐 리스크형"
                res["detail_tag"] = "긴급 리스크 경보"
                res["rationale"] = f"영업정지·감사의견·불성실공시 등 기업가치 훼손 사유 발생으로 즉시 회피 권고{val_summary}"

    except Exception:
        pass

    return res


def scan_realtime_book_signals(today_str: str, is_realtime_mode: bool = True) -> dict:
    """
    당일 공시를 7대 시그널 유형별로 분류하고, 종목별 30점 만점 평가 및 발표시각·근거를 결합
    - 동일 종목이 같은 시그널 유형 내에서 [기재정정] 포함 복수 공시 시 최신 1건으로 통합
    """
    already_alerted = load_alerted_rcept_nos(today_str)
    updated_alerted = set(already_alerted)
    watchlist_codes = {str(item.get("code", "")).strip() for item in WATCHLIST if item.get("code")}
    exclude_spac = RT_CFG.get("exclude_spac_and_reit", True)
    bearish_all = RT_CFG.get("alert_bearish_for_all_market", False)

    all_today = safe_dart_list(start=today_str, end=today_str)
    grouped_results = {g["group_id"]: [] for g in SIGNAL_GROUPS}
    if all_today.empty or not {"stock_code", "report_nm", "rcept_no"}.issubset(all_today.columns):
        return grouped_results

    all_today["stock_code"] = all_today["stock_code"].fillna("").astype(str).str.strip()
    all_today["corp_name"] = all_today["corp_name"].fillna("").astype(str).str.strip()
    all_today["report_nm"] = all_today["report_nm"].fillna("").astype(str).str.strip()
    all_today["flr_nm"] = all_today.get("flr_nm", pd.Series(["-"] * len(all_today))).fillna("-").astype(str).str.strip()

    listed = all_today[all_today["stock_code"].str.len() == 6]
    candidates = []
    seen_group_corp = set()

    for _, r in listed.iterrows():
        rno = str(r["rcept_no"]).strip()
        sc = r["stock_code"]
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

        is_holding = sc in watchlist_codes
        if matched_grp["category"] == "BEARISH" and not bearish_all and not is_holding:
            continue

        # 동일 시그널 그룹 내 동일 종목 중복([기재정정] 등)은 최신 공시 우선 1건으로 통합
        dedup_key = (matched_grp["group_id"], sc)
        if dedup_key in seen_group_corp:
            updated_alerted.add(rno)
            continue

        seen_group_corp.add(dedup_key)
        candidates.append({
            "rcept_no": rno,
            "stock_code": sc,
            "corp_name": cname,
            "report_nm": rnm,
            "rcept_dt": str(r.get("rcept_dt", today_str)),
            "group_cfg": matched_grp,
            "is_holding": is_holding,
        })

    if not candidates:
        return grouped_results

    # 후보 종목들의 네이버 금융 실시간 지표 & 공시 발표 시각 병렬 수집
    unique_codes = list({c["stock_code"] for c in candidates})
    metrics_map = {}
    with ThreadPoolExecutor(max_workers=10) as ex:
        for sc, m in zip(unique_codes, ex.map(fetch_naver_stock_metrics, unique_codes)):
            metrics_map[sc] = m

    ts_map = {}
    with ThreadPoolExecutor(max_workers=10) as ex:
        futs = {ex.submit(extract_filing_timestamp, c["rcept_no"], c["rcept_dt"]): c["rcept_no"] for c in candidates}
        for rno, fut in futs.items():
            pass
        for fut, rno in [(f, r) for f, r in zip(futs.keys(), futs.values())]:
            ts_map[rno] = fut.result()

    for c in candidates:
        rno = c["rcept_no"]
        sc = c["stock_code"]
        cname = c["corp_name"]
        grp = c["group_cfg"]
        m = metrics_map.get(sc, {})

        pat_info = inspect_disclosure_pattern(rno, grp, c["report_nm"], m)
        time.sleep(0.06)
        if not pat_info.get("pass_filter", True):
            continue

        updated_alerted.add(rno)
        sc_30 = score_stock_30pt(m, grp["group_id"])
        filed_dt_str = ts_map.get(rno, c["rcept_dt"])

        grouped_results[grp["group_id"]].append({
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
            "rationale": pat_info["rationale"],
            "is_holding": c["is_holding"],
            "metrics": m,
            "scores": sc_30,
        })

    # 각 시그널 표 내부를 총점(30점 만점) 내림차순으로 정렬
    for gid in grouped_results:
        grouped_results[gid].sort(key=lambda x: x["scores"]["total_30"], reverse=True)

    if is_realtime_mode and any(grouped_results.values()):
        save_alerted_rcept_nos(today_str, updated_alerted)

    return grouped_results


def generate_table_guru_commentary(group_cfg: dict, rows: list) -> str:
    """
    각 시그널 표별로 주목할 상위 종목(Top 1~3)과 실제 점수·수치를 근거로 구루 및 저자 평가 생성
    """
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
        roe_txt = f"ROE {m['roe']:.1f}%" if m.get("roe") is not None else ""
        sub_metrics = ", ".join([x for x in (pbr_txt, per_txt, dy_txt, roe_txt) if x])
        detail_part = f"({r['detail_tag']})" if r.get("detail_tag") else ""
        highlights.append(
            f"<b style='color:{C_BLUE};'>{html.escape(r['corp_name'])}({r['stock_code']})</b>"
            f"[총점 <b style='color:{C_GREEN};'>{sc['total_30']}점</b>: 가치 {sc['val_10']}·배당 {sc['div_10']}·성장 {sc['gro_10']}, {sub_metrics}] {detail_part}"
        )

    gid = group_cfg["group_id"]
    authors = group_cfg["guru_authors"]

    if gid == "GRP_BUYBACK":
        insight = (
            f"<b>[{authors} 평가]</b> 이번 자사주 그룹에서는 {', '.join(highlights)} 종목이 최상위 점수를 기록했습니다. "
            f"단융핑과 워렌 버핏의 원칙상 단순 신탁보다 <span style='color:{C_GREEN};font-weight:bold;'>'주식소각결정([P-01A])'</span>이 명시된 저PBR 종목일수록 "
            f"유통주식수 영구 감소에 따른 EPS 복리 상승 효과가 T+1~T+60 구간 동안 가장 강력하게 발현됩니다."
        )
    elif gid == "GRP_CONTRACT":
        insight = (
            f"<b>[{authors} 평가]</b> 수주 공시군 중 주목할 핵심 종목은 {', '.join(highlights)}입니다. "
            f"최고민수·이래학 저자의 실전 기준에 따라 최근 연매출 대비 <span style='color:{C_BLUE};font-weight:bold;'>20% 이상 초대형 수주([P-02A])</span>와 "
            f"가치·성장 균형 점수가 높은 종목은 공시 직후 단기 20거래일(T+20) 내 기관 수급 유입과 차기 분기 영업레버리지 확대로 직결됩니다."
        )
    elif gid == "GRP_EARNINGS_CAPEX":
        insight = (
            f"<b>[{authors} 평가]</b> 실적·증설 트랙에서는 {', '.join(highlights)} 종목을 최우선으로 추적해야 합니다. "
            f"최고민수 저자가 강조한 대로 손익구조 30%(15%) 이상 개선([P-03])과 CAPA 증설([P-04])이 저평가 멀티플과 결합될 경우 "
            f"단기 차익실현을 넘어 <span style='color:{C_PURPLE};font-weight:bold;'>최소 6개월 이상 보유하는 PEAD 실적 추세주</span>로 격상할 근거가 충분합니다."
        )
    elif gid == "GRP_STAKE_5PCT":
        insight = (
            f"<b>[{authors} 평가]</b> 지배구조·수급 이벤트에서는 {', '.join(highlights)} 종목이 돋보입니다. "
            f"이래학 저자의 5% 공시 판독법상 단순투자가 아닌 <span style='color:{C_PURPLE};font-weight:bold;'>경영권 영향 목적의 일반보고서([P-05B])</span>는 "
            f"향후 추가 장내매수, 주주제안, 자사주 소각 압력으로 이어질 가능성이 높아 T+20 구간 집중 모니터링이 유효합니다."
        )
    elif gid == "GRP_DIV_VALUEUP":
        insight = (
            f"<b>[{authors} 평가]</b> 배당·밸류업 그룹에서는 {', '.join(highlights)} 종목이 안전마진과 현금흐름 측면에서 우수합니다. "
            f"워렌 버핏과 김수현 저자의 관점에서 실질 배당수익률과 저PBR이 뒷받침된 밸류업([P-06A])·현금배당([P-06B]) 종목은 "
            f"시장 변동성 확대 국면에서도 배당기준일까지 강력한 하방 경직성을 제공합니다."
        )
    elif gid == "GRP_CONTEXT_MNA":
        insight = (
            f"<b>[{authors} 평가]</b> 자본조달·지배구조 변동군에서는 {', '.join(highlights)} 종목의 세부 조건을 반드시 구분해야 합니다. "
            f"최고민수·김수현 저자의 경고대로 <span style='color:{C_GREEN};font-weight:bold;'>제3자배정([P-07A])·PEF 인수([P-07B])</span>는 전략적 시너지 호재인 반면, "
            f"<span style='color:{C_RED};font-weight:bold;'>주주배정·리픽싱 메자닌([P-07C])</span>은 기존 주주 희석 리스크이므로 공시 하단 '기타사항'의 납입 주체를 최종 검증하십시오."
        )
    else:
        insight = (
            f"<b>[{authors} 평가]</b> 리스크 경보군에서 {', '.join(highlights)} 종목의 오버행·처분 공시가 포착되었습니다. "
            f"김수현 저자(『101가지 진실』)와 찰리 멍거의 리스크 관리 원칙에 따라 자사주 시장 처분([P-08A])과 전환청구 물량 출회([P-08B])는 "
            f"<span style='color:{C_RED};font-weight:bold;'>단기 수급 악화 및 주당가치 희석</span>을 유발하므로 신규 진입을 차단하고 보유 비중 축소를 검토해야 합니다."
        )

    return insight


def render_signal_group_table_html(group_cfg: dict, rows: list) -> str:
    if not rows:
        return ""

    h_color = group_cfg["header_color"]
    cat = group_cfg["category"]
    tr_html = ""

    for idx, r in enumerate(rows, 1):
        sc = r["scores"]
        m = r["metrics"]
        tot = sc["total_30"]
        tot_color = C_RED if cat == "BEARISH" else (C_GREEN if tot >= 18.0 else C_BLUE)
        dir_color = C_RED if ("하락" in r["direction"] or "희석" in r["direction"]) else (C_GREEN if "강한" in r["direction"] else C_PURPLE)

        price_str = f"{m['price']:,}원" if m.get("price") else "N/A"
        chg_val = m.get("chg_pct")
        if chg_val is not None:
            chg_color = C_GREEN if chg_val > 0 else (C_RED if chg_val < 0 else C_BLACK)
            chg_str = f"<span style='color:{chg_color};font-weight:bold;'>({chg_val:+.2f}%)</span>"
        else:
            chg_str = ""

        hold_tag = f" <span style='color:{C_RED};font-weight:bold;'>[보유/관심]</span>" if r.get("is_holding") else ""
        detail_badge = f" <span style='color:{C_BLUE};font-weight:bold;'>[{html.escape(r['detail_tag'])}]</span>" if r.get("detail_tag") else ""

        tr_html += f"""
        <tr style="background-color:#ffffff;">
            <td style="padding:8px; border:1px solid #111827; text-align:center; color:{C_BLACK}; font-weight:bold;">{idx}</td>
            <td style="padding:8px; border:1px solid #111827; white-space:nowrap;">
                <a href="{r['naver_url']}" target="_blank" style="color:{C_BLUE}; text-decoration:underline; font-weight:bold;">{html.escape(r['corp_name'])}({r['stock_code']})</a>{hold_tag}<br>
                <span style="color:{C_BLACK}; font-size:12px;">{price_str} {chg_str}</span>
            </td>
            <td style="padding:8px; border:1px solid #111827; white-space:nowrap;">
                <span style="color:{C_PURPLE}; font-weight:bold;">{html.escape(r['pattern_code'])}</span><br>
                <span style="color:{C_BLACK}; font-size:12px;">발표: <b style="color:{C_BLUE};">{html.escape(r['filed_at'])}</b></span>
            </td>
            <td style="padding:8px; border:1px solid #111827; text-align:center; white-space:nowrap;">
                <span style="color:{tot_color}; font-size:14px; font-weight:bold;">{tot:.1f} / 30점</span><br>
                <span style="color:{C_BLACK}; font-size:11.5px;">가치 <b style="color:{C_BLUE};">{sc['val_10']:.1f}</b> · 배당 <b style="color:{C_GREEN};">{sc['div_10']:.1f}</b> · 성장 <b style="color:{C_PURPLE};">{sc['gro_10']:.1f}</b></span>
            </td>
            <td style="padding:8px; border:1px solid #111827;">
                <a href="{r['dart_url']}" target="_blank" style="color:{C_BLUE}; text-decoration:underline; font-weight:bold;">{html.escape(r['report_nm'])}</a>{detail_badge}<br>
                <span style="color:{C_BLACK}; font-size:12px;">• {html.escape(r['rationale'])}</span>
            </td>
            <td style="padding:8px; border:1px solid #111827; white-space:nowrap;">
                <span style="color:{dir_color}; font-weight:bold;">{html.escape(r['direction'])}</span><br>
                <span style="color:{C_PURPLE}; font-size:12px; font-weight:bold;">{html.escape(r['horizon'])}</span>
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
                    <th style="padding:8px; border:1px solid #111827; width:17%;">종목점수 (가치/배당/성장)</th>
                    <th style="padding:8px; border:1px solid #111827;">공시제목(DART) 및 패턴 판단 근거</th>
                    <th style="padding:8px; border:1px solid #111827; width:15%;">방향성 · 유효기간</th>
                </tr>
            </thead>
            <tbody>{tr_html}</tbody>
        </table>
        <div style="margin-top:6px; padding:10px 12px; background-color:#ffffff; border:1px solid {C_PURPLE}; border-left:4px solid {C_PURPLE}; font-size:12.5px; color:{C_BLACK}; line-height:1.55;">
            {commentary_html}
        </div>
    </div>
    """


def send_realtime_alert_email(grouped_results: dict, kst_now: datetime):
    total_cnt = sum(len(v) for v in grouped_results.values())
    if total_cnt == 0:
        print("ℹ️ 신규 포착 시그널 0건 — 수시 알람 메일을 발송하지 않고 종료합니다.")
        return

    # 전체 포착 종목 중 최고점 종목을 메일 제목 대표 종목으로 선정
    all_items = [item for rows in grouped_results.values() for item in rows]
    all_items.sort(key=lambda x: x["scores"]["total_30"], reverse=True)
    lead = all_items[0]

    today_str = kst_now.strftime("%Y-%m-%d")
    time_str = kst_now.strftime("%H:%M")
    extra_cnt = f" 외 {total_cnt - 1}건" if total_cnt > 1 else ""
    subject = f"[DART 시그널 포착] {lead['corp_name']}({lead['stock_code']} · {lead['scores']['total_30']}점){extra_cnt} ({time_str} KST)"

    # 상단 요약 배지 표 (5색 한정)
    summary_cells = ""
    for grp in SIGNAL_GROUPS:
        cnt = len(grouped_results.get(grp["group_id"], []))
        if cnt > 0:
            short_lbl = grp["title"].split("]")[1].split("시그널")[0].split("(")[0].strip()
            summary_cells += f"""
            <td style="padding:8px; border:1px solid #111827; text-align:center;">
                <div style="font-size:11.5px; color:{C_BLACK}; font-weight:bold;">{html.escape(short_lbl)}</div>
                <div style="font-size:16px; color:{grp['header_color']}; font-weight:bold; margin-top:3px;">{cnt}종목</div>
            </td>
            """

    tables_html = ""
    for grp in SIGNAL_GROUPS:
        rows = grouped_results.get(grp["group_id"], [])
        if rows:
            tables_html += render_signal_group_table_html(grp, rows)

    full_html = f"""
    <div style="font-family:'Malgun Gothic', Arial, sans-serif; max-width:1120px; margin:0 auto; color:{C_BLACK};">
        <h2 style="color:{C_BLUE}; border-bottom:2px solid {C_BLUE}; padding-bottom:8px; margin-bottom:8px;">
            📊 [{today_str} {time_str} KST] DART 시그널 유형별 정밀 포착 리포트 (총 {total_cnt}종목)
        </h2>
        <p style="font-size:13px; color:{C_BLACK}; margin-top:4px; line-height:1.5;">
            • <b style="color:{C_BLUE};">종목명 클릭</b> 시 네이버 금융 종목정보로 이동하며, <b style="color:{C_BLUE};">공시제목 클릭</b> 시 DART 전자공시 원문으로 이동합니다.<br>
            • <b style="color:{C_PURPLE};">종목점수(30점 만점)</b>는 <b style="color:{C_BLUE};">가치주(PBR·PER 10점)</b> + <b style="color:{C_GREEN};">배당주(배당률·환원 10점)</b> + <b style="color:{C_PURPLE};">성장주(ROE·이익성장 10점)</b> 합산 기준입니다.
        </p>
        <table style="border-collapse:collapse; width:100%; margin:10px 0;">
            <tr>{summary_cells}</tr>
        </table>
        {tables_html}
    </div>
    """

    msg = MIMEMultipart("alternative")
    msg["Subject"] = Header(subject, "utf-8")
    msg["From"] = NAVER_USER
    msg["To"] = TO_EMAIL
    msg.attach(MIMEText(full_html, "html", "utf-8"))

    with smtplib.SMTP_SSL("smtp.naver.com", 465) as server:
        server.login(NAVER_USER, NAVER_PW)
        server.sendmail(NAVER_USER, TO_EMAIL, msg.as_string())
    print(f"✅ [{today_str} {time_str} KST] 시그널 유형별 포착 리포트 {total_cnt}종목 메일 발송 완료!")


# ==============================================================================
# 기존 Track A / B / C 정기 엄격 돌파 엔진 (정기 브리핑 모드 유지)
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


def classify_strict_urgent(report_nm, flr_nm):
    if "공개매수" in report_nm:
        return "즉시 공개매수·차익 검토", f"{report_nm} (주체: {flr_nm})", "클라만·버핏: 공개매수 촉매 및 하방 안전마진 점검"
    if "자기주식" in report_nm and ("소각" in report_nm or "취득" in report_nm):
        return "자사주 촉매 진입 검토", f"{report_nm} (주체: {flr_nm})", "멍거·단융핑: 주식수 감소·주주환원 실행력 확인"
    if "자진상폐" in report_nm or ("상장폐지" in report_nm and "자진" in report_nm):
        return "자진상폐 프리미엄 검토", f"{report_nm} (주체: {flr_nm})", "클라만: 상폐 매수가·수렴 스프레드 검증"
    return None, None, None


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

    if (
        fund_rt >= tc.get("min_pef_share_pct", 12.0)
        and net_cash_eok >= tc.get("min_net_cash_eok", 1.0)
        and equity > 0
    ):
        matched_track = "Track C"
        guru_note = "리 루·단융핑: PEF 확고한 지분·순현금 안전마진 결합"
    elif (
        tb.get("min_major_share_pct", 27.0) <= major_rt <= tb.get("max_major_share_pct", 48.5)
        and fund_rt >= tb.get("min_external_fund_pct", 6.5)
        and debt_ratio <= tb.get("max_debt_ratio_pct", 75.0)
        and net_cash_eok >= tb.get("min_net_cash_eok", 1.0)
        and equity > 0
    ):
        matched_track = "Track B"
        guru_note = "리 루·버핏: 대주주-외부펀드 균형 및 순현금·저부채 충족"
    elif (
        major_rt >= ta.get("min_major_share_pct", 50.0)
        and debt_ratio <= ta.get("max_debt_ratio_pct", 70.0)
        and net_cash_eok >= ta.get("min_net_cash_eok", 1.0)
        and equity > 0
    ):
        matched_track = "Track A"
        guru_note = "멍거·버핏: 높은 오너 지배력·저부채·순현금 양수 엄격 돌파"

    summary = f"최대주주 {major_rt:.1f}% · PEF/펀드 {fund_rt:.1f}% · 부채비율 {debt_ratio}% · 순현금 {int(net_cash_eok):+,}억"
    if fund_names:
        summary += f" [{', '.join(fund_names)}]"
    return matched_track, summary, guru_note


def scan_all_tracks():
    kst_now = datetime.now(KST)
    scan_days = CRITERIA.get("daily_scan_days", 7)
    max_eval = CRITERIA.get("max_corps_to_evaluate", 80)
    start_dt = (kst_now - timedelta(days=scan_days)).strftime("%Y-%m-%d")

    urgent_market = []
    track_results = {"Track A": [], "Track B": [], "Track C": []}
    seen_rcp = set()
    seen_track_corp = {"Track A": set(), "Track B": set(), "Track C": set()}

    all_disc = safe_dart_list(start=start_dt)
    if not all_disc.empty and {"stock_code", "report_nm", "rcept_no"}.issubset(all_disc.columns):
        all_disc["stock_code"] = all_disc["stock_code"].fillna("").astype(str).str.strip()
        all_disc["flr_nm"] = all_disc.get("flr_nm", pd.Series(["-"] * len(all_disc))).fillna("-").astype(str).str.strip()
        all_disc["report_nm"] = all_disc["report_nm"].fillna("").astype(str).str.strip()

        listed_disc = all_disc[all_disc["stock_code"].str.len() == 6]

        hot_df = listed_disc[listed_disc["report_nm"].str.contains("공개매수|자기주식|자진상폐", na=False)]
        for _, r in hot_df.iterrows():
            rcp = str(r["rcept_no"]).strip()
            if rcp in seen_rcp:
                continue
            action_badge, desc_text, guru_eval = classify_strict_urgent(r["report_nm"], r["flr_nm"])
            if not action_badge:
                continue
            seen_rcp.add(rcp)
            code = str(r["stock_code"]).strip()
            urgent_market.append({
                "종목명": f"{r['corp_name']}({code})",
                "네이버링크": f"https://finance.naver.com/item/main.naver?code={code}",
                "상태": action_badge,
                "공시제목": desc_text,
                "구루평가": guru_eval,
                "접수일": r["rcept_dt"],
                "링크": f"https://dart.fss.or.kr/dsaf001/main.do?rcpNo={rcp}",
            })

        trigger_df = listed_disc[listed_disc["report_nm"].str.contains("대량보유|자기주식|소유상황", na=False)]
        checked_corps = {}

        for _, r in trigger_df.iterrows():
            code = str(r["stock_code"]).strip()
            name = str(r["corp_name"]).strip()
            rep_nm = r["report_nm"]
            flr_nm = r["flr_nm"]
            rcp = str(r["rcept_no"]).strip()

            if EXCLUDE_SIMPLE and ("대량보유" in rep_nm) and ("약식" in rep_nm):
                continue
            if any(ex in flr_nm for ex in EXCLUDE_FUNDS) and ("대량보유" in rep_nm):
                continue

            if code not in checked_corps:
                if len(checked_corps) >= max_eval:
                    checked_corps[code] = (None, "", "")
                else:
                    checked_corps[code] = evaluate_corp_hard_pass(code, name)
                time.sleep(0.15)

            matched_track, metric_summary, guru_note = checked_corps[code]
            if matched_track and code not in seen_track_corp[matched_track]:
                seen_track_corp[matched_track].add(code)
                seen_rcp.add(rcp)
                signal_map = {
                    "Track A": "코어 적극 편입 후보",
                    "Track B": "컨소시엄 돌파 매수",
                    "Track C": "PEF 촉매 돌파 매수",
                }
                track_results[matched_track].append({
                    "종목명": f"{name}({code})",
                    "네이버링크": f"https://finance.naver.com/item/main.naver?code={code}",
                    "상태": signal_map[matched_track],
                    "공시제목": f"{rep_nm} · {metric_summary}",
                    "구루평가": guru_note,
                    "접수일": r["rcept_dt"],
                    "링크": f"https://dart.fss.or.kr/dsaf001/main.do?rcpNo={rcp}",
                })

    sig_kw = ["대량보유", "소유상황", "자기주식", "공개매수", "자진상폐"]
    for item in WATCHLIST:
        t_key = item.get("track", "Track A")
        if t_key not in track_results:
            track_results[t_key] = []
        code = str(item.get("code", "")).strip()
        name = item.get("name", code)
        if not code:
            continue
        disc = safe_dart_list(code, start=start_dt)
        if not disc.empty and {"report_nm", "rcept_no"}.issubset(disc.columns):
            matched = disc[disc["report_nm"].astype(str).str.contains("|".join(sig_kw), na=False)]
            for _, r in matched.iterrows():
                rcp = str(r["rcept_no"]).strip()
                if rcp in seen_rcp:
                    continue
                seen_rcp.add(rcp)
                track_results[t_key].append({
                    "종목명": f"{name}({code})",
                    "네이버링크": f"https://finance.naver.com/item/main.naver?code={code}",
                    "상태": "관심종목 촉매 돌파",
                    "공시제목": str(r["report_nm"]),
                    "구루평가": item.get("note", "버핏·클라만: 기존 감시군 신규 이벤트 포착"),
                    "접수일": r["rcept_dt"],
                    "링크": f"https://dart.fss.or.kr/dsaf001/main.do?rcpNo={rcp}",
                })
        time.sleep(0.15)

    for t_key in ["Track A", "Track B", "Track C"]:
        if not track_results[t_key]:
            track_results[t_key].append({
                "종목명": "-",
                "네이버링크": "https://finance.naver.com/",
                "상태": "엄격기준 돌파 0건",
                "공시제목": f"최근 {scan_days}일 내 해당 트랙 Hard-Pass 기준을 충족한 신규 종목이 없습니다.",
                "구루평가": "멍거: 기준 미달 시 무리한 진입 배제",
                "접수일": "-",
                "링크": "https://dart.fss.or.kr/dsac001/mainAll.do",
            })

    return urgent_market, track_results


def build_scheduled_table_html(title, badge_color, rows, bottom_rule):
    if not rows:
        return ""
    tr_html = ""
    for r in rows:
        st = r["상태"]
        st_color = C_RED if "긴급" in st or "공개매수" in st or "자진상폐" in st else (C_GREEN if "돌파" in st or "후보" in st else C_BLACK)
        tr_html += f"""
        <tr style="background-color:#ffffff;">
            <td style="padding:8px; border:1px solid #111827; white-space:nowrap;"><a href="{r.get('네이버링크', 'https://finance.naver.com/')}" target="_blank" style="color:{C_BLUE}; text-decoration:underline; font-weight:bold;">{html.escape(r['종목명'])}</a></td>
            <td style="padding:8px; border:1px solid #111827; white-space:nowrap;"><b style="color:{st_color};">{html.escape(st)}</b></td>
            <td style="padding:8px; border:1px solid #111827;"><a href="{r['링크']}" target="_blank" style="color:{C_BLUE}; text-decoration:underline; font-weight:bold;">{html.escape(r['공시제목'])}</a></td>
            <td style="padding:8px; border:1px solid #111827; color:{C_BLACK};">{html.escape(r['구루평가'])}</td>
            <td style="padding:8px; border:1px solid #111827; text-align:center; white-space:nowrap; color:{C_BLACK};">{html.escape(str(r['접수일']))}</td>
        </tr>
        """
    return f"""
    <div style="margin-top:22px;">
        <h3 style="margin-bottom:8px; padding:7px 12px; background-color:{badge_color}; color:#ffffff; border-radius:4px; font-size:15px;">
            {html.escape(title)}
        </h3>
        <table style="border-collapse:collapse; width:100%; font-size:13px; color:{C_BLACK};">
            <thead>
                <tr style="background-color:#f8fafc; color:{C_BLACK};">
                    <th style="padding:8px; border:1px solid #111827; width:16%;">종목명(네이버금융)</th>
                    <th style="padding:8px; border:1px solid #111827; width:18%;">액션 시그널</th>
                    <th style="padding:8px; border:1px solid #111827;">공시제목(DART) 및 정량 돌파 수치</th>
                    <th style="padding:8px; border:1px solid #111827; width:24%;">구루 근거 평가</th>
                    <th style="padding:8px; border:1px solid #111827; width:10%;">접수일</th>
                </tr>
            </thead>
            <tbody>{tr_html}</tbody>
        </table>
        <div style="margin-top:6px; padding:8px 10px; background:#ffffff; border:1px solid {badge_color}; border-left:4px solid {badge_color}; font-size:12px; color:{C_BLACK};">
            <b style="color:{C_PURPLE};">[표 하단 엄격 돌파 판정 기준]</b> {html.escape(bottom_rule)}
        </div>
    </div>
    """


def send_scheduled_email(urgent_market, track_results, grouped_today_hits):
    kst_now = datetime.now(KST)
    today_str = kst_now.strftime("%Y-%m-%d")
    time_str = kst_now.strftime("%H:%M")
    slot_label = get_run_slot_label(kst_now)

    active_kw = ("돌파", "후보", "매수")
    cnt_a = sum(1 for r in track_results["Track A"] if any(k in r["상태"] for k in active_kw))
    cnt_b = sum(1 for r in track_results["Track B"] if any(k in r["상태"] for k in active_kw))
    cnt_c = sum(1 for r in track_results["Track C"] if any(k in r["상태"] for k in active_kw))
    cnt_book = sum(len(v) for v in grouped_today_hits.values())
    total_hot = len(urgent_market) + cnt_a + cnt_b + cnt_c + cnt_book

    subject = f"[DART 3-Track 엄격돌파 브리핑 · {slot_label}] {today_str} (포착 {total_hot}건)"

    header_html = f"""
    <div style="font-family:'Malgun Gothic', Arial, sans-serif; max-width:1120px; margin:0 auto; color:{C_BLACK};">
        <h2 style="color:{C_BLUE}; border-bottom:2px solid {C_BLUE}; padding-bottom:8px;">
            📊 {today_str} ({time_str} KST · {slot_label}) DART 3-Track + 시그널 유형별 통합 브리핑
        </h2>
        <p style="font-size:13px; color:{C_BLACK};">
            종목명 클릭 시 <b style="color:{C_BLUE};">네이버 금융</b>으로, 공시제목 클릭 시 <b style="color:{C_BLUE};">DART 원문</b>으로 즉시 이동합니다.
        </p>
        <table style="width:100%; border-collapse:collapse; margin-bottom:12px;">
            <tr>
                <td style="border:1px solid #111827; padding:10px; text-align:center; width:20%;">
                    <div style="font-size:12px; color:{C_BLACK}; font-weight:bold;">당일 패턴 시그널</div>
                    <div style="font-size:18px; color:{C_PURPLE}; font-weight:bold; margin-top:4px;">{cnt_book}종목</div>
                </td>
                <td style="border:1px solid #111827; padding:10px; text-align:center; width:20%;">
                    <div style="font-size:12px; color:{C_BLACK}; font-weight:bold;">[긴급] 행동 촉매</div>
                    <div style="font-size:18px; color:{C_RED}; font-weight:bold; margin-top:4px;">{len(urgent_market)}건</div>
                </td>
                <td style="border:1px solid #111827; padding:10px; text-align:center; width:20%;">
                    <div style="font-size:12px; color:{C_BLACK}; font-weight:bold;">Track A (오너·순현금)</div>
                    <div style="font-size:18px; color:{C_BLUE}; font-weight:bold; margin-top:4px;">돌파 {cnt_a}건</div>
                </td>
                <td style="border:1px solid #111827; padding:10px; text-align:center; width:20%;">
                    <div style="font-size:12px; color:{C_BLACK}; font-weight:bold;">Track B (컨소시엄)</div>
                    <div style="font-size:18px; color:{C_GREEN}; font-weight:bold; margin-top:4px;">돌파 {cnt_b}건</div>
                </td>
                <td style="border:1px solid #111827; padding:10px; text-align:center; width:20%;">
                    <div style="font-size:12px; color:{C_BLACK}; font-weight:bold;">Track C (PEF 주도)</div>
                    <div style="font-size:18px; color:{C_PURPLE}; font-weight:bold; margin-top:4px;">돌파 {cnt_c}건</div>
                </td>
            </tr>
        </table>
    """

    book_tables = ""
    for grp in SIGNAL_GROUPS:
        rows = grouped_today_hits.get(grp["group_id"], [])
        if rows:
            book_tables += render_signal_group_table_html(grp, rows)

    sec_urgent = build_scheduled_table_html(
        "[긴급] 공개매수 · 자사주 소각/취득 · 자진상폐 고확신 공시 (최근 7일)",
        C_RED,
        urgent_market,
        "공개매수·자사주 소각/취득·자진상폐 공시만 포착(단순 상폐우려·이의신청·예고성 밸류업 제외).",
    )
    sec_a = build_scheduled_table_html(
        "Track A: 오너 단독 엄격 돌파 (최대주주 50.0%↑ · 부채비율 70.0%↓ · 순현금 +1억↑)",
        C_BLUE,
        track_results["Track A"],
        "최대주주 ≥ 50.0% AND 부채비율 ≤ 70.0% AND 순현금 > 0(자본총계 양수, 금융사 제외)을 모두 충족해야 포착.",
    )
    sec_b = build_scheduled_table_html(
        "Track B: 컨소시엄 엄격 돌파 (최대주주 27.0~48.5% · 외부펀드 6.5%↑ · 순현금 +1억↑)",
        C_GREEN,
        track_results["Track B"],
        "최대주주 27.0~48.5% AND 외부 PEF/펀드 ≥ 6.5% AND 부채비율 ≤ 75.0% AND 순현금 > 0을 모두 충족해야 포착.",
    )
    sec_c = build_scheduled_table_html(
        "Track C: PEF 주도 엄격 돌파 (PEF 지분 12.0%↑ · 약식/공모운용사·금융사 제외 · 순현금 +1억↑)",
        C_PURPLE,
        track_results["Track C"],
        "공모운용사·약식공시·금융사를 배제하고 PEF 지분 ≥ 12.0% AND 순현금 > 0을 충족해야 포착.",
    )

    full_html = header_html + book_tables + sec_urgent + sec_a + sec_b + sec_c + "</div>"

    msg = MIMEMultipart("alternative")
    msg["Subject"] = Header(subject, "utf-8")
    msg["From"] = NAVER_USER
    msg["To"] = TO_EMAIL
    msg.attach(MIMEText(full_html, "html", "utf-8"))

    with smtplib.SMTP_SSL("smtp.naver.com", 465) as server:
        server.login(NAVER_USER, NAVER_PW)
        server.sendmail(NAVER_USER, TO_EMAIL, msg.as_string())
    print(f"✅ [{today_str} {time_str} KST · {slot_label}] 네이버 메일({TO_EMAIL}) 발송 완료!")


if __name__ == "__main__":
    parser = argparse.ArgumentParser()
    parser.add_argument("--mode", choices=["realtime", "scheduled"], default="scheduled")
    args = parser.parse_args()

    kst_now = datetime.now(KST)
    today_ymd = kst_now.strftime("%Y-%m-%d")

    if args.mode == "realtime":
        grouped_hits = scan_realtime_book_signals(today_ymd, is_realtime_mode=True)
        send_realtime_alert_email(grouped_hits, kst_now)
    else:
        grouped_today = scan_realtime_book_signals(today_ymd, is_realtime_mode=False)
        urgent, tracks = scan_all_tracks()
        send_scheduled_email(urgent, tracks, grouped_today)
