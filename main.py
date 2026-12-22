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

EXCLUDE_SPAC = False       # 스팩(SPAC) 일정 포함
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
PART2_RE = re.compile(r"<TITLE[^>]*>[^<]*제\s*2\s*부\s*발행인에\s*관한\s*사항", re.IGNORECASE)
TR_RE = re.compile(r"<TR\b[^>]*>(.*?)</TR>", re.DOTALL | re.IGNORECASE)
CELL_RE = re.compile(r"<T[DHEU]\b[^>]*>(.*?)</T[DHEU]>", re.DOTALL | re.IGNORECASE)

# 날짜와 기간 구분자 사이에 끼어드는 요일·오전/오후·시/분 표현 허용
TIME_NOISE = (
    r"(?:\s*\([^)]{0,15}\))?"
    r"(?:\s*(?:오전|오후|AM|PM|am|pm))?"
    r"(?:\s*\d{1,2}\s*(?:[:시]\s*\d{0,2}\s*분?)?)?"
    r"(?:\s*(?:오전|오후|AM|PM|am|pm))?"
    r"(?:\s*\([^)]{0,15}\))?"
)
SEP_RE = r"\s*(?:[~∼～〜\-–—]|부터)\s*"

RANGE_FULL_RE = re.compile(
    r"(20\d{2})\s*[년.\-/]\s*(\d{1,2})\s*[월.\-/]\s*(\d{1,2})\s*일?"
    + TIME_NOISE
    + SEP_RE
    + r"(20\d{2})\s*[년.\-/]\s*(\d{1,2})\s*[월.\-/]\s*(\d{1,2})\s*일?"
)
RANGE_MD_RE = re.compile(
    r"(20\d{2})\s*[년.\-/]\s*(\d{1,2})\s*[월.\-/]\s*(\d{1,2})\s*일?"
    + TIME_NOISE
    + SEP_RE
    + r"(?!20\d{2})(\d{1,2})\s*[월.\-/]\s*(\d{1,2})\s*일?"
)
RANGE_D_RE = re.compile(
    r"(20\d{2})\s*[년.\-/]\s*(\d{1,2})\s*[월.\-/]\s*(\d{1,2})\s*일?"
    + TIME_NOISE
    + SEP_RE
    + r"(?!\d{1,2}\s*[월.\-/])(\d{1,2})\s*일"
)
SINGLE_DATE_RE = re.compile(r"(20\d{2})\s*[년.\-/]\s*(\d{1,2})\s*[월.\-/]\s*(\d{1,2})\s*일?")

DEMAND_HARD_EXCLUDE_RE = re.compile(
    r"IR|설명회|배정|확정|납입|청약|환불|가격|수량|비율|경쟁률|의무보유|확약|단위|주관|결과"
)
DEMAND_FALLBACK_KW_RE = re.compile(
    r"수요예측\s*(?:(?:실시|접수|참여|참가|진행|신청)\s*)?(?:일시|기간|일정|일자|일(?![별]))"
)
DEMAND_START_RE = re.compile(r"수요예측\s*(?:개시|시작)\s*일(?:시|자)?")
DEMAND_END_RE = re.compile(r"수요예측\s*(?:종료|마감)\s*일(?:시|자)?")
STOP_BOUNDARY_RE = re.compile(
    r"기업\s*IR|공모가액\s*확정|청약\s*(?:공고|기일|일정)|배정\s*공고|납입\s*기일|환불\s*일"
)

LISTING_LABEL_RE = re.compile(
    r"(?:상장|매매개시)\s*(?:\(\s*예정\s*\)|예정)?\s*일(?:정)?(?!\s*(?:로부터|이후|이전|까지|현재|당시|기준|직후|전))"
)
LISTING_TBD_RE = re.compile(
    r"(?:상장|매매개시)\s*(?:\(\s*예정\s*\)|예정)?\s*일(?:정)?\s*[:：]?\s*(?:추후\s*)?미정"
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


def clean_html_text(fragment: str) -> str:
    return WS_RE.sub(" ", TAG_RE.sub(" ", fragment)).strip()


def is_demand_label(label: str) -> bool:
    if "수요예측" not in label:
        return False
    if DEMAND_HARD_EXCLUDE_RE.search(label):
        return False
    if "공고" in label and not re.search(r"일시|기간|일정|일자|실시|접수|참여|참가", label):
        return False
    return True


def extract_explicit_date_ranges(text: str, max_days: int = 14):
    """구분자(~, ～, -, 부터 등)로 연결되고 max_days 이내인 (start_dt, end_dt) 후보 목록 추출"""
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
    single = SINGLE_DATE_RE.search(cleaned)
    if single:
        dt = make_date(*map(int, single.groups()))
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


def pick_best_demand_range(candidates, sub_start_str: str = None):
    """후보 목록 중 청약일 직전(45일 이내)이면서 종료일이 가장 가깝고 기간이 짧은 후보 선택"""
    if not candidates:
        return None, None

    if sub_start_str:
        sub_dt = datetime.strptime(sub_start_str, "%Y-%m-%d")
        valid = [
            (s, e) for (s, e) in candidates
            if e <= sub_dt and (sub_dt - s).days <= 45
        ]
        if valid:
            best_s, best_e = min(
                valid,
                key=lambda pair: ((sub_dt - pair[1]).days, (pair[1] - pair[0]).days),
            )
            return best_s.strftime("%Y-%m-%d"), (best_e.strftime("%Y-%m-%d") if best_e != best_s else None)
        return None, None

    best_s, best_e = candidates[0]
    return best_s.strftime("%Y-%m-%d"), (best_e.strftime("%Y-%m-%d") if best_e != best_s else None)


def fetch_doc_dates(rcept_no: str, sub_start_str: str = None, pay_start_str: str = None):
    """document.xml 1회 조회 -> 표 행(<TR>) 우선 파싱 + 분리 표기 대응 + 실패 시 원문 스니펫 로깅"""
    url = "https://opendart.fss.or.kr/api/document.xml"
    try:
        resp = requests.get(url, params={"crtfc_key": DART_API_KEY, "rcept_no": rcept_no}, timeout=60)
        if resp.status_code != 200 or not resp.content.startswith(b"PK"):
            return None, None, None

        with zipfile.ZipFile(io.BytesIO(resp.content)) as zf:
            xml_names = [n for n in zf.namelist() if n.lower().endswith(".xml")]
            if not xml_names:
                return None, None, None
            target_xml = next((n for n in xml_names if n.endswith(f"{rcept_no}.xml")), None)
            if not target_xml:
                target_xml = max(xml_names, key=lambda n: zf.getinfo(n).file_size)
            raw = zf.read(target_xml).decode("utf-8", errors="ignore")

        body = CORRECTION_RE.sub(" ", raw)
        for m in PART2_RE.finditer(body):
            if m.start() > 50_000:
                body = body[: m.start()]
                break
        else:
            body = body[:1_500_000]

        pay_dt = datetime.strptime(pay_start_str, "%Y-%m-%d") if pay_start_str else None
        table_df_candidates = []
        table_listing_candidates = []
        split_starts, split_ends = [], []

        for tr_match in TR_RE.finditer(body):
            cells = [clean_html_text(c) for c in CELL_RE.findall(tr_match.group(1))]
            if len(cells) < 2:
                continue

            for idx, label in enumerate(cells[:-1]):
                if not label or len(label) > 50:
                    continue
                row_values = " ".join(cells[idx + 1 :])

                if is_demand_label(label):
                    table_df_candidates.extend(extract_explicit_date_ranges(row_values, max_days=14))
                    if DEMAND_START_RE.search(label):
                        for dm in SINGLE_DATE_RE.finditer(row_values):
                            dt = make_date(*map(int, dm.groups()))
                            if dt:
                                split_starts.append(dt)
                    if DEMAND_END_RE.search(label):
                        for dm in SINGLE_DATE_RE.finditer(row_values):
                            dt = make_date(*map(int, dm.groups()))
                            if dt:
                                split_ends.append(dt)

                if pay_dt and LISTING_LABEL_RE.search(label) and "미정" not in row_values:
                    for dm in SINGLE_DATE_RE.finditer(row_values):
                        dt = make_date(*map(int, dm.groups()))
                        if dt and 1 <= (dt - pay_dt).days <= 30:
                            table_listing_candidates.append(dt)

        for s in split_starts:
            for e in split_ends:
                if 0 <= (e - s).days <= 14:
                    table_df_candidates.append((s, e))

        df_start, df_end = pick_best_demand_range(table_df_candidates, sub_start_str)
        listing_date = min(table_listing_candidates).strftime("%Y-%m-%d") if table_listing_candidates else None

        if not df_start or (pay_dt and not listing_date):
            text = clean_html_text(body)

            if not df_start:
                text_df_candidates = []
                for match in DEMAND_FALLBACK_KW_RE.finditer(text):
                    window = text[match.end() : match.end() + 200]
                    stop_m = STOP_BOUNDARY_RE.search(window)
                    if stop_m:
                        window = window[: stop_m.start()]
                    text_df_candidates.extend(extract_explicit_date_ranges(window, max_days=14))
                df_start, df_end = pick_best_demand_range(text_df_candidates, sub_start_str)

                if not df_start:
                    for i, sm in enumerate(re.finditer(r"수요예측", text)):
                        if i >= 3:
                            break
                        print(f"  [DEBUG 수요예측 원문 {i+1}] {text[sm.start(): sm.start()+140]}")

            if pay_dt and not listing_date:
                text_listing_candidates = []
                for match in LISTING_LABEL_RE.finditer(text):
                    window = text[match.start() : match.start() + 80]
                    if LISTING_TBD_RE.match(window):
                        continue
                    for dm in SINGLE_DATE_RE.finditer(window):
                        dt = make_date(*map(int, dm.groups()))
                        if dt and 1 <= (dt - pay_dt).days <= 30:
                            text_listing_candidates.append(dt)
                if text_listing_candidates:
                    listing_date = min(text_listing_candidates).strftime("%Y-%m-%d")

        return df_start, df_end, listing_date

    except Exception as e:
        print(f"  [WARN] 본문 일정 파싱 실패 ({rcept_no}): {e}")

    return None, None, None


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

    is_spac = "기업인수목적" in corp_name or "스팩" in corp_name
    title_text = f"[스팩] {corp_name} {event_type}" if is_spac else f"[{corp_name}] {event_type}"

    properties = {
        "이름": {"title": [{"text": {"content": title_text}}]},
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

    for w in withdrawn_filings:
        archive_withdrawn_events(w["corp_code"], w["corp_name"])

    for f in active_filings:
        corp_code = f["corp_code"]
        corp_name = f["corp_name"]
        rcept_no = f["rcept_no"]
        print(f"[처리 중] {corp_name} ({corp_code}) / rcept_no={rcept_no}")

        dates = fetch_estk_dates(corp_code, rcept_no, estk_bgn_de, end_de)
        sub_start = dates.get("청약", (None, None))[0]
        pay_start = dates.get("납입", (None, None))[0]

        df_start, df_end, listing_date = fetch_doc_dates(
            rcept_no,
            sub_start_str=sub_start,
            pay_start_str=pay_start,
        )
        if df_start:
            dates["수요예측"] = (df_start, df_end)
        if listing_date:
            dates["상장예정"] = (listing_date, None)

        missing = [k for k in ("수요예측", "청약", "납입", "상장예정") if k not in dates]
        if missing:
            print(f"  [MISSING] {corp_name}: {', '.join(missing)}")

        for event_type, (start_d, end_d) in dates.items():
            if start_d:
                upsert_notion_event(corp_code, corp_name, event_type, start_d, end_d, rcept_no)


if __name__ == "__main__":
    main()
