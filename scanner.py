import os
import json
import time
import smtplib
from datetime import datetime, timedelta, timezone
from email.header import Header
from email.mime.multipart import MIMEMultipart
from email.mime.text import MIMEText
import pandas as pd

# 1. OpenDartReader 안전 임포트
try:
    from opendartreader import OpenDartReader
except ImportError:
    import OpenDartReader as _odr
    OpenDartReader = _odr if callable(_odr) else getattr(_odr, "OpenDartReader")

# 2. 환경변수 및 한국표준시(KST) 설정
KST = timezone(timedelta(hours=9))
DART_API_KEY = os.environ["DART_API_KEY"].strip()
NAVER_USER = os.environ["NAVER_USER"].strip()
NAVER_PW = os.environ["NAVER_PW"].strip()
TO_EMAIL = os.environ.get("TO_EMAIL", NAVER_USER).strip()

dart = OpenDartReader(DART_API_KEY)

# 3. JSON 안전 로더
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
    "track_a_owner_delist": {"min_major_share_pct": 45.0, "max_debt_ratio_pct": 85.0},
    "track_b_consortium": {"min_major_share_pct": 25.0, "max_major_share_pct": 49.5, "min_external_fund_pct": 5.0},
    "track_c_pef_driven": {
        "min_pef_share_pct": 10.0,
        "exclude_simple_filing": True,
        "pef_keywords": ["사모", "PEF", "인베스트", "파트너스", "캐피탈", "에쿼티", "유한회사", "유암코", "Fund", "펀드"],
        "exclude_fund_names": ["삼성자산운용", "미래에셋자산운용", "KB자산운용", "한국투자신탁운용", "신한자산운용", "한화자산운용", "NH-Amundi", "키움투자자산운용", "교보악사자산운용"]
    }
}

CRITERIA = load_json_safe("criteria.json", DEFAULT_CRITERIA)
WATCHLIST = load_json_safe("watchlist.json", [])

tc_cfg = CRITERIA.get("track_c_pef_driven", {})
PEF_KEYWORDS = tc_cfg.get("pef_keywords", DEFAULT_CRITERIA["track_c_pef_driven"]["pef_keywords"])
EXCLUDE_FUNDS = tc_cfg.get("exclude_fund_names", DEFAULT_CRITERIA["track_c_pef_driven"]["exclude_fund_names"])
EXCLUDE_SIMPLE = tc_cfg.get("exclude_simple_filing", True)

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
    """최대주주 및 특수관계인 지분율 정밀 추출 (보통주·합계행·개별합산 3중 보완)"""
    for yr, r_code in [(2026, "11014"), (2026, "11012"), (2025, "11011")]:
        try:
            hyslr = dart.report(code, "최대주주", yr, reprt_code=r_code)
            if hyslr is None or hyslr.empty:
                continue
            df = hyslr.copy()
            # 보통주 우선 필터링 (우선주 행이 마지막에 와서 0%로 잡히는 문제 방지)
            if "stock_knd" in df.columns:
                common_df = df[df["stock_knd"].astype(str).str.contains("보통", na=False)]
                if not common_df.empty:
                    df = common_df

            # 1순위: '계' 또는 '합계' 요약행 탐색
            for col in ["nm", "relate", "stock_knd"]:
                if col in df.columns:
                    tot = df[df[col].astype(str).str.strip().isin(["계", "합계", "총계"])]
                    if not tot.empty:
                        val = max(to_num(x) for x in tot["trmend_posesn_stock_qota_rt"])
                        if val > 0:
                            return val

            # 2순위: 요약행이 없거나 0이면 본인/특수관계인 개별 지분율 합산
            if "trmend_posesn_stock_qota_rt" in df.columns:
                indiv = df[~df.get("nm", pd.Series([""]*len(df))).astype(str).str.contains("계|합계", na=False)]
                val_sum = round(sum(to_num(x) for x in indiv["trmend_posesn_stock_qota_rt"]), 2)
                if 0 < val_sum <= 100.0:
                    return val_sum
        except Exception:
            continue
    return 0.0

def classify_urgent_action(report_nm, flr_nm):
    """[긴급] 공시 제목과 제출인을 분석해 사이렌 등급 및 투자 행동 지침 부여"""
    if "공개매수" in report_nm:
        return "🚨🚨🚨 긴급 투자검토", f"{report_nm} (공개매수자: {flr_nm})"
    if "포괄적교환" in report_nm or "합병" in report_nm:
        return "🚨🚨 조건 정밀검토", f"{report_nm} (제출: {flr_nm})"
    if "상장폐지" in report_nm or "불성실공시" in report_nm or "매매거래정지" in report_nm:
        if "자진" in report_nm:
            return "🚨🚨🚨 긴급 투자검토", f"{report_nm} (자진상폐 트랙)"
        return "⛔ 투자 철회·주의", f"{report_nm} (시장조치·부실리스크: {flr_nm})"
    if "기업가치제고" in report_nm:
        return "🟡 투자 보류·검증", f"{report_nm} (소각·배당 구체성 확인 필요)"
    return "🚨 공시 확인필요", f"{report_nm} ({flr_nm})"

def evaluate_corp_by_criteria(code):
    """criteria.json 정량 기준점으로 개별 기업의 지배구조·PEF·재무건전성 검증"""
    major_rt = get_major_shareholder_pct(code)

    # 5% 이상 외부 PEF/펀드 지분율 (단순 공모운용사 제외)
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

    # 재무제표 (현금성자산, 이자발생부채, 부채총계, 자본총계)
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
    net_cash_억 = round((cash - interest_debt) / 100_000_000, 0)

    # criteria.json 기준점 대조 판정
    ta = CRITERIA.get("track_a_owner_delist", {})
    tb = CRITERIA.get("track_b_consortium", {})
    tc = CRITERIA.get("track_c_pef_driven", {})

    matched_track = None
    if fund_rt >= tc.get("min_pef_share_pct", 10.0) and (major_rt < 25.0 or fund_rt >= 25.0):
        matched_track = "Track C"
    elif (tb.get("min_major_share_pct", 25.0) <= major_rt <= tb.get("max_major_share_pct", 49.5)) and (fund_rt >= tb.get("min_external_fund_pct", 5.0)):
        matched_track = "Track B"
    elif major_rt >= ta.get("min_major_share_pct", 45.0) and debt_ratio <= ta.get("max_debt_ratio_pct", 85.0) and equity > 0:
        matched_track = "Track A"

    summary = f"최대주주 {major_rt:.1f}% · PEF/펀드 {fund_rt:.1f}% · 부채비율 {debt_ratio}% · 순현금 {int(net_cash_억):,}억"
    if fund_names:
        summary += f" [{', '.join(fund_names)}]"
    return matched_track, summary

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

        # [Part 1-1] 시장 전체 긴급 촉매 (사이렌 및 투자행동 상태 분류)
        hot_df = listed_disc[listed_disc["report_nm"].str.contains("공개매수|상장폐지|포괄적교환|기업가치제고", na=False)]
        for _, r in hot_df.iterrows():
            rcp = str(r["rcept_no"]).strip()
            if rcp in seen_rcp:
                continue
            seen_rcp.add(rcp)
            action_badge, desc_text = classify_urgent_action(r["report_nm"], r["flr_nm"])
            urgent_market.append({
                "종목명": f"{r['corp_name']}({r['stock_code']})",
                "상태": action_badge,
                "공시제목": desc_text,
                "접수일": r["rcept_dt"],
                "링크": f"https://dart.fss.or.kr/dsaf001/main.do?rcpNo={rcp}"
            })

        # [Part 1-2] 전 상장사 촉매 공시 기업 중 criteria.json 기준점 통과 신규 발굴
        trigger_df = listed_disc[listed_disc["report_nm"].str.contains("대량보유|자기주식|소유상황|기업가치제고", na=False)]
        checked_corps = {}

        for _, r in trigger_df.iterrows():
            code = str(r["stock_code"]).strip()
            name = str(r["corp_name"]).strip()
            rep_nm = r["report_nm"]
            flr_nm = r["flr_nm"]
            rcp = str(r["rcept_no"]).strip()

            # 단순투자(약식) 대량보유 공시 및 일반 공모자산운용사 공시 필터링
            is_simple_5pct = ("대량보유" in rep_nm) and ("약식" in rep_nm)
            is_excluded_fund = any(ex in flr_nm for ex in EXCLUDE_FUNDS)
            if EXCLUDE_SIMPLE and is_simple_5pct:
                continue
            if is_excluded_fund and ("대량보유" in rep_nm):
                continue

            if code not in checked_corps:
                if len(checked_corps) >= max_eval:
                    checked_corps[code] = (None, "")
                else:
                    checked_corps[code] = evaluate_corp_by_criteria(code)
                    time.sleep(0.15)

            matched_track, metric_summary = checked_corps[code]
            is_pef_general_filing = ("대량보유" in rep_nm) and ("일반" in rep_nm) and any(k in flr_nm for k in PEF_KEYWORDS)

            if not matched_track and is_pef_general_filing:
                matched_track = "Track C"

            if matched_track and code not in seen_track_corp[matched_track]:
                seen_track_corp[matched_track].add(code)
                seen_rcp.add(rcp)
                track_results[matched_track].append({
                    "종목명": f"{name}({code})",
                    "상태": "🆕 기준점통과 신규발굴",
                    "공시제목": f"{rep_nm} | {metric_summary}",
                    "접수일": r["rcept_dt"],
                    "링크": f"https://dart.fss.or.kr/dsaf001/main.do?rcpNo={rcp}"
                })

    # [Part 2] watchlist.json 별도 편입 종목 추가 감시
    sig_kw = ["대량보유", "소유상황", "자기주식", "공개매수", "주식매매", "합병", "분할", "기업가치", "주주총회"]
    for item in WATCHLIST:
        t_key = item.get("track", "Track A")
        if t_key not in track_results:
            track_results[t_key] = []
        code = str(item["code"]).strip()
        name = item["name"]
        note = item.get("note", "")

        disc = safe_dart_list(code, start=start_dt)
        matched_rows = []
        if not disc.empty and {"report_nm", "rcept_no"}.issubset(disc.columns):
            disc["report_nm"] = disc["report_nm"].fillna("").astype(str)
            matched = disc[disc["report_nm"].str.contains("|".join(sig_kw), na=False)]
            for _, r in matched.iterrows():
                rcp = str(r["rcept_no"]).strip()
                if rcp in seen_rcp:
                    continue
                seen_rcp.add(rcp)
                matched_rows.append({
                    "종목명": f"{name}({code})",
                    "상태": "🔥 관심종목 촉매",
                    "공시제목": r["report_nm"],
                    "접수일": r["rcept_dt"],
                    "링크": f"https://dart.fss.or.kr/dsaf001/main.do?rcpNo={rcp}"
                })

        if matched_rows:
            track_results[t_key].extend(matched_rows)
        else:
            track_results[t_key].append({
                "종목명": f"{name}({code})",
                "상태": "⏸️ 모니터링 유지",
                "공시제목": f"특이변동 없음 ({note})",
                "접수일": "-",
                "링크": f"https://dart.fss.or.kr/dsab007/main.do?option=corp&textCrpNm={code}"
            })
        time.sleep(0.15)

    for t_key in ["Track A", "Track B", "Track C"]:
        if not track_results[t_key]:
            track_results[t_key].append({
                "종목명": "-",
                "상태": "ℹ️ 금일 신규포착 0건",
                "공시제목": f"최근 {scan_days}일 내 해당 트랙 정량 기준점(criteria.json)을 충족한 신규 공시 기업이 없습니다.",
                "접수일": "-",
                "링크": "https://dart.fss.or.kr/dsac001/mainAll.do"
            })

    return urgent_market, track_results

def build_table_html(title, badge_color, rows):
    if not rows:
        return ""
    tr_html = ""
    for r in rows:
        st = r["상태"]
        if "⛔" in st:
            row_bg = "#fdecea"
            link_style = "color:#b31412; text-decoration:none; font-weight:bold;"
        elif "🚨🚨🚨" in st or "🔥" in st or "🆕" in st:
            row_bg = "#fff8f6"
            link_style = "color:#0b57d0; text-decoration:none; font-weight:bold;"
        elif "🟡" in st or "🚨🚨" in st:
            row_bg = "#fffdf2"
            link_style = "color:#333; text-decoration:none; font-weight:bold;"
        else:
            row_bg = "#ffffff"
            link_style = "color:#555; text-decoration:none;"

        tr_html += f"""
        <tr style="background-color:{row_bg};">
            <td style="padding:8px; border:1px solid #e0e0e0; white-space:nowrap;"><b>{r['종목명']}</b></td>
            <td style="padding:8px; border:1px solid #e0e0e0; white-space:nowrap;"><b>{st}</b></td>
            <td style="padding:8px; border:1px solid #e0e0e0;"><a href="{r['링크']}" style="{link_style}">{r['공시제목']}</a></td>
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
                    <th style="padding:8px; border:1px solid #e0e0e0; width:18%;">종목명(코드)</th>
                    <th style="padding:8px; border:1px solid #e0e0e0; width:21%;">상태 (투자판단)</th>
                    <th style="padding:8px; border:1px solid #e0e0e0;">공시제목 및 정량 기준점 분석</th>
                    <th style="padding:8px; border:1px solid #e0e0e0; width:11%;">접수일</th>
                </tr>
            </thead>
            <tbody>{tr_html}</tbody>
        </table>
    </div>
    """

def send_naver_email(urgent_market, track_results):
    kst_now = datetime.now(KST)
    today_str = kst_now.strftime("%Y-%m-%d")
    time_str = kst_now.strftime("%H:%M")

    cnt_a = sum(1 for r in track_results["Track A"] if ("🔥" in r["상태"] or "🆕" in r["상태"]))
    cnt_b = sum(1 for r in track_results["Track B"] if ("🔥" in r["상태"] or "🆕" in r["상태"]))
    cnt_c = sum(1 for r in track_results["Track C"] if ("🔥" in r["상태"] or "🆕" in r["상태"]))
    total_hot = len(urgent_market) + cnt_a + cnt_b + cnt_c

    subject = f"[DART 3-Track 전상장사 신규발굴 브리핑] {today_str} (포착 {total_hot}건)"

    header_html = f"""
    <div style="font-family:'Malgun Gothic', Arial, sans-serif; max-width:940px; margin:0 auto;">
        <h2 style="color:#0f2747; border-bottom:2px solid #0f2747; padding-bottom:8px;">
            📊 {today_str} ({time_str} KST) DART 3-Track 전 상장사 신규 발굴 브리핑
        </h2>
        <p style="font-size:13px; color:#444;">
            <b>criteria.json 정량 기준점(v2)</b>으로 국내 전 상장사를 스캔하여 <b>Track A(오너단독) · Track B(컨소시엄) · Track C(PEF 주도형)</b> 유효 후보만 정밀 추출합니다.
        </p>
        <table style="width:100%; border-collapse:separate; border-spacing:8px; margin-bottom:10px;">
            <tr>
                <td style="background:#d93025; color:#fff; padding:12px; border-radius:6px; text-align:center; width:25%;">
                    <div style="font-size:12px;">🚨 시장 긴급촉매</div>
                    <div style="font-size:20px; font-weight:bold; margin-top:4px;">{len(urgent_market)}건</div>
                </td>
                <td style="background:#1a73e8; color:#fff; padding:12px; border-radius:6px; text-align:center; width:25%;">
                    <div style="font-size:12px;">Track A (오너 단독형)</div>
                    <div style="font-size:20px; font-weight:bold; margin-top:4px;">발굴 {cnt_a}건</div>
                </td>
                <td style="background:#00897b; color:#fff; padding:12px; border-radius:6px; text-align:center; width:25%;">
                    <div style="font-size:12px;">Track B (컨소시엄 후보)</div>
                    <div style="font-size:20px; font-weight:bold; margin-top:4px;">발굴 {cnt_b}건</div>
                </td>
                <td style="background:#5e35b1; color:#fff; padding:12px; border-radius:6px; text-align:center; width:25%;">
                    <div style="font-size:12px;">Track C (PEF 주도형)</div>
                    <div style="font-size:20px; font-weight:bold; margin-top:4px;">발굴 {cnt_c}건</div>
                </td>
            </tr>
        </table>
    """

    sec_urgent = build_table_html("🚨 [긴급] 시장 전체 공개매수 · 상장폐지 · 밸류업 신규 공시", "#d93025", urgent_market)
    sec_a = build_table_html("🔵 Track A: 오너 단독 상폐형 (기준점: 최대주주 45%↑ · 부채비율 85%↓)", "#1a73e8", track_results["Track A"])
    sec_b = build_table_html("🟢 Track B: 컨소시엄 후보형 (기준점: 최대주주 25~49.5% + 외부펀드 5%↑)", "#00897b", track_results["Track B"])
    sec_c = build_table_html("🟣 Track C: PEF 주도형 (기준점: 사모펀드 10%↑ 또는 일반 5% 경영참여 · 단순투자 제외)", "#5e35b1", track_results["Track C"])

    full_html = header_html + sec_urgent + sec_a + sec_b + sec_c + "</div>"

    msg = MIMEMultipart("alternative")
    msg["Subject"] = Header(subject, "utf-8")
    msg["From"] = NAVER_USER
    msg["To"] = TO_EMAIL
    msg.attach(MIMEText(full_html, "html", "utf-8"))

    with smtplib.SMTP_SSL("smtp.naver.com", 465) as server:
        server.login(NAVER_USER, NAVER_PW)
        server.sendmail(NAVER_USER, TO_EMAIL, msg.as_string())
    print(f"✅ [{today_str} {time_str} KST] 네이버 메일({TO_EMAIL}) 개선된 3-Track 브리핑 발송 완료!")

if __name__ == "__main__":
    urgent, tracks = scan_all_tracks()
    send_naver_email(urgent, tracks)
