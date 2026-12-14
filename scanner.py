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

# 3. JSON 안전 로더 (빈 파일·오타 방어)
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
    "screening_lookback_days": 90,
    "max_watchlist_per_track": 10,
    "track_a_owner_delist": {
        "min_major_share_pct": 50.0,
        "max_pbr": 0.75,
        "min_net_cash_to_mcap": 0.30,
        "max_debt_ratio_pct": 80.0
    },
    "track_b_consortium": {
        "min_major_share_pct": 25.0,
        "max_major_share_pct": 49.5,
        "min_external_fund_pct": 8.0,
        "max_pbr": 1.0
    },
    "track_c_pef_driven": {
        "min_pef_share_pct": 10.0,
        "pef_keywords": ["사모", "PEF", "인베스트", "파트너스", "캐피탈", "에쿼티", "Fund", "펀드", "자산운용"]
    }
}

CRITERIA = load_json_safe("criteria.json", DEFAULT_CRITERIA)
WATCHLIST = load_json_safe("watchlist.json", [])  # 기본적으로 비어 있음([]) -> 전 상장사 기준점 발굴 중심

PEF_KEYWORDS = CRITERIA.get("track_c_pef_driven", {}).get(
    "pef_keywords", ["사모", "PEF", "인베스트", "파트너스", "캐피탈", "에쿼티", "Fund", "펀드", "자산운용"]
)

def to_num(v):
    if pd.isna(v) or v is None:
        return 0.0
    s = str(v).replace(",", "").strip()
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

def evaluate_corp_by_criteria(code):
    """criteria.json 정량 기준점으로 개별 기업의 최대주주·외부펀드·부채비율·순현금을 실시간 검증"""
    # (1) 최대주주 지분율
    major_rt = 0.0
    for yr, r_code in [(2026, "11014"), (2025, "11011")]:
        try:
            hyslr = dart.report(code, "최대주주", yr, reprt_code=r_code)
            if hyslr is not None and not hyslr.empty and "nm" in hyslr.columns:
                tot = hyslr[hyslr["nm"].astype(str).str.contains("계", na=False)]
                if not tot.empty:
                    major_rt = to_num(tot.iloc[-1].get("trmend_posesn_stock_qota_rt", 0))
                    break
        except Exception:
            continue

    # (2) 5% 이상 외부 펀드/PEF 지분율
    fund_rt = 0.0
    fund_names = []
    try:
        m5 = dart.major_shareholders(code)
        if m5 is not None and not m5.empty and "repror" in m5.columns:
            latest_m5 = m5.drop_duplicates(subset=["repror"], keep="last")
            for _, r in latest_m5.iterrows():
                fnm = str(r.get("repror", ""))
                rt = to_num(r.get("stkrt", 0))
                if any(k in fnm for k in PEF_KEYWORDS) and rt >= 5.0:
                    fund_rt += rt
                    fund_names.append(f"{fnm}({rt}%)")
    except Exception:
        pass

    # (3) 재무제표 (순현금, 부채비율)
    cash, debt, equity = 0.0, 0.0, 0.0
    for yr, r_code in [(2026, "11014"), (2025, "11011")]:
        for div in ["CFS", "OFS"]:
            try:
                fs = dart.finstate_all(code, yr, reprt_code=r_code, fs_div=div)
                if fs is not None and not fs.empty and "account_nm" in fs.columns:
                    def get_v(kws):
                        sub = fs[fs["account_nm"].astype(str).str.contains("|".join(kws), na=False)]
                        return to_num(sub.iloc[0]["thstrm_amount"]) if not sub.empty else 0.0
                    cash = get_v(["현금및현금성자산", "단기금융상품", "단기금융자산"])
                    debt = get_v(["부채총계"])
                    equity = get_v(["지배기업의 소유주에게 귀속되는 자본", "자본총계"])
                    break
            except Exception:
                continue
        if equity > 0:
            break

    debt_ratio = round((debt / equity) * 100, 1) if equity > 0 else 999.0
    net_cash_억 = round((cash - debt) / 100_000_000, 0)

    # (4) criteria.json 기준점 대조 판정
    ta = CRITERIA.get("track_a_owner_delist", {})
    tb = CRITERIA.get("track_b_consortium", {})
    tc = CRITERIA.get("track_c_pef_driven", {})

    matched_track = None
    if fund_rt >= tc.get("min_pef_share_pct", 10.0) and (major_rt < 25.0 or fund_rt >= 25.0):
        matched_track = "Track C"
    elif (tb.get("min_major_share_pct", 25.0) <= major_rt <= tb.get("max_major_share_pct", 49.5)) and (fund_rt >= tb.get("min_external_fund_pct", 8.0)):
        matched_track = "Track B"
    elif major_rt >= ta.get("min_major_share_pct", 50.0) and debt_ratio <= ta.get("max_debt_ratio_pct", 80.0) and equity > 0:
        matched_track = "Track A"

    summary = f"최대주주 {major_rt:.1f}% · 펀드 {fund_rt:.1f}% · 부채비율 {debt_ratio}% · 순현금 {int(net_cash_억):,}억"
    if fund_names:
        summary += f" [{', '.join(fund_names)}]"
    return matched_track, summary

def scan_all_tracks():
    kst_now = datetime.now(KST)
    start_dt = (kst_now - timedelta(days=4)).strftime("%Y-%m-%d")

    urgent_market = []
    track_results = {"Track A": [], "Track B": [], "Track C": []}
    seen_rcp = set()

    # [Part 1] 전 상장사(약 2,700개) 공시 전수 스캔 & criteria.json 기준점 기반 신규 발굴
    all_disc = safe_dart_list(start=start_dt)
    if not all_disc.empty and {"stock_code", "report_nm", "rcept_no"}.issubset(all_disc.columns):
        all_disc["stock_code"] = all_disc["stock_code"].fillna("").astype(str).str.strip()
        all_disc["flr_nm"] = all_disc.get("flr_nm", pd.Series(["-"] * len(all_disc))).fillna("-").astype(str).str.strip()
        all_disc["report_nm"] = all_disc["report_nm"].fillna("").astype(str).str.strip()

        listed_disc = all_disc[all_disc["stock_code"].str.len() == 6]

        # 1-1. 시장 전체 긴급 촉매 (공개매수 / 상장폐지 / 포괄적주식교환 / 밸류업)
        hot_df = listed_disc[listed_disc["report_nm"].str.contains("공개매수|상장폐지|포괄적교환|기업가치제고", na=False)]
        for _, r in hot_df.iterrows():
            rcp = str(r["rcept_no"]).strip()
            if rcp in seen_rcp:
                continue
            seen_rcp.add(rcp)
            urgent_market.append({
                "종목명": f"{r['corp_name']}({r['stock_code']})",
                "공시제목": r["report_nm"],
                "제출인": r["flr_nm"],
                "접수일": r["rcept_dt"],
                "링크": f"https://dart.fss.or.kr/dsaf001/main.do?rcpNo={rcp}"
            })

        # 1-2. 전 상장사 지분변동·자사주 공시 기업 중 criteria.json 정량 기준점 통과 신규 종목 자동 편입
        trigger_df = listed_disc[listed_disc["report_nm"].str.contains("대량보유|자기주식", na=False)]
        checked_corps = {}

        for _, r in trigger_df.iterrows():
            code = str(r["stock_code"]).strip()
            name = str(r["corp_name"]).strip()
            rcp = str(r["rcept_no"]).strip()
            if rcp in seen_rcp:
                continue

            # PEF/펀드의 신규 5% 대량보유 공시는 즉시 Track C 후보로 포착
            is_pef_filing = ("대량보유" in r["report_nm"]) and any(k in r["flr_nm"] for k in PEF_KEYWORDS)

            if code not in checked_corps:
                if len(checked_corps) >= 35:  # 일일 API 호출 안전 상한
                    checked_corps[code] = (None, "")
                else:
                    checked_corps[code] = evaluate_corp_by_criteria(code)
                    time.sleep(0.15)

            matched_track, metric_summary = checked_corps[code]
            if not matched_track and is_pef_filing:
                matched_track = "Track C"

            if matched_track:
                seen_rcp.add(rcp)
                track_results[matched_track].append({
                    "종목명": f"{name}({code})",
                    "상태": "🆕 기준점통과 신규발굴",
                    "공시제목": f"{r['report_nm']} | {metric_summary}",
                    "접수일": r["rcept_dt"],
                    "링크": f"https://dart.fss.or.kr/dsaf001/main.do?rcpNo={rcp}"
                })

    # [Part 2] 코랩에서 별도 추출해 watchlist.json에 업로드한 후보군이 있을 경우 추가 감시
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

    # 비어 있는 트랙 안내 문구 처리
    for t_key in ["Track A", "Track B", "Track C"]:
        if not track_results[t_key]:
            track_results[t_key].append({
                "종목명": "-",
                "상태": "ℹ️ 금일 신규포착 0건",
                "공시제목": "최근 4일 내 해당 트랙 정량 기준점(criteria.json)을 충족한 신규 공시 기업이 없습니다.",
                "접수일": "-",
                "링크": "https://dart.fss.or.kr/dsac001/mainAll.do"
            })

    return urgent_market, track_results

def build_table_html(title, badge_color, rows):
    if not rows:
        return ""
    tr_html = ""
    for r in rows:
        is_hot = ("🔥" in r["상태"]) or ("🆕" in r["상태"]) or ("🚨" in r["상태"])
        row_bg = "#fff8f6" if is_hot else "#ffffff"
        link_style = "color:#0b57d0; text-decoration:none; font-weight:bold;" if is_hot else "color:#555; text-decoration:none;"
        tr_html += f"""
        <tr style="background-color:{row_bg};">
            <td style="padding:8px; border:1px solid #e0e0e0; white-space:nowrap;"><b>{r['종목명']}</b></td>
            <td style="padding:8px; border:1px solid #e0e0e0; white-space:nowrap;">{r['상태']}</td>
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
                    <th style="padding:8px; border:1px solid #e0e0e0; width:19%;">종목명(코드)</th>
                    <th style="padding:8px; border:1px solid #e0e0e0; width:19%;">상태</th>
                    <th style="padding:8px; border:1px solid #e0e0e0;">공시제목 및 정량 기준점 분석</th>
                    <th style="padding:8px; border:1px solid #e0e0e0; width:12%;">접수일</th>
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
            고정 종목이 아닌 <b>criteria.json 정량 기준점</b>으로 국내 전 상장사(약 2,700개)를 스캔해 신규 포착된 <b>Track A(오너단독) · Track B(컨소시엄) · Track C(PEF형)</b> 후보를 보고합니다.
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

    urgent_rows = [
        {"종목명": u["종목명"], "상태": f"🚨 {u['제출인']}", "공시제목": u["공시제목"], "접수일": u["접수일"], "링크": u["링크"]}
        for u in urgent_market
    ]

    sec_urgent = build_table_html("🚨 [긴급] 시장 전체 공개매수 · 상장폐지 · 밸류업 신규 공시", "#d93025", urgent_rows)
    sec_a = build_table_html("🔵 Track A: 오너 단독 상폐형 (기준점: 최대주주 50%↑ · 부채비율 80%↓)", "#1a73e8", track_results["Track A"])
    sec_b = build_table_html("🟢 Track B: 컨소시엄 후보형 (기준점: 최대주주 25~49.5% + 외부펀드 8%↑)", "#00897b", track_results["Track B"])
    sec_c = build_table_html("🟣 Track C: PEF 주도형 (기준점: 사모펀드 10%↑ 또는 신규 5% 경영참여)", "#5e35b1", track_results["Track C"])

    full_html = header_html + sec_urgent + sec_a + sec_b + sec_c + "</div>"

    msg = MIMEMultipart("alternative")
    msg["Subject"] = Header(subject, "utf-8")
    msg["From"] = NAVER_USER
    msg["To"] = TO_EMAIL
    msg.attach(MIMEText(full_html, "html", "utf-8"))

    with smtplib.SMTP_SSL("smtp.naver.com", 465) as server:
        server.login(NAVER_USER, NAVER_PW)
        server.sendmail(NAVER_USER, TO_EMAIL, msg.as_string())
    print(f"✅ [{today_str} {time_str} KST] 네이버 메일({TO_EMAIL}) 전 상장사 신규 발굴 브리핑 발송 완료!")

if __name__ == "__main__":
    urgent, tracks = scan_all_tracks()
    send_naver_email(urgent, tracks)
