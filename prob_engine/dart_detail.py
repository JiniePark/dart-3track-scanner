import io
import json
import os
import re
import time
import zipfile
import xml.etree.ElementTree as ET
from datetime import datetime, timedelta, timezone

import pandas as pd
import requests

KST = timezone(timedelta(hours=9))
DART_API_KEY = os.environ.get("DART_API_KEY", "").strip()
LOOKBACK_DAYS = int(os.environ.get("LOOKBACK_DAYS", "14"))
OUTPUT_CSV = "data/prob_ledger/event_details.csv"
SUMMARY_JSON = "data/prob_ledger/step1_latest_summary.json"
CORP_CACHE_JSON = "cache/corp_code_map.json"
WATCHLIST_PATH = "data/watchlist.json"

OUTPUT_COLS = [
    "stock_code", "rcept_dt", "rcept_no", "report_nm", "dart_url",
    "is_correction", "amount_info", "equity_ratio_snippet",
    "maturity_rate_snippet", "collateral_snippet", "purpose_snippet",
    "invalidation_status",
]

KEYWORDS = [
    "단기차입금", "타법인", "합병", "분할", "증자", "담보", "보증",
    "전환사채", "신주인수권부사채", "자기주식처분", "주식소각", "주식양수", "주식양도", "정정",
]
EXCLUDE_REPORT_KEYWORDS = ["주식등의대량보유", "소유상황보고서", "주식매수선택권", "주주명부폐쇄"]
BASE_URL = "https://opendart.fss.or.kr/api"


def load_target_stocks() -> list[str]:
    """환경변수(TARGET_STOCKS) -> data/watchlist.json -> 파일 없을 때만 기본값"""
    env_val = os.environ.get("TARGET_STOCKS", "").strip()
    if env_val:
        return [s.strip().zfill(6) for s in env_val.split(",") if s.strip().isdigit()]

    if os.path.exists(WATCHLIST_PATH):
        with open(WATCHLIST_PATH, "r", encoding="utf-8") as f:
            content = f.read().strip()
        data = json.loads(content) if content else []
        if isinstance(data, dict):
            for k in ("watchlist", "items", "stocks"):
                if isinstance(data.get(k), list):
                    data = data[k]
                    break
            else:
                data = []
        codes: list[str] = []
        seen = set()
        if isinstance(data, list):
            for x in data:
                raw = str(x.get("stock_code") or x.get("code") or "").strip() if isinstance(x, dict) else str(x).strip()
                if raw.isdigit():
                    sc = raw.zfill(6)
                    if sc not in seen:
                        seen.add(sc)
                        codes.append(sc)
        return codes

    return ["278470"]  # 파일이 아예 없을 때 초기 테스트 기본값


def download_corp_code_map(api_key: str) -> dict[str, str]:
    r = requests.get(f"{BASE_URL}/corpCode.xml", params={"crtfc_key": api_key}, timeout=30)
    r.raise_for_status()
    if not zipfile.is_zipfile(io.BytesIO(r.content)):
        raise RuntimeError(f"corpCode.xml ZIP 응답 오류: {r.text[:200]}")

    mapping: dict[str, str] = {}
    with zipfile.ZipFile(io.BytesIO(r.content)) as zf:
        xml_data = zf.read(zf.namelist()[0])
    root = ET.fromstring(xml_data)
    for item in root.findall("list"):
        sc = (item.findtext("stock_code") or "").strip()
        cc = (item.findtext("corp_code") or "").strip()
        if sc and cc:
            mapping[sc.zfill(6)] = cc

    os.makedirs(os.path.dirname(CORP_CACHE_JSON), exist_ok=True)
    with open(CORP_CACHE_JSON, "w", encoding="utf-8") as f:
        json.dump(mapping, f, ensure_ascii=False)
    return mapping


def get_corp_code_map(api_key: str, targets: list[str]) -> dict[str, str]:
    mapping: dict[str, str] = {}
    if os.path.exists(CORP_CACHE_JSON):
        with open(CORP_CACHE_JSON, "r", encoding="utf-8") as f:
            mapping = json.load(f)
        if all(sc in mapping for sc in targets):
            return mapping
    return download_corp_code_map(api_key)


def list_target_disclosures(api_key: str, corp_code: str, bgn_de: str, end_de: str) -> tuple[list[dict], bool]:
    r = requests.get(
        f"{BASE_URL}/list.json",
        params={"crtfc_key": api_key, "corp_code": corp_code, "bgn_de": bgn_de, "end_de": end_de, "page_count": 100},
        timeout=20,
    ).json()
    status = r.get("status")
    if status == "013":
        return [], False
    if status == "020":
        return [], True
    if status != "000":
        raise RuntimeError(f"OpenDART list.json 오류: {status} / {r.get('message')}")
    out = []
    for d in (r.get("list") or []):
        rnm = d.get("report_nm") or ""
        if any(ex in rnm for ex in EXCLUDE_REPORT_KEYWORDS):
            continue
        if any(k in rnm for k in KEYWORDS):
            out.append(d)
    return out, False


def decode_bytes_safe(raw_bytes: bytes) -> str:
    for enc in ("utf-8", "cp949", "euc-kr"):
        try:
            return raw_bytes.decode(enc)
        except UnicodeDecodeError:
            continue
    return raw_bytes.decode("utf-8", errors="ignore")


def fetch_document_text(api_key: str, rcept_no: str) -> tuple[str, bool]:
    r = requests.get(
        f"{BASE_URL}/document.xml",
        params={"crtfc_key": api_key, "rcept_no": rcept_no},
        timeout=30,
    )
    r.raise_for_status()
    if not zipfile.is_zipfile(io.BytesIO(r.content)):
        preview = decode_bytes_safe(r.content[:300])
        if "<status>020</status>" in preview or '"020"' in preview:
            return "", True
        return "", False

    texts = []
    with zipfile.ZipFile(io.BytesIO(r.content)) as zf:
        for name in zf.namelist():
            if name.lower().endswith((".xml", ".html", ".htm")):
                raw = decode_bytes_safe(zf.read(name))
                raw = re.sub(r"<(script|style)[^>]*>.*?</\1>", " ", raw, flags=re.IGNORECASE | re.DOTALL)
                clean = re.sub(r"<[^>]+>", " ", raw)
                texts.append(re.sub(r"\s+", " ", clean))
    return " ".join(texts), False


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
    eq_text = row.get("equity_ratio_snippet", "")
    m = re.search(r"자기자본\s*대비[^\d]{0,20}([\d.]+)", eq_text) or re.search(r"([\d.]+)\s*%", eq_text)
    if m:
        val = float(m.group(1))
        if 0 < val <= 10000 and val >= 20.0:
            return "TRIGGERED"

    col_text = row.get("collateral_snippet", "")
    if any(w in col_text for w in ("담보", "연대보증", "지급보증")):
        if not re.search(r"(담보|연대보증|지급보증)[^.]{0,18}(해당사항\s*없|해당\s*없|미제공|없음|없습|-?\s*없)", col_text):
            return "WATCH"
    return "CLEAR"


def main():
    if not DART_API_KEY:
        raise EnvironmentError("환경변수 DART_API_KEY가 설정되지 않았습니다.")

    os.makedirs(os.path.dirname(OUTPUT_CSV), exist_ok=True)
    if os.path.exists(OUTPUT_CSV) and os.path.getsize(OUTPUT_CSV) > 0:
        try:
            existing_df = pd.read_csv(OUTPUT_CSV, dtype={"stock_code": str, "rcept_no": str})
        except pd.errors.EmptyDataError:
            existing_df = pd.DataFrame(columns=OUTPUT_COLS)
    else:
        existing_df = pd.DataFrame(columns=OUTPUT_COLS)

    seen_rcept_nos = set(existing_df["rcept_no"].dropna().astype(str).tolist()) if not existing_df.empty else set()
    targets = load_target_stocks()
    corp_map = get_corp_code_map(DART_API_KEY, targets) if targets else {}

    end_dt = datetime.now(KST)
    bgn_dt = end_dt - timedelta(days=LOOKBACK_DAYS)
    bgn_de, end_de = bgn_dt.strftime("%Y%m%d"), end_dt.strftime("%Y%m%d")

    new_rows = []
    quota_hit = False
    for sc in targets:
        if quota_hit:
            break
        cc = corp_map.get(sc)
        if not cc:
            print(f"[SKIP] corp_code 매핑 없음: {sc}")
            continue
        disc_list, quota_hit = list_target_disclosures(DART_API_KEY, cc, bgn_de, end_de)
        if quota_hit:
            print("[ERROR] OpenDART 020 한도 초과로 list.json 중단")
            break
        for d in disc_list:
            rcept_no = str(d.get("rcept_no", "")).strip()
            if not rcept_no or rcept_no in seen_rcept_nos:
                continue
            report_nm = d.get("report_nm", "")
            text, doc_quota = fetch_document_text(DART_API_KEY, rcept_no)
            if doc_quota:
                print("[ERROR] OpenDART 020 한도 초과로 document.xml 중단")
                quota_hit = True
                break
            parsed = extract_key_fields(text, report_nm)
            row = {
                "stock_code": sc.zfill(6),
                "rcept_dt": d.get("rcept_dt", ""),
                "rcept_no": rcept_no,
                "report_nm": report_nm,
                "dart_url": f"https://dart.fss.or.kr/dsaf001/main.do?rcpNo={rcept_no}",
                **parsed,
            }
            row["invalidation_status"] = judge_status(row)
            new_rows.append(row)
            seen_rcept_nos.add(rcept_no)
            time.sleep(0.12)

    if new_rows:
        updated_df = pd.concat([existing_df, pd.DataFrame(new_rows)], ignore_index=True)
        updated_df.to_csv(OUTPUT_CSV, index=False, encoding="utf-8-sig")
    elif not os.path.exists(OUTPUT_CSV) or os.path.getsize(OUTPUT_CSV) == 0:
        pd.DataFrame(columns=OUTPUT_COLS).to_csv(OUTPUT_CSV, index=False, encoding="utf-8-sig")

    summary = {
        "updated_at": end_dt.strftime("%Y-%m-%d %H:%M:%S"),
        "timezone": "KST",
        "target_count": len(targets),
        "new_event_count": len(new_rows),
        "quota_hit": quota_hit,
        "triggered": [r for r in new_rows if r["invalidation_status"] == "TRIGGERED"],
        "watch": [r for r in new_rows if r["invalidation_status"] == "WATCH"],
    }
    with open(SUMMARY_JSON, "w", encoding="utf-8") as f:
        json.dump(summary, f, ensure_ascii=False, indent=2)

    print(
        f"[Step 1 자동화 완료] 대상 {len(targets)}종목 | 신규 원문 파싱 {len(new_rows)}건 | "
        f"TRIGGERED {len(summary['triggered'])}건 | WATCH {len(summary['watch'])}건 | quota_hit={quota_hit}"
    )


if __name__ == "__main__":
    main()
