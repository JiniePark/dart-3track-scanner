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

# 3. 감시 유니버스(watchlist.json) 및 기준 키워드(criteria.json) 로드
DEFAULT_WATCHLIST = [
    {"track": "Track A", "code": "028100", "name": "동아지질", "note": "지배+자사주 70.6% · 순현금 1,078억"},
    {"track": "Track A", "code": "007700", "name": "F&F홀딩스", "note": "지배+자사주 91.8% · PBR 0.2배대"},
    {"track": "Track A", "code": "078000", "name": "텔코웨어", "note": "자사주 소각·자진상폐 모멘텀"},
    {"track": "Track A", "code": "000020", "name": "동화약품", "note": "PBR 0.35배 밸류업 정정"},
    {"track": "Track B", "code": "000700", "name": "유수홀딩스", "note": "최대주주 37.2%+Miri 15.3% 공개매수 진행중"},
    {"track": "Track C", "code": "950170", "name": "JTC", "note": "PEF 지배 · 공개매수/콜옵션 이력"},
]

if os.path.exists("watchlist.json"):
    with open("watchlist.json", "r", encoding="utf-8") as f:
        WATCHLIST = json.load(f)
else:
    WATCHLIST = DEFAULT_WATCHLIST

DEFAULT_PEF_KEYWORDS = ["사모", "PEF", "인베스트", "파트너스", "캐피탈", "홀딩스유한", "에쿼티", "Fund", "펀드", "자산운용"]
if os.path.exists("criteria.json"):
    with open("criteria.json", "r", encoding="utf-8") as f:
        _crit = json.load(f)
    PEF_KEYWORDS = _crit.get("track_c_pef_driven", {}).get("pef_keywords", DEFAULT_PEF_KEYWORDS)
else:
    PEF_KEYWORDS = DEFAULT_PEF_KEYWORDS

def safe_dart_list(*args, **kwargs):
    try:
        res = dart.list(*args, **kwargs)
        return res if isinstance(res, pd.DataFrame) else pd.DataFrame()
    except Exception as e:
        print(f"⚠️ DART 조회 예외 무시 ({args}, {kwargs}): {e}")
        return pd.DataFrame()

def scan_all_tracks():
    kst_now = datetime.now(KST)
    start_dt = (kst_now - timedelta(days=4)).strftime("%Y-%m-%d")

    urgent_market = []
    track_results = {"Track A": [], "Track B": [], "Track C": []}
    seen_market_rcp = set()

    # [Part 1] 시장 전체 긴급 공개매수/상폐 및 PEF 신규 5% 대량보유 자동 스캔
    all_disc = safe_dart_list(start=start_dt)
    if not all_disc.empty and {"stock_code", "report_nm", "rcept_no"}.issubset(all_disc.columns):
        all_disc["stock_code"] = all_disc["stock_code"].fillna("").astype(str).str.strip()
        all_disc["flr_nm"] = all_disc.get("flr_nm", pd.Series(["-"] * len(all_disc))).fillna("-").astype(str).str.strip()
        all_disc["report_nm"] = all_disc["report_nm"].fillna("").astype(str).str.strip()

        listed_disc = all_disc[all_disc["stock_code"].str.len() == 6]

        hot_df = listed_disc[listed_disc["report_nm"].str.contains("공개매수|상장폐지|포괄적교환|기업가치제고", na=False)]
        for _, r in hot_df.iterrows():
            rcp = str(r["rcept_no"]).strip()
            if rcp in seen_market_rcp:
                continue
            seen_market_rcp.add(rcp)
            urgent_market.append({
                "종목명": f"{r['corp_name']}({r['stock_code']})",
                "공시제목": r["report_nm"],
                "제출인": r["flr_nm"],
                "접수일": r["rcept_dt"],
                "링크": f"https://dart.fss.or.kr/dsaf001/main.do?rcpNo={rcp}"
            })

        pef_5pct = listed_disc[
            listed_disc["report_nm"].str.contains("대량보유", na=False) &
            listed_disc["flr_nm"].str.contains("|".join(PEF_KEYWORDS), na=False)
        ]
        for _, r in pef_5pct.iterrows():
            rcp = str(r["rcept_no"]).strip()
            if rcp in seen_market_rcp:
                continue
            seen_market_rcp.add(rcp)
            track_results["Track C"].append({
                "종목명": f"{r['corp_name']}({r['stock_code']})",
                "상태": "🆕 시장신규포착(PEF 5%)",
                "공시제목": f"[{r['flr_nm']}] {r['report_nm']}",
                "접수일": r["rcept_dt"],
                "링크": f"https://dart.fss.or.kr/dsaf001/main.do?rcpNo={rcp}"
            })

    # [Part 2] Track A / B / C Watchlist 종목별 정밀 공시 추적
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
        seen_item_rcp = set()

        if not disc.empty and {"report_nm", "rcept_no"}.issubset(disc.columns):
            disc["report_nm"] = disc["report_nm"].fillna("").astype(str)
            matched = disc[disc["report_nm"].str.contains("|".join(sig_kw), na=False)]
            for _, r in matched.iterrows():
                rcp = str(r["rcept_no"]).strip()
                if rcp in seen_item_rcp:
                    continue
                seen_item_rcp.add(rcp)
                matched_rows.append({
                    "종목명": f"{name}({code})",
                    "상태": "🔥 신규촉매발생",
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
        time.sleep(0.2)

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
                    <th style="padding:8px; border:1px solid #e0e0e0;">공시제목 및 핵심 요약</th>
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

    cnt_a = sum(1 for r in track_results["Track A"] if "🔥" in r["상태"])
    cnt_b = sum(1 for r in track_results["Track B"] if "🔥" in r["상태"])
    cnt_c = sum(1 for r in track_results["Track C"] if ("🔥" in r["상태"] or "🆕" in r["상태"]))
    total_hot = len(urgent_market) + cnt_a + cnt_b + cnt_c

    subject = f"[DART 3-Track 공개매수·PEF Daily 감사] {today_str} (신규촉매 {total_hot}건)"

    header_html = f"""
    <div style="font-family:'Malgun Gothic', Arial, sans-serif; max-width:940px; margin:0 auto;">
        <h2 style="color:#0f2747; border-bottom:2px solid #0f2747; padding-bottom:8px;">
            📊 {today_str} ({time_str} KST) DART 3-Track 공개매수 · 지분촉매 통합 브리핑
        </h2>
        <p style="font-size:13px; color:#444;">
            08:10 장전 브리핑 · 08:30 KRX 동시호가 및 09:00 정규장 개장 전 <b>Track A(오너단독) · Track B(컨소시엄) · Track C(PEF형)</b> 최신 공시를 한눈에 점검합니다.
        </p>
        <table style="width:100%; border-collapse:separate; border-spacing:8px; margin-bottom:10px;">
            <tr>
                <td style="background:#d93025; color:#fff; padding:12px; border-radius:6px; text-align:center; width:25%;">
                    <div style="font-size:12px;">🚨 시장 긴급촉매</div>
                    <div style="font-size:20px; font-weight:bold; margin-top:4px;">{len(urgent_market)}건</div>
                </td>
                <td style="background:#1a73e8; color:#fff; padding:12px; border-radius:6px; text-align:center; width:25%;">
                    <div style="font-size:12px;">Track A (오너 단독형)</div>
                    <div style="font-size:20px; font-weight:bold; margin-top:4px;">신규 {cnt_a}건</div>
                </td>
                <td style="background:#00897b; color:#fff; padding:12px; border-radius:6px; text-align:center; width:25%;">
                    <div style="font-size:12px;">Track B (컨소시엄 후보)</div>
                    <div style="font-size:20px; font-weight:bold; margin-top:4px;">신규 {cnt_b}건</div>
                </td>
                <td style="background:#5e35b1; color:#fff; padding:12px; border-radius:6px; text-align:center; width:25%;">
                    <div style="font-size:12px;">Track C (PEF 주도형)</div>
                    <div style="font-size:20px; font-weight:bold; margin-top:4px;">신규 {cnt_c}건</div>
                </td>
            </tr>
        </table>
    """

    urgent_rows = [
        {"종목명": u["종목명"], "상태": f"🚨 {u['제출인']}", "공시제목": u["공시제목"], "접수일": u["접수일"], "링크": u["링크"]}
        for u in urgent_market
    ]

    sec_urgent = build_table_html("🚨 [긴급] 시장 전체 공개매수 · 상장폐지 · 밸류업 신규 공시", "#d93025", urgent_rows)
    sec_a = build_table_html("🔵 Track A: 오너 단독 상폐형 (지배+자사주 55% 이상 · 저PBR · 순현금)", "#1a73e8", track_results["Track A"])
    sec_b = build_table_html("🟢 Track B: 컨소시엄 후보형 (최대주주 25~49% + 2대 주주 펀드 연합 · 유수홀딩스 패턴)", "#00897b", track_results["Track B"])
    sec_c = build_table_html("🟣 Track C: PEF 주도형 (사모펀드 최대주주 · 신규 5% 경영참여 · 엑시트 사이클)", "#5e35b1", track_results["Track C"])

    full_html = header_html + sec_urgent + sec_a + sec_b + sec_c + "</div>"

    msg = MIMEMultipart("alternative")
    msg["Subject"] = Header(subject, "utf-8")
    msg["From"] = NAVER_USER
    msg["To"] = TO_EMAIL
    msg.attach(MIMEText(full_html, "html", "utf-8"))

    with smtplib.SMTP_SSL("smtp.naver.com", 465) as server:
        server.login(NAVER_USER, NAVER_PW)
        server.sendmail(NAVER_USER, TO_EMAIL, msg.as_string())
    print(f"✅ [{today_str} {time_str} KST] 네이버 메일({TO_EMAIL}) 3-Track 브리핑 발송 완료!")

if __name__ == "__main__":
    urgent, tracks = scan_all_tracks()
    send_naver_email(urgent, tracks)
