import io
import json
import os
import re
import zipfile
import xml.etree.ElementTree as ET
from datetime import datetime, timedelta

import pandas as pd
import requests

DART_API_KEY = os.environ.get("DART_API_KEY", "").strip()
LOOKBACK_DAYS = int(os.environ.get("LOOKBACK_DAYS", "14"))
OUTPUT_CSV = "data/prob_ledger/event_details.csv"
SUMMARY_JSON = "data/prob_ledger/step1_latest_summary.json"
CORP_CACHE_JSON = "cache/corp_code_map.json"
WATCHLIST_PATH = "data/watchlist.json"

KEYWORDS = ["단기차입금", "타법인", "주식", "합병", "증자", "담보", "보증", "정정"]
BASE_URL = "https://opendart.fss.or.kr/api"


def load_target_stocks() -> list[str]:
    """환경변수(TARGET_STOCKS) -> data/watchlist.json -> 기본값 순으로 종목 리스트 로드"""
    env_val = os.environ.get("TARGET_STOCKS", "").strip()
    if env_val:
        return [s.strip().zfill(6) for s in env_val.split(",") if s.strip()]
    if os.path.exists(WATCHLIST_PATH):
        with open(WATCHLIST_PATH, "r", encoding="utf-8") as f:
            data = json.load(f)
        if isinstance(data, list):
            return [str(x.get("stock_code", x)).zfill(6) if isinstance(x, dict) else str(x).zfill(6) for x in data]
    return ["278470"]  # 초기 테스트 기본값(에이피알)


def get_corp_code_map(api_key: str) -> dict[str, str]:
    """corpCode.xml ZIP을 캐싱해 매 실행 시 불필요한 대용량 다운로드 방지"""
    if os.path.exists(CORP_CACHE_JSON):
        with open(CORP_CACHE_JSON, "r", encoding="utf-8") as f:
            return json.load(f)

    r = requests.get(f"{BASE_URL}/corpCode.xml", params={"crtfc_key": api_key}, timeout=30)
    r.raise_for_status()
    mapping = {}
    with zipfile.ZipFile(io.BytesIO(r.content)) as zf:
        xml_data = zf.read(zf.namelist()[0])
    root = ET.fromstring(xml_data)
    for item in root.findall("list"):
        sc = (item.findtext("stock_code") or "").strip()
        cc = (item.findtext("corp_code") or "").strip()
        if sc and cc:
            mapping[sc] = cc

    os.makedirs(os.path.dirname(CORP_CACHE_JSON), exist_ok=True)
    with open(CORP_CACHE_JSON, "w", encoding="utf-8") as f:
        json.dump(mapping, f, ensure_ascii=False)
    return mapping


def list_target_disclosures(api_key: str, corp_code: str, bgn_de: str, end_de: str) -> list[dict]:
    r = requests.get(
        f"{BASE_URL}/list.json",
        params={"crtfc_key": api_key, "corp_code": corp_code, "bgn_de": bgn_de, "end_de": end_de, "page_count": 100},
        timeout=20,
    ).json()
    if r.get("status") == "013":  # 조회된 데이터 없음
        return []
    if r.get("status") != "000":
        raise RuntimeError(f"OpenDART list.json 오류: {r.get('status')} / {r.get('message')}")
    return [d for d in (r.get("list") or []) if any(k in (d.get("report_nm") or "") for k in KEYWORDS)]


def fetch_document_text(api_key: str, rcept_no: str) -> str:
    r = requests.get(
        f"{BASE_URL}/document.xml",
        params={"crtfc_key": api_key, "rcept_no": rcept_no},
        timeout=30,
    )
    r.raise_for_status()
    texts = []
    with zipfile.ZipFile(io.BytesIO(r.content)) as zf:
        for name in zf.namelist():
            if name.lower().endswith((".xml", ".html", ".htm")):
                raw = zf.read(name).decode("utf-8", errors="ignore")
                clean = re.sub(r"<[^>]+>", " ", raw)
                texts.append(re.sub(r"\s+", " ", clean))
    return " ".join(texts)


def extract_key_fields(text: str, report_nm: str) -> dict:
    def find_snippet(pattern: str, max_len: int = 80) -> str:
        m = re.search(pattern, text)
        if not m:
            return "미확인"
        return text[max(0, m.start() - 10) : min(len(text), m.end() + max_len)].strip()

    return {
        "is_correction": "정정" in report_nm,
        "amount_info": find_snippet(r"(차입금액|취득금액|양수금액|증가금액)[^\d]{0,20}[\d,]+"),
        "equity_ratio_snippet": find_snippet(r"(자기자본\s*대비|자기자본대비)[^\d]{0,20}[\d.]+"),
        "maturity_rate_snippet": find_snippet(r"(차입기간|만기|이자율|금리)[^.]{0,60}"),
        "collateral_snippet": find_snippet(r"(담보|연대보증|지급보증)[^.]{0,60}"),
        "purpose_snippet": find_snippet(r"(차입목적|취득목적|자금\s*사용|사용목적)[^.]{0,60}"),
    }


def judge_status(row: dict) -> str:
    # 1) 자기자본 대비 비율: "자기자본대비(%)(A/C) 71.77" 및 "71.77%" 양쪽 패턴 모두 인식
    eq_text = row.get("equity_ratio_snippet", "")
    m = re.search(r"자기자본\s*대비[^\d]{0,20}([\d.]+)", eq_text) or re.search(r"([\d.]+)\s*%", eq_text)
    if m and float(m.group(1)) >= 20.0:
        return "TRIGGERED"

    # 2) 담보·연대보증: 부정문("해당사항 없", "없습니다") 제외 후 판정
    col_text = row.get("collateral_snippet", "")
    if any(w in col_text for w in ("담보", "연대보증", "지급보증")):
        if not re.search(r"(담보제공|연대보증|지급보증)\s*(해당사항\s*)?없", col_text):
            return "WATCH"
    return "CLEAR"


def main():
    if not DART_API_KEY:
        raise EnvironmentError("환경변수 DART_API_KEY가 설정되지 않았습니다.")

    os.makedirs(os.path.dirname(OUTPUT_CSV), exist_ok=True)
    existing_df = pd.read_csv(OUTPUT_CSV, dtype={"stock_code": str, "rcept_no": str}) if os.path.exists(OUTPUT_CSV) else pd.DataFrame()
    seen_rcept_nos = set(existing_df["rcept_no"].tolist()) if not existing_df.empty else set()

    corp_map = get_corp_code_map(DART_API_KEY)
    targets = load_target_stocks()

    end_dt = datetime.now()
    bgn_dt = end_dt - timedelta(days=LOOKBACK_DAYS)
    bgn_de, end_de = bgn_dt.strftime("%Y%m%d"), end_dt.strftime("%Y%m%d")

    new_rows = []
    for sc in targets:
        cc = corp_map.get(sc)
        if not cc:
            print(f"[SKIP] corp_code 매핑 없음: {sc}")
            continue
        for d in list_target_disclosures(DART_API_KEY, cc, bgn_de, end_de):
            rcept_no = str(d.get("rcept_no", ""))
            if not rcept_no or rcept_no in seen_rcept_nos:
                continue
            report_nm = d.get("report_nm", "")
            text = fetch_document_text(DART_API_KEY, rcept_no)
            parsed = extract_key_fields(text, report_nm)
            row = {
                "stock_code": sc,
                "rcept_dt": d.get("rcept_dt", ""),
                "rcept_no": rcept_no,
                "report_nm": report_nm,
                "dart_url": f"https://dart.fss.or.kr/dsaf001/main.do?rcpNo={rcept_no}",
                **parsed,
            }
            row["invalidation_status"] = judge_status(row)
            new_rows.append(row)
            seen_rcept_nos.add(rcept_no)

    if new_rows:
        updated_df = pd.concat([existing_df, pd.DataFrame(new_rows)], ignore_index=True)
        updated_df.to_csv(OUTPUT_CSV, index=False, encoding="utf-8-sig")
    elif not os.path.exists(OUTPUT_CSV):
        pd.DataFrame().to_csv(OUTPUT_CSV, index=False, encoding="utf-8-sig")

    summary = {
        "updated_at": end_dt.strftime("%Y-%m-%d %H:%M:%S"),
        "target_count": len(targets),
        "new_event_count": len(new_rows),
        "triggered": [r for r in new_rows if r["invalidation_status"] == "TRIGGERED"],
        "watch": [r for r in new_rows if r["invalidation_status"] == "WATCH"],
    }
    with open(SUMMARY_JSON, "w", encoding="utf-8") as f:
        json.dump(summary, f, ensure_ascii=False, indent=2)

    print(f"[Step 1 자동화 완료] 대상 {len(targets)}종목 | 신규 원문 파싱 {len(new_rows)}건 | TRIGGERED {len(summary['triggered'])}건 | WATCH {len(summary['watch'])}건")


if __name__ == "__main__":
    main()
