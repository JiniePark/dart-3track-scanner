import os
import json
import time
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

hp_cfg = CRITERIA.get("hard_pass_tracks", DEFAULT_CRITERIA["hard_pass_tracks"])
tc_cfg = hp_cfg.get("track_c_pef_driven", DEFAULT_CRITERIA["hard_pass_tracks"]["track_c_pef_driven"])
PEF_KEYWORDS = tc_cfg.get("pef_keywords", [])
EXCLUDE_FUNDS = tc_cfg.get("exclude_fund_names", [])
EXCLUDE_SIMPLE = tc_cfg.get("exclude_simple_filing", True)
EXCLUDE_FIN = tc_cfg.get("exclude_financial_sectors", True)


def get_run_slot_label(kst_now: datetime) -> str:
    # 장전 08:30 KST 실행 vs 장후 공시마감(18:00) 이후 19:30 KST 실행 구분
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
    """보류·철회 신호를 제외하고, 고확신 행동/이벤트 촉매만 선별"""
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
    """각 항목별 엄격 돌파(Hard-Pass) 기준 충족 여부 검증"""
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

        # [긴급] 고확신 행동/이벤트 촉매만 선별 (보류·철회·단순부실제외)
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

        # Track A / B / C 엄격 돌파 스크리닝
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

    # watchlist.json 편입 종목 촉매 점검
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
        row_bg = "#fff8f6" if ("⚡" in st or "🟢" in st or "🔵" in st or "🟣" in st) else "#ffffff"
        link_style = "color:#0b57d0; text-decoration:none; font-weight:bold;" if row_bg != "#ffffff" else "color:#555; text-decoration:none;"
        tr_html += f"""
        <tr style="background-color:{row_bg};">
            <td style="padding:8px; border:1px solid #e0e0e0; white-space:nowrap;"><b>{r['종목명']}</b></td>
            <td style="padding:8px; border:1px solid #e0e0e0; white-space:nowrap;"><b>{st}</b></td>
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
                    <th style="padding:8px; border:1px solid #e0e0e0; width:24%;">구루 근거 평가</th>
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


def send_naver_email(urgent_market, track_results):
    kst_now = datetime.now(KST)
    today_str = kst_now.strftime("%Y-%m-%d")
    time_str = kst_now.strftime("%H:%M")
    slot_label = get_run_slot_label(kst_now)

    active_prefixes = ("⚡", "🟢", "🔵", "🟣")
    cnt_a = sum(1 for r in track_results["Track A"] if r["상태"].startswith(active_prefixes))
    cnt_b = sum(1 for r in track_results["Track B"] if r["상태"].startswith(active_prefixes))
    cnt_c = sum(1 for r in track_results["Track C"] if r["상태"].startswith(active_prefixes))
    total_hot = len(urgent_market) + cnt_a + cnt_b + cnt_c

    subject = f"[DART 3-Track 엄격돌파 브리핑 · {slot_label}] {today_str} (포착 {total_hot}건)"

    header_html = f"""
    <div style="font-family:'Malgun Gothic', Arial, sans-serif; max-width:1020px; margin:0 auto;">
        <h2 style="color:#0f2747; border-bottom:2px solid #0f2747; padding-bottom:8px;">
            📊 {today_str} ({time_str} KST · {slot_label}) DART 3-Track 엄격 돌파 브리핑
        </h2>
        <p style="font-size:13px; color:#444;">
            보수적 보류·철회 필터를 제외하고, 각 항목별 <b>Hard-Pass 기준을 확실히 상회</b>한 고확신 종목과 구루 근거 평가를 추출합니다.
        </p>
        <table style="width:100%; border-collapse:separate; border-spacing:8px; margin-bottom:10px;">
            <tr>
                <td style="background:#d93025; color:#fff; padding:12px; border-radius:6px; text-align:center; width:25%;">
                    <div style="font-size:12px;">⚡ [긴급] 행동 촉매</div>
                    <div style="font-size:20px; font-weight:bold; margin-top:4px;">{len(urgent_market)}건</div>
                </td>
                <td style="background:#1a73e8; color:#fff; padding:12px; border-radius:6px; text-align:center; width:25%;">
                    <div style="font-size:12px;">Track A (오너·순현금 엄격)</div>
                    <div style="font-size:20px; font-weight:bold; margin-top:4px;">돌파 {cnt_a}건</div>
                </td>
                <td style="background:#00897b; color:#fff; padding:12px; border-radius:6px; text-align:center; width:25%;">
                    <div style="font-size:12px;">Track B (컨소시엄 엄격)</div>
                    <div style="font-size:20px; font-weight:bold; margin-top:4px;">돌파 {cnt_b}건</div>
                </td>
                <td style="background:#5e35b1; color:#fff; padding:12px; border-radius:6px; text-align:center; width:25%;">
                    <div style="font-size:12px;">Track C (PEF 주도 엄격)</div>
                    <div style="font-size:20px; font-weight:bold; margin-top:4px;">돌파 {cnt_c}건</div>
                </td>
            </tr>
        </table>
    """

    sec_urgent = build_table_html(
        "⚡ [긴급] 공개매수 · 자사주 소각/취득 · 자진상폐 고확신 공시",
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

    full_html = header_html + sec_urgent + sec_a + sec_b + sec_c + "</div>"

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
    urgent, tracks = scan_all_tracks()
    send_naver_email(urgent, tracks)
