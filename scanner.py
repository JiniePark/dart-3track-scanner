import os
import re
import json
import time
import argparse
import smtplib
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
# 공시 서적 5권(이래학·최고민수·김수현) 기반 정규표현식 시그널 마스터
# ==============================================================================
BOOK_SIGNAL_PATTERNS = [
    {
        "code": "BUYBACK_BURN",
        "category": "BULLISH",
        "badge": "🔥 자사주 소각·취득",
        "regex": re.compile(r"(주식소각결정|자기주식\s*취득\s*결정|자기주식취득신탁계약체결)"),
        "direction": "강한 상승",
        "horizon": "T+1 ~ T+60 (중기 리레이팅)",
        "book_rule": "이래학·단융핑: 단순 신탁보다 '소각 목적' 명시 시 주당가치 영구 상승",
    },
    {
        "code": "BIG_CONTRACT",
        "category": "BULLISH",
        "badge": "📈 대규모 공급계약",
        "regex": re.compile(r"(단일판매ㆍ공급계약체결|단일판매\s*공급계약)"),
        "direction": "강한 상승",
        "horizon": "T+1 ~ T+20 (단기~1개월)",
        "book_rule": "최고민수·이래학: 최근 매출액 대비 10%↑(20%↑ 대형수주) 및 계약기간 2년 내 인식 확인",
    },
    {
        "code": "EARNINGS_SURPRISE",
        "category": "BULLISH",
        "badge": "🚀 잠정실적·손익30%변경",
        "regex": re.compile(r"(영업\(잠정\)실적|매출액또는손익구조30%\(대규모법인은15%\)이상변경)"),
        "direction": "상승 (PEAD 추세)",
        "horizon": "최소 6개월 이상 (실적성장주)",
        "book_rule": "최고민수: 영업이익 YoY +30%↑(대규모법인 15%↑) 및 본업 매출 동반 성장 시 6개월 홀딩",
    },
    {
        "code": "CAPEX_EXPAND",
        "category": "BULLISH",
        "badge": "🏭 신규시설투자·증설",
        "regex": re.compile(r"(신규시설투자등|유형자산취득결정)"),
        "direction": "상승",
        "horizon": "T+20 ~ T+60 (1~3개월)",
        "book_rule": "이래학: 자기자본 10%↑ 증설 및 차입금이 아닌 자체 현금 조달 여부 검증",
    },
    {
        "code": "TENDER_OR_5PCT",
        "category": "BULLISH",
        "badge": "🎯 공개매수·5% 경영참여",
        "regex": re.compile(r"(공개매수신고서|주식등의대량보유상황보고서\(일반\))"),
        "direction": "상승 / 수급유입",
        "horizon": "T+1 ~ T+20 (지배구조 이벤트)",
        "book_rule": "이래학 5% 판독법: 약식 제외 일반보고서(경영권 영향) 및 공개매수가 하방경직성 확인",
    },
    {
        "code": "VALUE_UP_DIV",
        "category": "BULLISH",
        "badge": "💎 밸류업·현금배당",
        "regex": re.compile(r"(기업가치제고계획|현금ㆍ현물배당결정)"),
        "direction": "상승 (하방경직)",
        "horizon": "T+1 ~ 배당기준일",
        "book_rule": "이래학·김수현: 배당 증액 및 주주환원율 상향 여부 확인",
    },
    {
        "code": "CONTEXT_CAPITAL_MNA",
        "category": "CONTEXT",
        "badge": "⚖️ 유증·CB·최대주주변경",
        "regex": re.compile(r"(유상증자결정|전환사채권발행결정|신주인수권부사채권발행결정|최대주주변경)"),
        "direction": "조건부 분기 (호재/악재 반전)",
        "horizon": "T+1 ~ T+60 (맥락 판독 필수)",
        "book_rule": "최고민수·김수현: 하단 '기타사항'에서 제3자배정(SI)·PEF인수면 호재 / 주주배정·리픽싱CB·투자조합이면 악재",
    },
    {
        "code": "BEARISH_RISK",
        "category": "BEARISH",
        "badge": "🚨 자사주처분·오버행·악재",
        "regex": re.compile(r"(자기주식처분결정|전환청구권행사|신주인수권행사|횡령ㆍ배임혐의발생|영업정지|회생절차개시신청|감사의견비적정|불성실공시법인지정)"),
        "direction": "하락 / 거래정지 위험",
        "horizon": "즉시 회피 / 보유종목 매도 검토",
        "book_rule": "김수현 101가지 진실: 자사주 시장처분·대규모 전환청구 물량폭탄 및 상폐 사유 경보",
    },
]


def get_run_slot_label(kst_now: datetime) -> str:
    if kst_now.hour < 12:
        return "장전 08:30 KST 브리핑"
    return "장후 19:30 KST 브리핑"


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


def inspect_disclosure_detail(rcept_no: str, sig_code: str) -> dict:
    """
    공시 원문(XML/HTML)에서 핵심 정량 수치 및 하단 '기타 투자판단에 참고할 사항' 맥락 추출
    """
    info = {"pass_filter": True, "detail_summary": "", "refined_direction": None}
    try:
        raw_doc = dart.document(rcept_no)
        if not raw_doc:
            return info
        clean_txt = re.sub(r"<[^>]+>", " ", str(raw_doc))
        clean_txt = re.sub(r"\s+", " ", clean_txt)

        if sig_code == "BIG_CONTRACT":
            m = re.search(r"매출액\s*대비\s*\(?%?\)?\s*[:：]?\s*([0-9]+(?:\.[0-9]+)?)", clean_txt)
            if m:
                ratio = float(m.group(1))
                min_rt = RT_CFG.get("min_contract_sales_ratio_pct", 10.0)
                strong_rt = RT_CFG.get("strong_contract_sales_ratio_pct", 20.0)
                if ratio < min_rt:
                    info["pass_filter"] = False
                    return info
                tag = "초대형 수주(20%↑)" if ratio >= strong_rt else "유효 수주(10%↑)"
                info["detail_summary"] = f"매출액 대비 {ratio:.1f}% [{tag}]"

        elif sig_code == "BUYBACK_BURN":
            if "소각" in clean_txt:
                info["detail_summary"] = "본문 내 '소각' 목적 확인 (최우선 주주환원)"
                info["refined_direction"] = "강한 상승 (영구 소각)"
            else:
                info["detail_summary"] = "자사주 취득/신탁 (향후 소각 전환 여부 추적)"

        elif sig_code == "CONTEXT_CAPITAL_MNA":
            if "제3자배정" in clean_txt:
                info["detail_summary"] = "제3자배정 방식 (전략적 투자자/SI 유입 여부 확인)"
                info["refined_direction"] = "조건부 상승 (제3자배정)"
            elif "주주배정" in clean_txt:
                info["detail_summary"] = "주주배정 유상증자 (지분 희석·단기 하방 경계)"
                info["refined_direction"] = "하락 경계 (주주배정 희석)"
            elif "리픽싱" in clean_txt or "전환가액의 조정" in clean_txt:
                info["detail_summary"] = "전환가액 조정(리픽싱) 조항 포함 (오버행 경계)"
                info["refined_direction"] = "하락 경계 (리픽싱 메자닌)"
            elif "사모" in clean_txt or "PEF" in clean_txt or "파트너스" in clean_txt:
                info["detail_summary"] = "PEF/파트너스 연관 지분 변동"
                info["refined_direction"] = "조건부 상승 (PEF 바이아웃)"

        elif sig_code == "EARNINGS_SURPRISE":
            if "흑자전환" in clean_txt:
                info["detail_summary"] = "영업이익/순이익 흑자전환 포착"
            elif "적자전환" in clean_txt or "적자지속" in clean_txt:
                info["pass_filter"] = False
                return info

    except Exception:
        pass
    return info


def scan_realtime_book_signals(today_str: str, is_realtime_mode: bool = True):
    """
    당일 공시 중 서적 5권 기반 정규표현식 패턴 일치 종목 포착
    - realtime 모드: 미발송(rcept_no) 신규 건만 추출 후 상태 파일 업데이트
    - scheduled 모드: 당일 누적 전체 포착 건 요약 반환
    """
    already_alerted = load_alerted_rcept_nos(today_str)
    updated_alerted = set(already_alerted)
    watchlist_codes = {str(item.get("code", "")).strip() for item in WATCHLIST if item.get("code")}
    exclude_spac = RT_CFG.get("exclude_spac_and_reit", True)
    bearish_all = RT_CFG.get("alert_bearish_for_all_market", False)

    all_today = safe_dart_list(start=today_str, end=today_str)
    hits = []
    if all_today.empty or not {"stock_code", "report_nm", "rcept_no"}.issubset(all_today.columns):
        return hits

    all_today["stock_code"] = all_today["stock_code"].fillna("").astype(str).str.strip()
    all_today["corp_name"] = all_today["corp_name"].fillna("").astype(str).str.strip()
    all_today["report_nm"] = all_today["report_nm"].fillna("").astype(str).str.strip()
    all_today["flr_nm"] = all_today.get("flr_nm", pd.Series(["-"] * len(all_today))).fillna("-").astype(str).str.strip()

    listed = all_today[all_today["stock_code"].str.len() == 6]
    seen_local = set()

    for _, r in listed.iterrows():
        rno = str(r["rcept_no"]).strip()
        sc = r["stock_code"]
        cname = r["corp_name"]
        rnm = r["report_nm"]
        flr = r["flr_nm"]

        if not rno or rno in seen_local:
            continue
        if is_realtime_mode and rno in already_alerted:
            continue
        if exclude_spac and ("스팩" in cname or "리츠" in cname):
            continue
        if EXCLUDE_SIMPLE and ("대량보유" in rnm) and ("약식" in rnm):
            continue
        if any(ex in flr for ex in EXCLUDE_FUNDS) and ("대량보유" in rnm):
            continue

        matched_pat = None
        for pat in BOOK_SIGNAL_PATTERNS:
            if pat["regex"].search(rnm):
                matched_pat = pat
                break

        if not matched_pat:
            continue

        is_holding = sc in watchlist_codes
        if matched_pat["category"] == "BEARISH" and not bearish_all and not is_holding:
            continue

        detail = inspect_disclosure_detail(rno, matched_pat["code"])
        time.sleep(0.1)
        if not detail.get("pass_filter", True):
            continue

        seen_local.add(rno)
        updated_alerted.add(rno)

        direction_txt = detail.get("refined_direction") or matched_pat["direction"]
        detail_txt = detail.get("detail_summary")
        title_display = f"{rnm}" + (f" [{detail_txt}]" if detail_txt else "")
        badge_display = f"{matched_pat['badge']}" + (" (보유/관심)" if is_holding else "")

        hits.append({
            "종목명": f"{cname}({sc})",
            "상태": badge_display,
            "공시제목": title_display,
            "방향및기간": f"<b>{direction_txt}</b><br><span style='color:#0b57d0;'>{matched_pat['horizon']}</span>",
            "구루평가": matched_pat["book_rule"],
            "접수일": r["rcept_dt"],
            "링크": f"https://dart.fss.or.kr/dsaf001/main.do?rcpNo={rno}",
            "category": matched_pat["category"],
        })

    if is_realtime_mode and hits:
        save_alerted_rcept_nos(today_str, updated_alerted)

    return hits


def send_realtime_alert_email(hits: list, kst_now: datetime):
    if not hits:
        print("ℹ️ 신규 포착 시그널 0건 — 수시 알람 메일을 발송하지 않고 종료합니다.")
        return

    today_str = kst_now.strftime("%Y-%m-%d")
    time_str = kst_now.strftime("%H:%M")
    first_corp = hits[0]["종목명"]
    extra_cnt = f" 외 {len(hits)-1}건" if len(hits) > 1 else ""
    subject = f"[DART 실시간 시그널 포착] {first_corp}{extra_cnt} ({time_str} KST)"

    tr_html = ""
    for r in hits:
        cat = r.get("category", "BULLISH")
        row_bg = "#fff5f5" if cat == "BEARISH" else ("#f0f7ff" if cat == "BULLISH" else "#fffbeb")
        tr_html += f"""
        <tr style="background-color:{row_bg};">
            <td style="padding:8px; border:1px solid #e0e0e0; white-space:nowrap;"><b>{r['종목명']}</b></td>
            <td style="padding:8px; border:1px solid #e0e0e0; white-space:nowrap;"><b>{r['상태']}</b></td>
            <td style="padding:8px; border:1px solid #e0e0e0;"><a href="{r['링크']}" style="color:#0b57d0; text-decoration:none; font-weight:bold;">{r['공시제목']}</a></td>
            <td style="padding:8px; border:1px solid #e0e0e0; white-space:nowrap;">{r['방향및기간']}</td>
            <td style="padding:8px; border:1px solid #e0e0e0; font-size:12px;">{r['구루평가']}</td>
        </tr>
        """

    full_html = f"""
    <div style="font-family:'Malgun Gothic', Arial, sans-serif; max-width:1050px; margin:0 auto;">
        <h2 style="color:#b91c1c; border-bottom:2px solid #b91c1c; padding-bottom:8px;">
            🚨 [{today_str} {time_str} KST] DART 핵심 공시 시그널 즉시 포착 ({len(hits)}건)
        </h2>
        <p style="font-size:13px; color:#334155;">
            이래학·최고민수·김수현 공시 판독 패턴에 일치하는 신규 공시가 방금 접수되었습니다. 공시 원문 링크를 통해 세부 조건을 즉시 확인하세요.
        </p>
        <table style="border-collapse:collapse; width:100%; font-size:13px;">
            <thead>
                <tr style="background-color:#f1f5f9; color:#0f172a;">
                    <th style="padding:8px; border:1px solid #e0e0e0; width:15%;">종목명(코드)</th>
                    <th style="padding:8px; border:1px solid #e0e0e0; width:16%;">시그널 유형</th>
                    <th style="padding:8px; border:1px solid #e0e0e0;">공시제목 및 본문 수치 추출</th>
                    <th style="padding:8px; border:1px solid #e0e0e0; width:18%;">방향성 · 유효기간</th>
                    <th style="padding:8px; border:1px solid #e0e0e0; width:24%;">서적 판독 체크포인트</th>
                </tr>
            </thead>
            <tbody>{tr_html}</tbody>
        </table>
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
    print(f"✅ [{today_str} {time_str} KST] 실시간 포착 알람 {len(hits)}건 메일 발송 완료!")


# ==============================================================================
# 기존 Track A / B / C 정기 엄격 돌파 엔진 (그대로 유지)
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
        return "⚡ 즉시 공개매수·차익 검토", f"{report_nm} (주체: {flr_nm})", "클라만·버핏: 공개매수 촉매 및 하방 안전마진 점검"
    if "자기주식" in report_nm and ("소각" in report_nm or "취득" in report_nm):
        return "⚡ 자사주 촉매 진입 검토", f"{report_nm} (주체: {flr_nm})", "멍거·단융핑: 주식수 감소·주주환원 실행력 확인"
    if "자진상폐" in report_nm or ("상장폐지" in report_nm and "자진" in report_nm):
        return "⚡ 자진상폐 프리미엄 검토", f"{report_nm} (주체: {flr_nm})", "클라만: 상폐 매수가·수렴 스프레드 검증"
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
            urgent_market.append({
                "종목명": f"{r['corp_name']}({r['stock_code']})",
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
                    "Track A": "🟢 코어 적극 편입 후보",
                    "Track B": "🔵 컨소시엄 돌파 매수",
                    "Track C": "🟣 PEF 촉매 돌파 매수",
                }
                track_results[matched_track].append({
                    "종목명": f"{name}({code})",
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
                    "상태": "⚡ 관심종목 촉매 돌파",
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
                "상태": "— 엄격기준 돌파 0건",
                "공시제목": f"최근 {scan_days}일 내 해당 트랙 Hard-Pass 기준을 충족한 신규 종목이 없습니다.",
                "구루평가": "멍거: 기준 미달 시 무리한 진입 배제",
                "접수일": "-",
                "링크": "https://dart.fss.or.kr/dsac001/mainAll.do",
            })

    return urgent_market, track_results


def build_table_html(title, badge_color, rows, bottom_rule):
    if not rows:
        return ""
    tr_html = ""
    for r in rows:
        st = r["상태"]
        row_bg = "#fff8f6" if ("⚡" in st or "🟢" in st or "🔵" in st or "🟣" in st or "🔥" in st or "📈" in st or "🚀" in st) else "#ffffff"
        link_style = "color:#0b57d0; text-decoration:none; font-weight:bold;" if row_bg != "#ffffff" else "color:#555; text-decoration:none;"
        extra_col = f"<br><span style='font-size:11px; color:#0f766e;'>{r['방향및기간']}</span>" if r.get("방향및기간") else ""
        tr_html += f"""
        <tr style="background-color:{row_bg};">
            <td style="padding:8px; border:1px solid #e0e0e0; white-space:nowrap;"><b>{r['종목명']}</b></td>
            <td style="padding:8px; border:1px solid #e0e0e0; white-space:nowrap;"><b>{st}</b>{extra_col}</td>
            <td style="padding:8px; border:1px solid #e0e0e0;"><a href="{r['링크']}" style="{link_style}">{r['공시제목']}</a></td>
            <td style="padding:8px; border:1px solid #e0e0e0;">{r['구루평가']}</td>
            <td style="padding:8px; border:1px solid #e0e0e0; text-align:center; white-space:nowrap;">{r['접수일']}</td>
        </tr>
        """
    return f"""
    <div style="margin-top:22px;">
        <h3 style="margin-bottom:8px; padding:7px 12px; background-color:{badge_color}; color:#fff; border-radius:4px; font-size:15px;">
            {title}
        </h3>
        <table style="border-collapse:collapse; width:100%; font-size:13px;">
            <thead>
                <tr style="background-color:#f4f6f8; color:#222;">
                    <th style="padding:8px; border:1px solid #e0e0e0; width:16%;">종목명(코드)</th>
                    <th style="padding:8px; border:1px solid #e0e0e0; width:18%;">액션 시그널</th>
                    <th style="padding:8px; border:1px solid #e0e0e0;">공시제목 및 정량 돌파 수치</th>
                    <th style="padding:8px; border:1px solid #e0e0e0; width:24%;">구루·서적 근거 평가</th>
                    <th style="padding:8px; border:1px solid #e0e0e0; width:10%;">접수일</th>
                </tr>
            </thead>
            <tbody>{tr_html}</tbody>
        </table>
        <div style="margin-top:6px; padding:8px 10px; background:#f8fafc; border-left:3px solid {badge_color}; font-size:12px; color:#334155;">
            <b>[표 하단 엄격 돌파 판정 기준]</b> {bottom_rule}
        </div>
    </div>
    """


def send_naver_email(urgent_market, track_results, today_book_hits):
    kst_now = datetime.now(KST)
    today_str = kst_now.strftime("%Y-%m-%d")
    time_str = kst_now.strftime("%H:%M")
    slot_label = get_run_slot_label(kst_now)

    active_prefixes = ("⚡", "🟢", "🔵", "🟣")
    cnt_a = sum(1 for r in track_results["Track A"] if r["상태"].startswith(active_prefixes))
    cnt_b = sum(1 for r in track_results["Track B"] if r["상태"].startswith(active_prefixes))
    cnt_c = sum(1 for r in track_results["Track C"] if r["상태"].startswith(active_prefixes))
    total_hot = len(urgent_market) + cnt_a + cnt_b + cnt_c + len(today_book_hits)

    subject = f"[DART 3-Track 엄격돌파 브리핑 · {slot_label}] {today_str} (포착 {total_hot}건)"

    header_html = f"""
    <div style="font-family:'Malgun Gothic', Arial, sans-serif; max-width:1020px; margin:0 auto;">
        <h2 style="color:#0f2747; border-bottom:2px solid #0f2747; padding-bottom:8px;">
            📊 {today_str} ({time_str} KST · {slot_label}) DART 3-Track + 서적 시그널 통합 브리핑
        </h2>
        <p style="font-size:13px; color:#444;">
            보수적 보류·철회 필터를 제외하고, <b>Hard-Pass 기준을 확실히 상회</b>한 고확신 종목 및 당일 공시 서적 시그널을 통합 추출합니다.
        </p>
        <table style="width:100%; border-collapse:separate; border-spacing:6px; margin-bottom:10px;">
            <tr>
                <td style="background:#b45309; color:#fff; padding:10px; border-radius:6px; text-align:center; width:20%;">
                    <div style="font-size:11px;">📚 당일 서적 시그널</div>
                    <div style="font-size:18px; font-weight:bold; margin-top:4px;">{len(today_book_hits)}건</div>
                </td>
                <td style="background:#d93025; color:#fff; padding:10px; border-radius:6px; text-align:center; width:20%;">
                    <div style="font-size:11px;">⚡ [긴급] 행동 촉매</div>
                    <div style="font-size:18px; font-weight:bold; margin-top:4px;">{len(urgent_market)}건</div>
                </td>
                <td style="background:#1a73e8; color:#fff; padding:10px; border-radius:6px; text-align:center; width:20%;">
                    <div style="font-size:11px;">Track A (오너·순현금)</div>
                    <div style="font-size:18px; font-weight:bold; margin-top:4px;">돌파 {cnt_a}건</div>
                </td>
                <td style="background:#00897b; color:#fff; padding:10px; border-radius:6px; text-align:center; width:20%;">
                    <div style="font-size:11px;">Track B (컨소시엄)</div>
                    <div style="font-size:18px; font-weight:bold; margin-top:4px;">돌파 {cnt_b}건</div>
                </td>
                <td style="background:#5e35b1; color:#fff; padding:10px; border-radius:6px; text-align:center; width:20%;">
                    <div style="font-size:11px;">Track C (PEF 주도)</div>
                    <div style="font-size:18px; font-weight:bold; margin-top:4px;">돌파 {cnt_c}건</div>
                </td>
            </tr>
        </table>
    """

    sec_book = build_table_html(
        "📚 [당일 누적] 공시 서적 5권 정규패턴 포착 (수주·소각·잠정실적·증설·5% 경영참여)",
        "#b45309",
        today_book_hits,
        "이래학·최고민수·김수현 기준: 소각목적 자사주, 매출 10%↑(20%↑) 수주, 영업이익 30%↑(15%↑) 변경, 일반 5% 공시만 선별.",
    )
    sec_urgent = build_table_html(
        "⚡ [긴급] 공개매수 · 자사주 소각/취득 · 자진상폐 고확신 공시 (최근 7일)",
        "#d93025",
        urgent_market,
        "공개매수·자사주 소각/취득·자진상폐 공시만 포착(단순 상폐우려·이의신청·예고성 밸류업 제외).",
    )
    sec_a = build_table_html(
        "🔵 Track A: 오너 단독 엄격 돌파 (최대주주 50.0%↑ · 부채비율 70.0%↓ · 순현금 +1억↑)",
        "#1a73e8",
        track_results["Track A"],
        "최대주주 ≥ 50.0% AND 부채비율 ≤ 70.0% AND 순현금 > 0(자본총계 양수, 금융사 제외)을 모두 충족해야 포착.",
    )
    sec_b = build_table_html(
        "🟢 Track B: 컨소시엄 엄격 돌파 (최대주주 27.0~48.5% · 외부펀드 6.5%↑ · 순현금 +1억↑)",
        "#00897b",
        track_results["Track B"],
        "최대주주 27.0~48.5% AND 외부 PEF/펀드 ≥ 6.5% AND 부채비율 ≤ 75.0% AND 순현금 > 0을 모두 충족해야 포착.",
    )
    sec_c = build_table_html(
        "🟣 Track C: PEF 주도 엄격 돌파 (PEF 지분 12.0%↑ · 약식/공모운용사·금융사 제외 · 순현금 +1억↑)",
        "#5e35b1",
        track_results["Track C"],
        "공모운용사·약식공시·금융사를 배제하고 PEF 지분 ≥ 12.0% AND 순현금 > 0을 충족해야 포착.",
    )

    full_html = header_html + sec_book + sec_urgent + sec_a + sec_b + sec_c + "</div>"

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
        hits = scan_realtime_book_signals(today_ymd, is_realtime_mode=True)
        send_realtime_alert_email(hits, kst_now)
    else:
        today_hits = scan_realtime_book_signals(today_ymd, is_realtime_mode=False)
        urgent, tracks = scan_all_tracks()
        send_naver_email(urgent, tracks, today_hits)
