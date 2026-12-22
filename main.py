import io
import os
import re
import time
import zipfile
from datetime import datetime, timedelta
import requests
from bs4 import BeautifulSoup

DART_API_KEY = os.environ["DART_API_KEY"]
NOTION_TOKEN = os.environ["NOTION_TOKEN"]
NOTION_DATABASE_ID = os.environ["NOTION_DATABASE_ID"]

EXCLUDE_SPAC = True  # 스팩(SPAC) 일정도 보고 싶으면 False로 변경
LOOKBACK_DAYS = 30   # 최근 30일 이내 접수된 증권신고서 조회

NOTION_HEADERS = {
    "Authorization": f"Bearer {NOTION_TOKEN}",
    "Notion-Version": "2022-06-28",
    "Content-Type": "application/json",
}


def parse_korean_date_range(text: str):
    """'2026년 12월 28일 ~ 2026년 12월 29일', '2026.12.28~29' 등을 (start, end) ISO 형식으로 변환"""
    if not text:
        return None, None

    cleaned = re.sub(r"\s+", " ", text)
    full_matches = re.findall(r"(20\d{2})\s*[년.\-/]\s*(\d{1,2})\s*[월.\-/]\s*(\d{1,2})", cleaned)

    if len(full_matches) >= 2:
        y1, m1, d1 = map(int, full_matches[0])
        y2, m2, d2 = map(int, full_matches[1])
        start = f"{y1:04d}-{m1:02d}-{d1:02d}"
        end = f"{y2:04d}-{m2:02d}-{d2:02d}"
        return start, (end if end != start else None)

    if len(full_matches) == 1:
        y1, m1, d1 = map(int, full_matches[0])
        start = f"{y1:04d}-{m1:02d}-{d1:02d}"
        # '2026년 12월 28일 ~ 29일' 또는 '~ 1월 2일' 형태 보조 처리
        tail_md = re.search(r"[~\-]\s*(\d{1,2})\s*[월.\-/]\s*(\d{1,2})", cleaned)
        if tail_md:
            m2, d2 = map(int, tail_md.groups())
            y2 = y1 + 1 if m2 < m1 else y1
            end = f"{y2:04d}-{m2:02d}-{d2:02d}"
            return start, (end if end != start else None)

        tail_d = re.search(r"[~\-]\s*(\d{1,2})\s*일?", cleaned)
        if tail_d:
            d2 = int(tail_d.group(1))
            if d2 > d1:
                end = f"{y1:04d}-{m1:02d}-{d2:02d}"
                return start, end

        return start, None

    return None, None


def fetch_ipo_filings(bgn_de: str, end_de: str):
    """최근 지분증권 증권신고서 중 기업별 최신 접수건 1건씩 반환"""
    url = "https://opendart.fss.or.kr/api/list.json"
    latest_by_corp = {}
    page_no = 1

    while True:
        params = {
            "crtfc_key": DART_API_KEY,
            "bgn_de": bgn_de,
            "end_de": end_de,
            "pblntf_ty": "C",
            "page_no": page_no,
            "page_count": 100,
        }
        res = requests.get(url, params=params, timeout=30).json()
        if res.get("status") != "000":
            break

        for item in res.get("list", []):
            report_nm = item.get("report_nm", "")
            corp_name = item.get("corp_name", "")
            corp_cls = item.get("corp_cls", "")
            corp_code = item.get("corp_code", "")

            if "증권신고서(지분증권)" not in report_nm:
                continue
            if corp_cls not in ("E", "N"):  # 비상장(기타법인) 및 코넥스 이전상장 대상
                continue
            if EXCLUDE_SPAC and ("기업인수목적" in corp_name or "스팩" in corp_name):
                continue

            # list.json은 최신순 정렬이므로 최초 등장 건이 가장 최근(정정 포함) 공시
            if corp_code not in latest_by_corp:
                latest_by_corp[corp_code] = item

        if page_no >= int(res.get("total_page", 1)):
            break
        page_no += 1

    return list(latest_by_corp.values())


def fetch_estk_dates(corp_code: str, rcept_no: str, bgn_de: str, end_de: str):
    """OpenDART estkRs.json에서 청약기일(sbd), 납입기일(pymd) 추출"""
    url = "https://opendart.fss.or.kr/api/estkRs.json"
    params = {
        "crtfc_key": DART_API_KEY,
        "corp_code": corp_code,
        "bgn_de": bgn_de,
        "end_de": end_de,
    }
    res = requests.get(url, params=params, timeout=30).json()
    if res.get("status") != "000":
        return {}

    dates = {}
    for group in res.get("group", []):
        rows = group.get("list", [])
        # 최신 접수번호와 일치하는 행을 우선 탐색
        matched = [r for r in rows if r.get("rcept_no") == rcept_no]
        target_rows = matched if matched else rows[:1]

        for row in target_rows:
            if row.get("sbd") and "청약" not in dates:
                dates["청약"] = parse_korean_date_range(row["sbd"])
            if row.get("pymd") and "납입" not in dates:
                dates["납입"] = parse_korean_date_range(row["pymd"])

    return dates


def fetch_demand_forecast_date(rcept_no: str):
    """document.xml 원문 ZIP에서 '수요예측' 인근 날짜 구간 보조 추출"""
    url = "https://opendart.fss.or.kr/api/document.xml"
    try:
        resp = requests.get(url, params={"crtfc_key": DART_API_KEY, "rcept_no": rcept_no}, timeout=60)
        if resp.status_code != 200 or not resp.content.startswith(b"PK"):
            return None, None

        with zipfile.ZipFile(io.BytesIO(resp.content)) as zf:
            xml_name = next((n for n in zf.namelist() if n.endswith(".xml")), None)
            if not xml_name:
                return None, None
            raw = zf.read(xml_name).decode("utf-8", errors="ignore")

        text = re.sub(r"\s+", " ", BeautifulSoup(raw, "html.parser").get_text(" "))
        for match in re.finditer(r"수요예측\s*(?:일시|기간|일정)?", text):
            window = text[match.start(): match.start() + 180]
            start, end = parse_korean_date_range(window)
            if start:
                return start, end
    except Exception as e:
        print(f"[WARN] 수요예측 파싱 실패 ({rcept_no}): {e}")

    return None, None


def upsert_notion_event(corp_code: str, corp_name: str, event_type: str, start_date: str, end_date: str, rcept_no: str):
    """고유키(corp_code_일정유형) 기준으로 노션 DB에 생성(POST) 또는 수정(PATCH)"""
    unique_key = f"{corp_code}_{event_type}"
    dart_url = f"https://dart.fss.or.kr/dsaf001/main.do?rcpNo={rcept_no}"

    date_payload = {"start": start_date}
    if end_date:
        date_payload["end"] = end_date

    properties = {
        "이름": {"title": [{"text": {"content": f"[{corp_name}] {event_type}"}}]},
        "날짜": {"date": date_payload},
        "일정유형": {"select": {"name": event_type}},
        "기업명": {"rich_text": [{"text": {"content": corp_name}}]},
        "공시링크": {"url": dart_url},
        "고유키": {"rich_text": [{"text": {"content": unique_key}}]},
    }

    query_url = f"https://api.notion.com/v1/databases/{NOTION_DATABASE_ID}/query"
    q_res = requests.post(
        query_url,
        headers=NOTION_HEADERS,
        json={"filter": {"property": "고유키", "rich_text": {"equals": unique_key}}},
        timeout=30,
    )
    q_res.raise_for_status()
    existing = q_res.json().get("results", [])

    if existing:
        page_id = existing[0]["id"]
        u_res = requests.patch(
            f"https://api.notion.com/v1/pages/{page_id}",
            headers=NOTION_HEADERS,
            json={"properties": properties},
            timeout=30,
        )
        u_res.raise_for_status()
        print(f"[UPDATE] {corp_name} - {event_type} ({start_date} ~ {end_date or start_date})")
    else:
        c_res = requests.post(
            "https://api.notion.com/v1/pages",
            headers=NOTION_HEADERS,
            json={"parent": {"database_id": NOTION_DATABASE_ID}, "properties": properties},
            timeout=30,
        )
        c_res.raise_for_status()
        print(f"[CREATE] {corp_name} - {event_type} ({start_date} ~ {end_date or start_date})")

    time.sleep(0.35)  # Notion API 초당 요청 제한 준수


def main():
    today = datetime.now()
    bgn_de = (today - timedelta(days=LOOKBACK_DAYS)).strftime("%Y%m%d")
    end_de = today.strftime("%Y%m%d")

    filings = fetch_ipo_filings(bgn_de, end_de)
    print(f"탐지된 IPO 증권신고서(최신 기준): {len(filings)}건")

    for f in filings:
        corp_code = f["corp_code"]
        corp_name = f["corp_name"]
        rcept_no = f["rcept_no"]

        dates = fetch_estk_dates(corp_code, rcept_no, bgn_de, end_de)
        df_start, df_end = fetch_demand_forecast_date(rcept_no)
        if df_start:
            dates["수요예측"] = (df_start, df_end)

        for event_type, (start_d, end_d) in dates.items():
            if start_d:
                upsert_notion_event(corp_code, corp_name, event_type, start_d, end_d, rcept_no)


if __name__ == "__main__":
    main()
