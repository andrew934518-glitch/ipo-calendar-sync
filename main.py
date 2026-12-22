import io
import os
import re
import time
import zipfile
from datetime import datetime, timedelta, timezone
import requests

DART_API_KEY = os.environ["DART_API_KEY"].strip()
NOTION_TOKEN = os.environ["NOTION_TOKEN"].strip()
NOTION_DATABASE_ID = os.environ["NOTION_DATABASE_ID"].strip()

EXCLUDE_SPAC = False        # 스팩(SPAC) 일정도 보고 싶으면 False로 변경
LOOKBACK_DAYS = 60         # 최근 공시 조회 기간 (list.json 비종목별 최대 3개월 한도 내)
ESTK_LOOKBACK_DAYS = 120   # 정정신고서의 최초접수일 누락 방지용 조회 기간
KST = timezone(timedelta(hours=9))

NOTION_HEADERS = {
    "Authorization": f"Bearer {NOTION_TOKEN}",
    "Notion-Version": "2022-06-28",
    "Content-Type": "application/json",
}

TAG_RE = re.compile(r"<[^>]+>")
WS_RE = re.compile(r"\s+")
CORRECTION_RE = re.compile(r"<CORRECTION[^>]*>.*?</CORRECTION>", re.DOTALL | re.IGNORECASE)
GENERAL_TITLE_RE = re.compile(r"<TITLE[^>]*>[^<]*모집\s*또는\s*매출에\s*관한\s*일반사항", re.IGNORECASE)

# '~', '-', '부터'로 직접 연결된 기간 패턴만 허용 (서로 무관한 두 날짜 결합 방지)
RANGE_FULL_RE = re.compile(
    r"(20\d{2})\s*[년.\-/]\s*(\d{1,2})\s*[월.\-/]\s*(\d{1,2})\s*일?"
    r"(?:\s*\([^)]{0,6}\))?(?:\s*\d{1,2}\s*[:시]\s*\d{0,2}\s*분?)?"
    r"\s*(?:[~∼\-–]|부터)\s*"
    r"(20\d{2})\s*[년.\-/]\s*(\d{1,2})\s*[월.\-/]\s*(\d{1,2})\s*일?"
)
RANGE_MD_RE = re.compile(
    r"(20\d{2})\s*[년.\-/]\s*(\d{1,2})\s*[월.\-/]\s*(\d{1,2})\s*일?"
    r"(?:\s*\([^)]{0,6}\))?(?:\s*\d{1,2}\s*[:시]\s*\d{0,2}\s*분?)?"
    r"\s*(?:[~∼\-–]|부터)\s*"
    r"(?!20\d{2})(\d{1,2})\s*[월.\-/]\s*(\d{1,2})\s*일?"
)
RANGE_D_RE = re.compile(
    r"(20\d{2})\s*[년.\-/]\s*(\d{1,2})\s*[월.\-/]\s*(\d{1,2})\s*일?"
    r"(?:\s*\([^)]{0,6}\))?(?:\s*\d{1,2}\s*[:시]\s*\d{0,2}\s*분?)?"
    r"\s*(?:[~∼\-–]|부터)\s*"
    r"(?!\d{1,2}\s*[월.\-/])(\d{1,2})\s*일"
)


def verify_notion_database():
    """노션 DB 연결 상태와 필수 속성 6개(이름·유형)를 시작 시점에 검증"""
    url = f"https://api.notion.com/v1/databases/{NOTION_DATABASE_ID}"
    res = requests.get(url, headers=NOTION_HEADERS, timeout=30)
    if res.status_code != 200:
        raise RuntimeError(f"Notion DB 조회 실패 ({res.status_code}): {res.text}")

    props = res.json().get("properties", {})
    required = {
        "이름": "title",
        "날짜": "date",
        "일정유형": "select",
        "기업명": "rich_text",
        "공시링크": "url",
        "고유키": "rich_text",
    }
    mismatches = []
    for name, expected_type in required.items():
        actual = props.get(name)
        if not actual:
            mismatches.append(f"누락: '{name}' (기대: {expected_type})")
        elif actual.get("type") != expected_type:
            mismatches.append(f"유형 불일치: '{name}' (현재: {actual.get('type')}, 기대: {expected_type})")

    if mismatches:
        raise RuntimeError("Notion DB 속성 오류 -> " + " / ".join(mismatches))

    print("[OK] Notion DB 연결 및 필수 속성 6개 확인 완료")


def make_date(y: int, m: int, d: int):
    try:
        return datetime(y, m, d)
    except ValueError:
        return None


def extract_explicit_date_ranges(text: str, max_days: int = 14):
    """'~', '-', '부터'로 명시적으로 연결되고 max_days 이내인 (start_dt, end_dt) 후보 목록 추출"""
    if not text:
        return []

    cleaned = WS_RE.sub(" ", text)
    candidates = []

    for m in RANGE_FULL_RE.finditer(cleaned):
        y1, m1, d1, y2, m2, d2 = map(int, m.groups())
        s, e = make_date(y1, m1, d1), make_date(y2, m2, d2)
        if s and e and 0 <= (e - s).days <= max_days:
            candidates.append((s, e))

    for m in RANGE_MD_RE.finditer(cleaned):
        y1, m1, d1, m2, d2 = map(int, m.groups())
        y2 = y1 + 1 if m2 < m1 else y1
        s, e = make_date(y1, m1, d1), make_date(y2, m2, d2)
        if s and e and 0 <= (e - s).days <= max_days:
            candidates.append((s, e))

    for m in RANGE_D_RE.finditer(cleaned):
        y1, m1, d1, d2 = map(int, m.groups())
        s, e = make_date(y1, m1, d1), make_date(y1, m1, d2)
        if s and e and 0 <= (e - s).days <= max_days:
            candidates.append((s, e))

    return candidates


def parse_estk_date_range(text: str):
    """estkRs.json 정형 필드(sbd, pymd)에서 단일 날짜 또는 기간 추출"""
    if not text:
        return None, None

    ranges = extract_explicit_date_ranges(text, max_days=14)
    if ranges:
        s, e = ranges[0]
        return s.strftime("%Y-%m-%d"), (e.strftime("%Y-%m-%d") if e != s else None)

    cleaned = WS_RE.sub(" ", text)
    single = re.search(r"(20\d{2})\s*[년.\-/]\s*(\d{1,2})\s*[월.\-/]\s*(\d{1,2})", cleaned)
    if single:
        y, m, d = map(int, single.groups())
        dt = make_date(y, m, d)
        if dt:
            return dt.strftime("%Y-%m-%d"), None

    return None, None


def fetch_ipo_filings(bgn_de: str, end_de: str):
    """최근 공시 중 기업별 최최신 상태를 판별해 (활성 IPO 목록, 철회 IPO 목록) 반환"""
    url = "https://opendart.fss.or.kr/api/list.json"
    relevant_items = []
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
        resp = requests.get(url, params=params, timeout=30)
        resp.raise_for_status()
        res = resp.json()

        status = res.get("status")
        message = res.get("message", "")

        if page_no == 1:
            print(
                f"[DART list.json] 기간={bgn_de}~{end_de}, status={status}, message='{message}', "
                f"total_count={res.get('total_count')}, total_page={res.get('total_page')}"
            )

        if status == "013":
            break
        if status != "000":
            raise RuntimeError(f"OpenDART list.json 오류 [status={status}]: {message}")

        for item in res.get("list", []):
            report_nm = item.get("report_nm", "")
            corp_name = item.get("corp_name", "")
            corp_cls = item.get("corp_cls", "")
            normalized_nm = report_nm.replace(" ", "")

            if corp_cls not in ("E", "N"):
                continue
            if EXCLUDE_SPAC and ("기업인수목적" in corp_name or "스팩" in corp_name):
                continue

            is_ipo_reg = "증권신고서(지분증권)" in normalized_nm
            is_withdrawal = "철회신고서" in normalized_nm and "채무증권" not in normalized_nm
            if is_ipo_reg or is_withdrawal:
                item["_is_withdrawal"] = is_withdrawal
                relevant_items.append(item)

        if page_no >= int(res.get("total_page", 1)):
            break
        page_no += 1

    # 접수일·접수번호 내림차순 정렬 후 기업별 가장 최신 1건만 채택
    relevant_items.sort(key=lambda x: (x.get("rcept_dt", ""), x.get("rcept_no", "")), reverse=True)

    active_filings = []
    withdrawn_filings = []
    seen_corps = set()

    for item in relevant_items:
        corp_code = item.get("corp_code", "")
        if corp_code in seen_corps:
            continue
        seen_corps.add(corp_code)

        if item["_is_withdrawal"]:
            withdrawn_filings.append(item)
        else:
            active_filings.append(item)

    return active_filings, withdrawn_filings


def fetch_estk_dates(corp_code: str, rcept_no: str, bgn_de: str, end_de: str):
    """OpenDART estkRs.json에서 최신 접수번호 기준 청약기일(sbd), 납입기일(pymd) 추출"""
    url = "https://opendart.fss.or.kr/api/estkRs.json"
    params = {
        "crtfc_key": DART_API_KEY,
        "corp_code": corp_code,
        "bgn_de": bgn_de,
        "end_de": end_de,
    }
    resp = requests.get(url, params=params, timeout=30)
    resp.raise_for_status()
    res = resp.json()
    if res.get("status") != "000":
        return {}

    dates = {}
    for group in res.get("group", []):
        rows = sorted(group.get("list", []), key=lambda r: r.get("rcept_no", ""), reverse=True)
        matched = [r for r in rows if r.get("rcept_no") == rcept_no]
        target_rows = matched if matched else rows[:1]

        for row in target_rows:
            if row.get("sbd") and "청약" not in dates:
                dates["청약"] = parse_estk_date_range(row["sbd"])
            if row.get("pymd") and "납입" not in dates:
                dates["납입"] = parse_estk_date_range(row["pymd"])

    return dates


def fetch_demand_forecast_date(rcept_no: str, sub_start_str: str = None):
    """document.xml에서 정정표(<CORRECTION>)를 건너뛰고 청약일 직전의 유효한 수요예측 기간만 추출"""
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

        # 1) 정정 전/후 비교표(<CORRECTION>) 제거
        body = CORRECTION_RE.sub(" ", raw)

        # 2) 실제 본문 '모집 또는 매출에 관한 일반사항' 타이틀 이후부터 슬라이싱 (고속 처리)
        title_matches = list(GENERAL_TITLE_RE.finditer(body))
        if title_matches:
            start_idx = title_matches[-1].start()
            body = body[start_idx : start_idx + 400_000]
        else:
            body = body[:400_000]

        text = WS_RE.sub(" ", TAG_RE.sub(" ", body))

        candidates = []
        for match in re.finditer(r"수요예측\s*(?:일시|기간|일정|실시)?", text):
            window = text[match.start() : match.start() + 260]
            candidates.extend(extract_explicit_date_ranges(window, max_days=14))

        if not candidates:
            return None, None

        # 3) 청약 시작일(sub_start_str)이 있으면 청약일 직전 45일 이내 가장 가까운 후보 선택
        if sub_start_str:
            sub_dt = datetime.strptime(sub_start_str, "%Y-%m-%d")
            valid_before_sub = [
                (s, e) for (s, e) in candidates
                if e <= sub_dt and (sub_dt - s).days <= 45
            ]
            if valid_before_sub:
                best_s, best_e = min(valid_before_sub, key=lambda pair: (sub_dt - pair[1]).days)
                return best_s.strftime("%Y-%m-%d"), (best_e.strftime("%Y-%m-%d") if best_e != best_s else None)

        # 청약일이 없을 경우 본문 내 첫 번째 유효 기간 사용
        best_s, best_e = candidates[0]
        return best_s.strftime("%Y-%m-%d"), (best_e.strftime("%Y-%m-%d") if best_e != best_s else None)

    except Exception as e:
        print(f"  [WARN] 수요예측 파싱 실패 ({rcept_no}): {e}")

    return None, None


def archive_withdrawn_events(corp_code: str, corp_name: str):
    """철회신고서가 최신 공시인 기업의 기존 노션 캘린더 일정을 모두 아카이브(삭제)"""
    query_url = f"https://api.notion.com/v1/databases/{NOTION_DATABASE_ID}/query"
    q_res = requests.post(
        query_url,
        headers=NOTION_HEADERS,
        json={"filter": {"property": "고유키", "rich_text": {"starts_with": f"{corp_code}_"}}},
        timeout=30,
    )
    if q_res.status_code != 200:
        raise RuntimeError(f"Notion 철회 대상 조회 실패 ({q_res.status_code}): {q_res.text}")

    pages = q_res.json().get("results", [])
    for page in pages:
        u_res = requests.patch(
            f"https://api.notion.com/v1/pages/{page['id']}",
            headers=NOTION_HEADERS,
            json={"archived": True},
            timeout=30,
        )
        if u_res.status_code != 200:
            raise RuntimeError(f"Notion 페이지 아카이브 실패 ({u_res.status_code}): {u_res.text}")
        time.sleep(0.35)

    if pages:
        print(f"[ARCHIVE] {corp_name} ({corp_code}) - 철회로 인해 기존 일정 {len(pages)}건 제거")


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
    if q_res.status_code != 200:
        raise RuntimeError(f"Notion DB query 실패 ({q_res.status_code}): {q_res.text}")
    existing = q_res.json().get("results", [])

    if existing:
        page_id = existing[0]["id"]
        u_res = requests.patch(
            f"https://api.notion.com/v1/pages/{page_id}",
            headers=NOTION_HEADERS,
            json={"properties": properties},
            timeout=30,
        )
        if u_res.status_code != 200:
            raise RuntimeError(f"Notion 페이지 수정 실패 ({u_res.status_code}): {u_res.text}")
        print(f"[UPDATE] {corp_name} - {event_type} ({start_date} ~ {end_date or start_date})")
    else:
        c_res = requests.post(
            "https://api.notion.com/v1/pages",
            headers=NOTION_HEADERS,
            json={"parent": {"database_id": NOTION_DATABASE_ID}, "properties": properties},
            timeout=30,
        )
        if c_res.status_code != 200:
            raise RuntimeError(f"Notion 페이지 생성 실패 ({c_res.status_code}): {c_res.text}")
        print(f"[CREATE] {corp_name} - {event_type} ({start_date} ~ {end_date or start_date})")

    time.sleep(0.35)


def main():
    verify_notion_database()

    today = datetime.now(KST)
    bgn_de = (today - timedelta(days=LOOKBACK_DAYS)).strftime("%Y%m%d")
    estk_bgn_de = (today - timedelta(days=ESTK_LOOKBACK_DAYS)).strftime("%Y%m%d")
    end_de = today.strftime("%Y%m%d")

    active_filings, withdrawn_filings = fetch_ipo_filings(bgn_de, end_de)
    print(f"탐지 결과 -> 활성 IPO: {len(active_filings)}건 / 철회 IPO: {len(withdrawn_filings)}건")

    # 1) 철회 종목 기존 일정 정리
    for w in withdrawn_filings:
        archive_withdrawn_events(w["corp_code"], w["corp_name"])

    # 2) 활성 종목 최신 일정 Upsert
    for f in active_filings:
        corp_code = f["corp_code"]
        corp_name = f["corp_name"]
        rcept_no = f["rcept_no"]
        print(f"[처리 중] {corp_name} ({corp_code}) / rcept_no={rcept_no}")

        dates = fetch_estk_dates(corp_code, rcept_no, estk_bgn_de, end_de)
        sub_start = dates.get("청약", (None, None))[0]

        df_start, df_end = fetch_demand_forecast_date(rcept_no, sub_start_str=sub_start)
        if df_start:
            dates["수요예측"] = (df_start, df_end)

        for event_type, (start_d, end_d) in dates.items():
            if start_d:
                upsert_notion_event(corp_code, corp_name, event_type, start_d, end_d, rcept_no)


if __name__ == "__main__":
    main()
