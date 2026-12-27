import html
from datetime import datetime
from typing import Any
from zoneinfo import ZoneInfo

KST = ZoneInfo("Asia/Seoul")
DART_VIEW_BASE = "https://dart.fss.or.kr/dsaf001/main.do?rcpNo="
NAVER_ITEM_URL = "https://finance.naver.com/item/main.naver?code="

TABLE_DEFS: list[dict[str, Any]] = [
    {
        "no": 1,
        "key": "buyback",
        "title": "자사주 취득·소각·배당·공개매수",
        "color": "#0f766e",
        "prefixes": ("P-01",),
        "validity": "30~60거래일",
        "win_rate": "74%",
        "comment": "주주환원(소각·공개매수)은 주당가치(EPS)를 직접 끌어올리는 핵심 시그널입니다.",
    },
    {
        "no": 2,
        "key": "contract",
        "title": "단일판매·공급계약 체결",
        "color": "#1d4ed8",
        "prefixes": ("P-02",),
        "validity": "10~20거래일",
        "win_rate": "71%",
        "comment": "계약금액의 매출 대비 비율과 납기 일정을 확인하고, 당일 급등(+4%↑) 추격은 피하세요.",
    },
    {
        "no": 3,
        "key": "earnings",
        "title": "잠정실적 · 영업이익 급증",
        "color": "#0369a1",
        "prefixes": ("P-03",),
        "validity": "20~40거래일",
        "win_rate": "67%",
        "comment": "서프라이즈 폭과 영업이익률 개선 지속 여부를 사업보고서로 교차 검증합니다.",
    },
    {
        "no": 4,
        "key": "major5",
        "title": "5% 대량보유 · 임원 장내매수",
        "color": "#4338ca",
        "prefixes": ("P-04",),
        "validity": "30~90거래일",
        "win_rate": "68%",
        "comment": "단순투자 대비 경영참여 목적 여부와 내부자 직접 장내매수 비중을 우선 확인합니다.",
    },
    {
        "no": 5,
        "key": "valueup",
        "title": "기업가치 제고(밸류업) 계획",
        "color": "#15803d",
        "prefixes": ("P-05",),
        "validity": "40~90거래일",
        "win_rate": "67%",
        "comment": "ROE 목표, 자사주 소각·배당성향 수치, 이행 일정이 명시된 공시를 선별합니다.",
    },
    {
        "no": 6,
        "key": "pef",
        "title": "제3자배정 · 전략적 투자(PEF)",
        "color": "#7e22ce",
        "prefixes": ("P-06", "P-07"),
        "validity": "20~60거래일",
        "win_rate": "66%",
        "comment": "발행가액 할인율과 보호예수 조건을 체크해 단기 오버행 위험을 구분합니다.",
    },
    {
        "no": 7,
        "key": "bearish",
        "title": "하락·지분희석·오버행·계약해지 경보",
        "color": "#b91c1c",
        "prefixes": ("P-08",),
        "validity": "주의·회피",
        "win_rate": "82%",
        "comment": "운영자금·채무상환 목적 CB/BW, 유상증자, 계약해지 공시는 회피·비중 축소를 우선합니다.",
        "is_danger": True,
    },
]


def _safe_float(val: Any, default: float | None = None) -> float | None:
    if val is None or isinstance(val, bool):
        return default
    try:
        return float(val)
    except (TypeError, ValueError):
        return default


def _classify_table(row: dict[str, Any]) -> str:
    code = str(row.get("pattern_code", "") or "").upper().strip()
    cat = str(row.get("category", "") or "").upper().strip()
    if cat == "BEARISH" or code.startswith("P-08"):
        return "bearish"
    for td in TABLE_DEFS:
        if td["key"] != "bearish" and any(code.startswith(p) for p in td["prefixes"]):
            return str(td["key"])
    return "major5"


def _grade_badge(score: float, is_danger: bool) -> str:
    if is_danger:
        return "<span style='background:#fee2e2;color:#991b1b;padding:2px 6px;border-radius:3px;font-weight:bold'>하락·희석 회피경보</span>"
    if score >= 20:
        return "<span style='background:#dcfce7;color:#166534;padding:2px 6px;border-radius:3px;font-weight:bold'>★최우선</span>"
    if score >= 15:
        return "<span style='background:#dbeafe;color:#1e40af;padding:2px 6px;border-radius:3px;font-weight:bold'>○유효</span>"
    return "<span style='background:#f3f4f6;color:#4b5563;padding:2px 6px;border-radius:3px'>▲저득점·관망</span>"


def _render_kpi_card(label: str, count: int, color: str) -> str:
    return (
        f"<td style='width:12.5%;padding:8px 4px;text-align:center;border:1px solid #e5e7eb;"
        f"background:#f9fafb;border-top:3px solid {color}'>"
        f"<div style='font-size:11px;color:#4b5563'>{html.escape(label)}</div>"
        f"<div style='font-size:18px;font-weight:bold;color:{color};margin-top:2px'>{count}</div>"
        f"</td>"
    )


def _fmt_metrics(r: dict[str, Any]) -> str:
    parts: list[str] = []
    pbr = _safe_float(r.get("pbr"))
    per = _safe_float(r.get("per"))
    dy = _safe_float(r.get("div_yield"))
    if pbr is not None:
        parts.append(f"PBR {pbr:.2f}배")
    if per is not None:
        parts.append(f"PER {per:.1f}배")
    if dy is not None:
        parts.append(f"배당 {dy:.1f}%")
    return ", ".join(parts)


def _stock_link(corp: str, code: str) -> str:
    esc_corp = html.escape(corp)
    clean_code = "".join(ch for ch in code if ch.isalnum())
    if clean_code:
        return (
            f"<a href='{NAVER_ITEM_URL}{clean_code}' "
            f"style='color:#1d4ed8;font-weight:bold;text-decoration:none'>{esc_corp}({clean_code})</a>"
        )
    return f"<span style='color:#1d4ed8;font-weight:bold'>{esc_corp}</span>"


def _dart_link(rcept_no: str, text: str) -> str:
    esc_text = html.escape(text)
    clean_no = "".join(ch for ch in rcept_no if ch.isalnum())
    if clean_no:
        return f"<a href='{DART_VIEW_BASE}{clean_no}' style='color:#111827;text-decoration:none'>{esc_text}</a>"
    return esc_text


def _render_signal_table(td_def: dict[str, Any], items: list[dict[str, Any]]) -> str:
    is_danger = bool(td_def.get("is_danger", False))
    header_bg = str(td_def["color"])
    row_bg = "#fff5f5" if is_danger else "#ffffff"
    title = f"[표 {td_def['no']}] {td_def['title']} ({len(items)}건)"

    if not items:
        return (
            f"<h3 style='margin:20px 0 6px;padding:7px 10px;background:{header_bg};color:#fff;"
            f"border-radius:4px;font-size:13px'>{html.escape(title)}</h3>"
            f"<p style='font-size:12px;color:#6b7280;margin:4px 0 12px'>금회 포착된 해당 유형 공시가 없습니다.</p>"
        )

    ordered = sorted(items, key=lambda x: _safe_float(x.get("total_score"), 0.0) or 0.0, reverse=True)
    trs: list[str] = []
    for idx, r in enumerate(ordered, 1):
        corp = str(r.get("corp_name", "") or "")
        code = str(r.get("stock_code", "") or "").strip()
        p_code = html.escape(str(r.get("pattern_code", "") or ""))
        p_label = html.escape(str(r.get("pattern_label", "") or ""))
        report_nm = str(r.get("report_nm", "") or "")
        rcept_no = str(r.get("rcept_no", "") or "").strip()
        score = _safe_float(r.get("total_score"), 0.0) or 0.0

        chg = _safe_float(r.get("change_pct"))
        chg_str = f" ({chg:+.1f}%)" if chg is not None else ""
        surge_badge = (
            " <span style='background:#fef3c7;color:#92400e;font-size:10px;padding:1px 4px;border-radius:2px'>▲ 당일급등 추격금지</span>"
            if (chg is not None and chg >= 4.0 and not is_danger)
            else ""
        )

        v_s = html.escape(str(r.get("value_score", "-") if r.get("value_score") is not None else "-"))
        d_s = html.escape(str(r.get("div_score", "-") if r.get("div_score") is not None else "-"))
        g_s = html.escape(str(r.get("growth_score", "-") if r.get("growth_score") is not None else "-"))
        score_detail = (
            f"<b>{score:.1f}점</b><br>"
            f"<span style='font-size:10px;color:#6b7280'>가치 {v_s} · 배당 {d_s} · 성장 {g_s}</span>"
        )

        sig_dir = html.escape(str(r.get("signal_dir") or ("하락/주의" if is_danger else "상승")))
        validity = html.escape(str(r.get("validity") or td_def["validity"]))
        win_rate = html.escape(str(r.get("win_rate") or td_def["win_rate"]))

        trs.append(
            f"<tr style='background:{row_bg}'>"
            f"<td style='text-align:center;border:1px solid #e5e7eb;padding:6px'>{idx}</td>"
            f"<td style='border:1px solid #e5e7eb;padding:6px;white-space:nowrap'>"
            f"{_stock_link(corp, code)}"
            f"<span style='font-size:11px;color:#374151'>{html.escape(chg_str)}</span>{surge_badge}</td>"
            f"<td style='border:1px solid #e5e7eb;padding:6px;white-space:nowrap;font-weight:bold;color:{header_bg}'>[{p_code}] {p_label}</td>"
            f"<td style='border:1px solid #e5e7eb;padding:6px;text-align:right;white-space:nowrap'>{score_detail}</td>"
            f"<td style='border:1px solid #e5e7eb;padding:6px;text-align:center;white-space:nowrap'>{_grade_badge(score, is_danger)}</td>"
            f"<td style='border:1px solid #e5e7eb;padding:6px'>{_dart_link(rcept_no, report_nm)}</td>"
            f"<td style='border:1px solid #e5e7eb;padding:6px;text-align:center;white-space:nowrap'>"
            f"<b>{sig_dir}</b><br><span style='font-size:10px;color:#4b5563'>{validity} · 승률 {win_rate}</span></td>"
            f"</tr>"
        )

    top_summary: list[str] = []
    for x in ordered[:3]:
        m = _fmt_metrics(x)
        m_txt = f", {m}" if m else ""
        sc = _safe_float(x.get("total_score"), 0.0) or 0.0
        top_summary.append(f"{x.get('corp_name', '')}[{sc:.1f}점{m_txt}]")
    top_names = ", ".join(top_summary)

    comment_box = (
        f"<div style='background:#f8fafc;border-left:3px solid {header_bg};padding:7px 10px;"
        f"font-size:11.5px;color:#334155;margin:0 0 16px'>"
        f"<b>상위: {html.escape(top_names)}</b> — {html.escape(str(td_def['comment']))}"
        f"</div>"
    )

    return (
        f"<h3 style='margin:20px 0 6px;padding:7px 10px;background:{header_bg};color:#fff;"
        f"border-radius:4px;font-size:13px'>{html.escape(title)}</h3>"
        f"<table style='border-collapse:collapse;width:100%;font-size:12px'>"
        f"<tr style='background:#f3f4f6'>"
        f"<th style='border:1px solid #e5e7eb;padding:6px'>순위</th>"
        f"<th style='border:1px solid #e5e7eb;padding:6px'>종목명(등락률)</th>"
        f"<th style='border:1px solid #e5e7eb;padding:6px'>패턴코드</th>"
        f"<th style='border:1px solid #e5e7eb;padding:6px'>총점(세부)</th>"
        f"<th style='border:1px solid #e5e7eb;padding:6px'>실행등급</th>"
        f"<th style='border:1px solid #e5e7eb;padding:6px'>DART 판단근거</th>"
        f"<th style='border:1px solid #e5e7eb;padding:6px'>방향·유효기간·승률</th>"
        f"</tr>"
        + "\n".join(trs)
        + f"</table>{comment_box}"
    )


def _render_table_0(three_track: dict[str, Any] | None) -> str:
    if not three_track:
        return ""
    merged = (
        list(three_track.get("Track A", []))
        + list(three_track.get("Track B", []))
        + list(three_track.get("Track C", []))
    )
    if not merged:
        return (
            "<h3 style='margin:22px 0 6px;padding:7px 10px;background:#1f2937;color:#fff;"
            "border-radius:4px;font-size:13px'>[표 0] 최근 3-Track 돌파군 (0건)</h3>"
            "<p style='font-size:12px;color:#6b7280'>금회 3-Track 기준점 통과 종목이 없습니다.</p>"
        )
    trs: list[str] = []
    for idx, r in enumerate(merged, 1):
        corp = str(r.get("corp_name", "") or "")
        code = str(r.get("stock_code", "") or "").strip()
        rep = str(r.get("report_nm", "") or "")
        summary = str(r.get("summary", "") or "")
        dt = html.escape(str(r.get("rcept_dt", "-") or "-"))
        rcept_no = str(r.get("rcept_no", "") or "").strip()
        trs.append(
            "<tr>"
            f"<td style='border:1px solid #e5e7eb;padding:6px;text-align:center'>{idx}</td>"
            f"<td style='border:1px solid #e5e7eb;padding:6px;white-space:nowrap'>{_stock_link(corp, code)}</td>"
            f"<td style='border:1px solid #e5e7eb;padding:6px'>{_dart_link(rcept_no, f'{rep} | {summary}')}</td>"
            f"<td style='border:1px solid #e5e7eb;padding:6px;text-align:center;white-space:nowrap'>{dt}</td>"
            "</tr>"
        )
    return (
        f"<h3 style='margin:22px 0 6px;padding:7px 10px;background:#1f2937;color:#fff;"
        f"border-radius:4px;font-size:13px'>[표 0] 최근 3-Track 돌파군 ({len(merged)}건)</h3>"
        f"<table style='border-collapse:collapse;width:100%;font-size:12px'>"
        "<tr style='background:#f3f4f6'><th style='border:1px solid #e5e7eb;padding:6px'>순위</th>"
        "<th style='border:1px solid #e5e7eb;padding:6px'>종목명</th>"
        "<th style='border:1px solid #e5e7eb;padding:6px'>공시 및 정량 지표</th>"
        "<th style='border:1px solid #e5e7eb;padding:6px'>접수일</th></tr>"
        + "\n".join(trs)
        + "</table>"
    )


def build_precision_signal_email(
    rows: list[dict[str, Any]],
    three_track: dict[str, Any] | None,
    slot_label: str,
    today_dash: str,
    prefix: str = "",
) -> tuple[str, str]:
    now_hhmm = datetime.now(KST).strftime("%H:%M")

    buckets: dict[str, list[dict[str, Any]]] = {str(td["key"]): [] for td in TABLE_DEFS}
    for r in rows:
        buckets[_classify_table(r)].append(r)

    track_cnt = 0
    if three_track:
        track_cnt = (
            len(three_track.get("Track A", []))
            + len(three_track.get("Track B", []))
            + len(three_track.get("Track C", []))
        )

    if rows:
        top = max(rows, key=lambda x: _safe_float(x.get("total_score"), 0.0) or 0.0)
        rest = max(len(rows) - 1, 0)
        top_score = _safe_float(top.get("total_score"), 0.0) or 0.0
        subject = (
            f"{prefix}[DART 시그널 포착] {top.get('corp_name', '')}({top.get('stock_code', '')} · "
            f"{top_score:.1f}점) 외 {rest}건 ({now_hhmm} KST)"
        )
    else:
        subject = f"{prefix}[DART 시그널 포착] {today_dash} 신규 포착 0건 ({now_hhmm} KST)"

    kpi_html = "".join([
        _render_kpi_card("3-Track", track_cnt, "#1f2937"),
        _render_kpi_card("자사주·환원", len(buckets["buyback"]), "#0f766e"),
        _render_kpi_card("단일판매", len(buckets["contract"]), "#1d4ed8"),
        _render_kpi_card("잠정실적", len(buckets["earnings"]), "#0369a1"),
        _render_kpi_card("5%·내부자", len(buckets["major5"]), "#4338ca"),
        _render_kpi_card("밸류업", len(buckets["valueup"]), "#15803d"),
        _render_kpi_card("제3자·PEF", len(buckets["pef"]), "#7e22ce"),
        _render_kpi_card("하락·희석", len(buckets["bearish"]), "#b91c1c"),
    ])

    tables_html = "\n".join(_render_signal_table(td, buckets[str(td["key"])]) for td in TABLE_DEFS)
    table_0_html = _render_table_0(three_track)

    body_html = f"""<!DOCTYPE html>
<html lang="ko"><head><meta charset="utf-8"><title>{html.escape(subject)}</title></head>
<body style="font-family:'Malgun Gothic',Arial,sans-serif;max-width:1040px;margin:0 auto;padding:16px;color:#111827;">
  <h2 style="margin:0 0 6px;color:#0f2747;border-bottom:2px solid #0f2747;padding-bottom:6px">
    {html.escape(subject)}
  </h2>
  <p style="margin:0 0 12px;font-size:12px;color:#4b5563">
    실행 회차: <b>{html.escape(slot_label)}</b> | 기준일: <b>{html.escape(today_dash)}</b> | 총 시그널: <b>{len(rows)}건</b>
    (총점 20점↑ 최우선 · 15점↑ 유효 · 당일 +4%↑ 급등 추격금지 경고 포함)
  </p>

  <table style="border-collapse:collapse;width:100%;margin-bottom:14px">
    <tr>{kpi_html}</tr>
  </table>

  {tables_html}
  {table_0_html}
</body></html>"""

    return subject, body_html
