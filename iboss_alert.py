# -*- coding: utf-8 -*-
"""
아이보스 '대행의뢰' 게시판 새글 감시 → 텔레그램 알림

- 대상: https://www.i-boss.co.kr/ab-1957  (분류는 CATEGORIES 로 지정, 기본 BCV)
- 판정: 글번호(/ab-1958-<번호>)로 한다. 제목이나 순서는 바뀔 수 있지만 번호는 안 바뀐다.
- 상태: state.json 에 이미 알린 글번호를 남긴다. 레포에 커밋해 다음 실행이 이어받는다.
- 첫 실행: 알림을 보내지 않고 현재 목록만 기록한다(수십 개가 한꺼번에 날아가는 걸 막는다).
  일부러 과거분을 받고 싶으면 SEED=0 으로 돌린다.

환경변수
  TELEGRAM_TOKEN    (필수) 봇 토큰
  TELEGRAM_CHAT_ID  (필수) 보낼 대화방 id (채널이면 -100... 또는 @채널명)
  CATEGORIES        감시할 분류 코드, 쉼표 구분 (기본 BCV)
  SEED              1=상태파일 없으면 알림 없이 기록만 (기본 1)
  INCLUDE_CLOSED    1=[마감] 글도 알림 (기본 0)
  DRY_RUN           1=텔레그램 전송 없이 콘솔에만 (기본 0)
  FETCHER_URL       Supabase 엣지 함수 주소 (있으면 그쪽으로 대신 받는다)
  FETCHER_KEY       그 함수 호출용 Supabase anon 키
  CHROME_FALLBACK   1=직접 요청이 막히면 진짜 크롬을 켜서 읽는다 (기본 0, 서버컴은 1)
  CHROME_PATH       크롬 실행 파일 (기본 C:\\Program Files\\Google\\Chrome\\Application\\chrome.exe)
"""

APP_VERSION = "1.0.07"

import html
import json
import os
import random
import re
import sys
import time
from pathlib import Path

import requests

# 윈도우 콘솔(cp949)에서 한글·중점(·)이 터지지 않게
for _s in (sys.stdout, sys.stderr):
    try:
        _s.reconfigure(encoding="utf-8")
    except Exception:
        pass

BASE = "https://www.i-boss.co.kr"
LIST_URL = BASE + "/ab-1957"
STATE_PATH = Path(__file__).with_name("state.json")

# 이미 알린 글번호를 몇 개까지 들고 갈지. 게시판이 하루 몇 건이라 300 이면 몇 달치다.
KEEP_SEEN = 300

# 몇 판 연속 못 읽으면 폰으로 알릴지. 10분 주기이니 3 = 약 30분.
# 한 판 실패는 흔한 일(클플 챌린지)이라 조용히 넘기고, 오래 막히면 시끄럽게 만든다.
# 빨간불만 믿으면 안 된다 — Actions 를 아무도 안 본다는 걸 코스피 알림에서 배웠다.
FAIL_ALERT_AFTER = 3

NL = chr(10)          # 줄바꿈

# 게시판 분류 코드 → 이름 (게시판 HTML 의 관심분야 선택기에서 그대로 가져왔다)
CATEGORY_NAMES = {
    "IMC": "통합광고대행", "BCV": "블로그·카페·바이럴", "SNS": "SNS마케팅",
    "YTB": "유튜브·영상·PPL", "SEO": "검색최적화·SEO", "CPA": "CPA·CPS",
    "KWD": "키워드광고", "SHP": "지식쇼핑·스토어", "LVC": "라이브커머스",
    "배너광고": "배너광고", "INF": "체험단", "NWS": "언론홍보",
    "APP": "앱·모바일", "OFF": "오프라인광고", "AI": "AI",
    "SIT": "웹사이트 제작", "LAD": "랜딩페이지", "DES": "디자인",
    "SAL": "상품 판매요청", "AGE": "대대행사", "ETC": "기타",
}

def load_dotenv():
    """옆에 .env 가 있으면 읽어 온다(로컬 테스트용). 이미 있는 환경변수는 덮지 않는다."""
    f = Path(__file__).with_name(".env")
    if not f.exists():
        return
    for line in f.read_text(encoding="utf-8").splitlines():
        line = line.strip()
        if not line or line.startswith("#") or "=" not in line:
            continue
        k, v = line.split("=", 1)
        k, v = k.strip(), v.strip().strip('"').strip("'")
        if v and not os.environ.get(k):
            os.environ[k] = v


load_dotenv()

UA = ("Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 "
      "(KHTML, like Gecko) Chrome/128.0.0.0 Safari/537.36")

# 앞단이 Cloudflare 다. 러너에서 실측한 결과(2026-09-12):
#   HTTP/1.1 + 아래 헤더 = 8회 중 7회 200, 실패한 1회는 cf-mitigated=challenge.
#   httpx 의 HTTP/2 는 그 자리에서 403 — TLS·h2 지문이 봇으로 찍힌다. 그래서 requests 고정.
# Accept-Encoding 에 br 을 넣지 않는다 — brotli 가 없으면 requests 가 압축을 못 풀어
# 본문이 그대로 남고, 파싱이 조용히 0건이 된다(실측에서 24KB 로 나온 게 그거다).
HEADERS = {
    "User-Agent": UA,
    "Accept": ("text/html,application/xhtml+xml,application/xml;q=0.9,"
               "image/avif,image/webp,image/apng,*/*;q=0.8"),
    "Accept-Language": "ko-KR,ko;q=0.9,en-US;q=0.8,en;q=0.7",
    "Accept-Encoding": "gzip, deflate",
    "Sec-Ch-Ua": '"Chromium";v="128", "Not;A=Brand";v="24", "Google Chrome";v="128"',
    "Sec-Ch-Ua-Mobile": "?0",
    "Sec-Ch-Ua-Platform": '"Windows"',
    "Sec-Fetch-Dest": "document",
    "Sec-Fetch-Mode": "navigate",
    "Sec-Fetch-Site": "none",
    "Sec-Fetch-User": "?1",
    "Upgrade-Insecure-Requests": "1",
    "Connection": "keep-alive",
}

# 못 받으면 5분 뒤 한 번만 다시 본다(2026-12-03 사용자 지정). 한 판은 10분 주기라
# 요청이 5분 간격으로 고르게 나간다. 예전엔 2분 안에 4번 몰아서 다시 시도했는데,
# 막혔을 때(디도스 비상 챌린지 등) 그렇게 두드릴 이유가 없다.
RETRY_WAITS = (300,)

# 대리 수신 — Supabase 엣지 함수(서울). GitHub 러너는 게시판에 직접 못 닿는다(403).
# 이 둘이 비어 있으면 직접 요청만 한다(내 PC 에서 돌릴 때).
FETCHER_URL = os.environ.get("FETCHER_URL", "").strip()
FETCHER_KEY = os.environ.get("FETCHER_KEY", "").strip()

# 크롬 경로 (2026-12-07, 사용자 결정). 아이보스가 Cloudflare 확인 화면을 수시로·길게 켜 둔다
# (12-03~07 4일). 직접 요청은 403 challenge 를 받고, Playwright 가 띄운 크롬은 창이 있든 없든
# '잠시만 기다리십시오' 에서 멈췄다(조종 흔적을 알아본다). 평범하게 켠 크롬은 통과했다(서버 실측
# 목록 20건). 그래서 크롬을 보통 프로그램처럼 켜고, 확인이 스스로 끝날 때까지 붙지 않고 기다린
# 뒤에만 붙어서 목록을 읽는다. 캡차 대행 서비스·지문 위조는 쓰지 않고, 사람 손이 필요한
# 확인(체크박스 등)으로 바뀌면 거기서 실패로 끝낸다. 직접 요청이 막혔을 때만 쓴다.
CHROME_FALLBACK = os.environ.get("CHROME_FALLBACK", "0").strip().lower() in ("1", "true", "yes", "y")
CHROME_PATH = os.environ.get(
    "CHROME_PATH", r"C:\Program Files\Google\Chrome\Application\chrome.exe").strip()
CHROME_PROFILE = str(Path(__file__).with_name("chrome-profile"))   # 통과 쿠키를 판 사이에 이어 쓴다
CHROME_PORT = 9333
CHROME_WAIT = 40            # 확인 화면이 스스로 지나가길 기다리는 최대 초
LIST_TITLE_MARK = "아이보스"   # 진짜 게시판 제목: '대행의뢰 - 마케팅 대행 - 아이보스'


def env_flag(name, default="0"):
    return os.environ.get(name, default).strip().lower() in ("1", "true", "yes", "y")


def strip_tags(s):
    s = re.sub(r"<[^>]*>", "", s or "")
    return html.unescape(s).replace("\xa0", " ").strip()


def fetch_direct(category):
    """게시판에 바로 요청한다. 집 IP 는 통하고, 데이터센터 IP 는 자주 막힌다."""
    url = LIST_URL if not category else f"{LIST_URL}?category_1={category}"
    r = requests.get(url, headers=HEADERS, timeout=25)
    if r.status_code == 200:
        r.encoding = r.apparent_encoding or "utf-8"
        return r.text, ""
    mit = r.headers.get("cf-mitigated", "")
    return None, f"직접 HTTP {r.status_code}" + (f" (cf-mitigated={mit})" if mit else "")


def fetch_via_edge(category):
    """Supabase 엣지 함수(서울)에 대신 받아 오게 시킨다. Actions 에서 쓰는 길이다."""
    r = requests.get(FETCHER_URL, params={"cat": category}, timeout=45,
                     headers={"apikey": FETCHER_KEY,
                              "Authorization": f"Bearer {FETCHER_KEY}"})
    if r.status_code != 200:
        return None, f"엣지 함수 HTTP {r.status_code}: {r.text[:120]}"
    d = r.json()
    if not d.get("ok") or not d.get("html"):
        return None, (f"엣지가 게시판에서 {d.get('status')} 받았다"
                      f" (cf-mitigated={d.get('mitigated', '-')})")
    return d["html"], ""


def fetch_chrome(category):
    """진짜 크롬을 평범하게 켜서 목록을 읽는다. 직접 요청이 막혔을 때만 부른다.

    1) 크롬을 보통 프로그램처럼 켠다(자동화 표시 없음). 확인 화면은 크롬이 스스로 처리한다.
    2) 그동안은 붙지 않는다. 디버그 포트의 /json/list(HTTP)로 탭 제목만 본다.
    3) 제목이 진짜 게시판 제목이 되면 그때 붙어서 HTML 을 읽고 크롬을 끝낸다.
    """
    import subprocess
    import urllib.request

    url = LIST_URL if not category else f"{LIST_URL}?category_1={category}"
    if not os.path.exists(CHROME_PATH):
        return None, f"크롬이 없다: {CHROME_PATH}"
    proc = subprocess.Popen(
        [CHROME_PATH, f"--user-data-dir={CHROME_PROFILE}",
         f"--remote-debugging-port={CHROME_PORT}", "--remote-debugging-address=127.0.0.1",
         "--no-first-run", "--no-default-browser-check", "--disable-sync",
         "--window-position=-2400,-2400", "--window-size=1366,900", url],
        stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
    try:
        title = ""
        passed = False
        deadline = time.time() + CHROME_WAIT
        while time.time() < deadline:
            time.sleep(1.5)
            try:
                with urllib.request.urlopen(
                        f"http://127.0.0.1:{CHROME_PORT}/json/list", timeout=3) as r:
                    tabs = json.loads(r.read().decode("utf-8", "replace"))
            except Exception:
                continue                       # 크롬이 아직 뜨는 중
            tab = next((t for t in tabs if t.get("type") == "page"
                        and "i-boss" in t.get("url", "")), None)
            title = (tab or {}).get("title", "")
            if LIST_TITLE_MARK in title:
                passed = True
                break
        if not passed:
            return None, f"크롬도 확인 화면에서 넘어가지 못했다 (제목: {title or '없음'})"

        time.sleep(1.5)                        # 목록이 다 그려지게
        from playwright.sync_api import sync_playwright
        with sync_playwright() as p:
            b = p.chromium.connect_over_cdp(f"http://127.0.0.1:{CHROME_PORT}")
            pages = [pg for c in b.contexts for pg in c.pages if "i-boss" in pg.url]
            page_html = pages[0].content() if pages else ""
        if 'href="/ab-1958-' not in page_html:
            return None, f"크롬으로 열었지만 목록이 없다 (제목: {title})"
        return page_html, ""
    finally:
        # 자식 프로세스까지 같이 끝낸다 — 고아 크롬이 남으면 다음 판에 프로필이 잠긴다
        subprocess.run(["taskkill", "/T", "/F", "/PID", str(proc.pid)],
                       stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)


def fetch_list(category):
    """분류 하나의 목록 HTML. 못 받으면 (None, 사유) 를 돌려준다 — 예외로 죽지 않는다.

    엣지 함수가 설정돼 있으면 그쪽을 먼저 쓴다(러너는 직접 요청이 막힌다).
    실패하면 직접 요청도 한 번 해 본다 — 내 PC 에서 돌릴 때는 그게 정답이다.
    """
    routes = ([("엣지", fetch_via_edge)] if FETCHER_URL and FETCHER_KEY else []) \
        + [("직접", fetch_direct)] \
        + ([("크롬", fetch_chrome)] if CHROME_FALLBACK else [])
    why = "?"
    for i, wait in enumerate((0,) + RETRY_WAITS):
        if wait:
            time.sleep(wait + random.uniform(0, 3))   # 같은 초에 몰리지 않게 흔든다
        try:
            for name, fn in routes:
                page, reason = fn(category)
                if page:
                    if i or name != routes[0][0]:
                        print(f"  [{i+1}회차/{name}] 성공", flush=True)
                    return page, ""
                why = f"{name}: {reason}"
                print(f"  [{i+1}회차] {why}", flush=True)
        except Exception as e:
            why = repr(e)[:120]
            print(f"  [{i+1}회차] {why}", flush=True)
    return None, why


# 목록의 한 칸: <div class="cell"> ... </div> 안에 bd_open / bd_closed 가 들어 있다
CELL_RE = re.compile(r'<div class="cell">(.*?)(?=<div class="cell">|<div class="paging|</form>)',
                     re.S)
ID_RE = re.compile(r'href="/ab-1958-(\d+)"')
TITLE_RE = re.compile(r'<div class="subject">(.*?)</div>', re.S)
CAT_RE = re.compile(r'<a class="cat"[^>]*>(.*?)</a>', re.S)
BUDGET_RE = re.compile(r'<span class="budget">\s*예산\s*<em>(.*?)</em>', re.S)
TOB_RE = re.compile(r'<span class="BDU_tob">\s*업종\s*<em[^>]*>(.*?)</em>', re.S)
DATE_RE = re.compile(r'<span class="sign_date">\s*등록일\s*<em>(.*?)</em>', re.S)


def parse_list(page_html, fallback_category=""):
    """목록 HTML → 글 목록. 위(최신)에서 아래(과거) 순서 그대로 돌려준다."""
    items = []
    for chunk in CELL_RE.findall(page_html):
        m = ID_RE.search(chunk)
        if not m:                        # 광고·공지 칸은 글번호가 없다
            continue
        pid = int(m.group(1))
        raw_title = TITLE_RE.search(chunk)
        raw_title = raw_title.group(1) if raw_title else ""
        closed = 'class="bd_closed"' in chunk or 'class="closed"' in raw_title
        title = strip_tags(re.sub(r'<em class="closed">.*?</em>', "", raw_title, flags=re.S))
        cat = CAT_RE.search(chunk)
        items.append({
            "id": pid,
            "title": title or "(제목 없음)",
            "url": f"{BASE}/ab-1958-{pid}",
            "category": strip_tags(cat.group(1)) if cat else CATEGORY_NAMES.get(
                fallback_category, fallback_category),
            "budget": strip_tags(BUDGET_RE.search(chunk).group(1)) if BUDGET_RE.search(chunk) else "",
            "industry": strip_tags(TOB_RE.search(chunk).group(1)) if TOB_RE.search(chunk) else "",
            "date": strip_tags(DATE_RE.search(chunk).group(1)) if DATE_RE.search(chunk) else "",
            "closed": closed,
        })
    return items


def load_state():
    if not STATE_PATH.exists():
        return {"seen": [], "seeded": False, "last_run": "", "fail_streak": 0, "fail_notified": False}
    try:
        st = json.loads(STATE_PATH.read_text(encoding="utf-8"))
    except Exception:
        # 상태파일이 깨졌으면 새로 시작한다. 알림이 한 번 몰리는 것보다 낫다.
        return {"seen": [], "seeded": False, "last_run": "", "fail_streak": 0, "fail_notified": False}
    st.setdefault("seen", [])
    st.setdefault("seeded", bool(st["seen"]))
    st.setdefault("fail_streak", 0)
    st.setdefault("fail_notified", False)
    return st


def save_state(st, dry=False):
    if dry:
        print("(드라이런: state.json 을 쓰지 않는다)")
        return
    st["last_run"] = time.strftime("%Y-%m-%d %H:%M:%S", time.localtime())
    st["seen"] = sorted(set(int(x) for x in st["seen"]), reverse=True)[:KEEP_SEEN]
    STATE_PATH.write_text(json.dumps(st, ensure_ascii=False, indent=1), encoding="utf-8")


def send_telegram(token, chat_id, text):
    """전송 성공 여부를 돌려준다. 실패한 글은 seen 에 넣지 않아 다음 실행에 다시 시도된다."""
    api = f"https://api.telegram.org/bot{token}/sendMessage"
    for attempt in range(3):
        try:
            r = requests.post(api, timeout=20, data={
                "chat_id": chat_id,
                "text": text,
                # 미리보기 카드(제목·요약·이미지)를 살린다 — 사진처럼 보이게 하는 게 이거다
                "disable_web_page_preview": "false",
            })
            if r.status_code == 200 and r.json().get("ok"):
                return True
            body = r.text[:300]
            # 429 는 잠깐 쉬면 풀린다. 그 외 4xx 는 설정 문제라 재시도해도 같다.
            if r.status_code == 429:
                wait = 0
                try:
                    wait = int(r.json()["parameters"]["retry_after"])
                except Exception:
                    wait = 5
                time.sleep(wait + 1)
                continue
            print(f"  [텔레그램 실패 {r.status_code}] {body}", flush=True)
            if 400 <= r.status_code < 500:
                return False
        except Exception as e:
            print(f"  [텔레그램 오류] {e}", flush=True)
        time.sleep(3 * (attempt + 1))
    return False


def main():
    token = os.environ.get("TELEGRAM_TOKEN", "").strip()
    chat_id = os.environ.get("TELEGRAM_CHAT_ID", "").strip()
    dry = env_flag("DRY_RUN")
    if not dry and not (token and chat_id):
        print("TELEGRAM_TOKEN / TELEGRAM_CHAT_ID 가 없다.", file=sys.stderr)
        return 2

    categories = [c.strip() for c in os.environ.get("CATEGORIES", "BCV").split(",") if c.strip()]
    seed_mode = env_flag("SEED", "1")
    include_closed = env_flag("INCLUDE_CLOSED")

    st = load_state()
    seen = set(int(x) for x in st["seen"])

    def note_failure(why):
        """못 읽었을 때: 연속 횟수를 세고, 오래 막히면 폰으로 알린다."""
        st["fail_streak"] = int(st.get("fail_streak", 0)) + 1
        n = st["fail_streak"]
        print(f"[실패] {why} — {n}회 연속", file=sys.stderr)
        if n >= FAIL_ALERT_AFTER and not st.get("fail_notified"):
            text = NL.join([
                f"⚠️ 아이보스 게시판을 {n}회 연속 못 읽었다 (약 {n * 10}분).",
                "새 의뢰 알림이 멈춘 상태다.",
                f"사유: {why}",
            ])
            if dry or send_telegram(token, chat_id, text):
                st["fail_notified"] = True
        save_state(st, dry)
        # 한두 판은 흔한 일이라 초록불로 넘긴다. 알릴 지경이 되면 빨간불도 같이 켠다.
        return 4 if n >= FAIL_ALERT_AFTER else 0

    found = []
    for cat in categories:
        page, why = fetch_list(cat)
        if page is None:
            return note_failure(f"{cat} 목록을 받지 못했다 · {why}")
        items = parse_list(page, cat)
        if not items:
            # 받아왔는데 0건이면 차단이 아니라 화면 구조가 바뀐 쪽이 의심된다.
            return note_failure(f"{cat} 은 {len(page)}바이트 받았는데 글이 0건 "
                                f"(HTML 구조 변경 의심)")
        print(f"[{cat}] {len(items)}건 파싱 (최신 {items[0]['id']})")
        found.extend(items)

    # 여기까지 왔으면 읽는 데 성공했다 — 막혀 있었다고 알렸으면 풀렸다고도 알린다
    if st.get("fail_notified"):
        recov = "✅ 아이보스 게시판 읽기가 복구됐다. 새 의뢰 알림 정상."
        if dry or send_telegram(token, chat_id, recov):
            print("복구 알림 전송")
    st["fail_streak"] = 0
    st["fail_notified"] = False

    # 글번호 중복 제거 후, 오래된 글부터 보낸다 → 최신 글이 맨 아래(가장 최근 메시지)에 온다
    uniq = {}
    for it in found:
        uniq.setdefault(it["id"], it)
    new_items = [it for pid, it in sorted(uniq.items())
                 if pid not in seen and (include_closed or not it["closed"])]

    # 알림은 건너뛰지만 목록에 있던 모든 글(마감 포함)은 기록해 둔다
    all_ids = list(uniq.keys())

    if not st["seeded"] and seed_mode:
        st["seen"] = list(seen | set(all_ids))
        st["seeded"] = True
        save_state(st, dry)
        print(f"첫 실행: 알림 없이 {len(all_ids)}건 기록. 다음 실행부터 새글만 알린다.")
        return 0

    if not new_items:
        st["seen"] = list(seen | set(all_ids))
        st["seeded"] = True
        save_state(st, dry)
        print("새글 없음")
        return 0

    sent = 0
    for it in new_items:
        text = f"{it['category']}\n{it['title']}\n{it['url']}"
        if dry:
            print("--- 보낼 내용 ---\n" + text)
            ok = True
        else:
            ok = send_telegram(token, chat_id, text)
        if ok:
            seen.add(it["id"])
            sent += 1
            print(f"알림: {it['id']} {it['title'][:40]}")
            time.sleep(1.2)          # 텔레그램 속도 제한(초당 여러 건) 여유
        else:
            print(f"보류: {it['id']} — 다음 실행에 다시 시도한다")

    # 마감된 글 등 알림 대상이 아니었던 것도 이제 기록한다(다음에 열려도 다시 안 보내게)
    st["seen"] = list(seen | {pid for pid, it in uniq.items()
                              if not (include_closed or not it["closed"])})
    st["seeded"] = True
    save_state(st, dry)
    print(f"완료: {sent}/{len(new_items)}건 전송 (v{APP_VERSION})")
    return 0 if sent == len(new_items) else 1


if __name__ == "__main__":
    sys.exit(main())
