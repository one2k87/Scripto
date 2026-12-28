"""공개 글 전수 품질 점검(읽기 전용, 2026-12-28).

사이트를 바꾸지 않는다. 공개 REST·페이지만 읽어 글마다 문제를 모으고
dashboard/data/content_audit.json + docs/content_audit_<날짜>.md 를 만든다.
사용: python scripts/content_audit.py [--site https://wontheland.com]
"""
import json
import os
import re
import sys
import time
import urllib.parse
import urllib.request
from collections import Counter
from datetime import date

BASE = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, BASE)
UA = {"User-Agent": "Mozilla/5.0 (Macintosh; Intel Mac OS X 10_15_7) AppleWebKit/537.36 Chrome/120 Safari/537.36"}
OFFICIAL = ("apple.com", "samsung.com", "samsungsvc.co.kr", "gov.kr", "go.kr", "or.kr", "kakao.com", "kakaocorp.com",
            "naver.com", "google.com", "support.google.com", "mois.go.kr", "nts.go.kr", "kisa.or.kr", "kt.com",
            "tworld.co.kr", "uplus.co.kr", "korail.com", "kobus.co.kr")
TAIL = re.compile(r'<p class="(?:verified|freshness|author-box)')


def get(url, tries=3):
    for i in range(tries):
        try:
            return urllib.request.urlopen(urllib.request.Request(url, headers=UA), timeout=40).read().decode("utf-8", "ignore")
        except Exception:
            time.sleep(3 + i * 3)
    return None


def status(url):
    req = urllib.request.Request(url, headers=UA, method="HEAD")
    class NoRedir(urllib.request.HTTPRedirectHandler):
        def redirect_request(self, *a, **k):
            return None
    op = urllib.request.build_opener(NoRedir)
    try:
        return op.open(req, timeout=30).status
    except urllib.error.HTTPError as e:
        return e.code
    except Exception:
        return "ERR"


def text_of(h):
    h = re.sub(r"<script.*?</script>|<style.*?</style>", "", h, flags=re.S)
    return re.sub(r"\s+", " ", re.sub(r"<[^>]+>", " ", h)).strip()


def audit(site):
    posts = []
    for pg in (1, 2, 3):
        raw = get(f"{site}/wp-json/wp/v2/posts?per_page=100&page={pg}&_fields=id,slug,link,title,content,date,modified,featured_media,categories")
        if not raw:
            break
        try:
            rows = json.loads(raw)
        except ValueError:
            break
        if not rows:
            break
        posts += rows
        if len(rows) < 100:
            break
    try:
        import intent_guard
        sim = intent_guard.sim
    except Exception:
        sim = None
    this_year = date.today().year
    out, link_cache = [], {}
    for p in posts:
        h = p["content"]["rendered"]
        title = re.sub(r"<[^>]+>|&#?\w+;", "", p["title"]["rendered"])
        body_h = TAIL.split(h)[0]
        body = text_of(body_h)
        n = len(re.sub(r"\s", "", body))
        issues = []
        if n < 2000:
            issues.append(("분량", f"본문 {n}자(<2,000)"))
        h2 = len(re.findall(r"<h2", body_h))
        if h2 < 4:
            issues.append(("구조", f"소제목 {h2}개(<4)"))
        if not re.search(r"<img", body_h):
            issues.append(("그림", "본문 그림 0장"))
        # 시점 표현: '2026년 9월 기준'처럼 지난 달에 묶인 표현은 낡아 보인다
        for m in set(re.findall(r"(20\d\d)년\s?(\d{1,2})월(?:\s?기준|\s?현재)", body + " " + title)):
            y, mo = int(m[0]), int(m[1])
            if (this_year - y) * 12 + (date.today().month - mo) >= 2:
                issues.append(("시점", f"「{y}년 {mo}월 기준·현재」 표현 — 2개월 이상 지남"))
        for y in set(re.findall(r"(20\d\d)년", title)):
            if int(y) < this_year:
                issues.append(("시점", f"제목에 지난 연도 {y}년"))
        if re.search(r"20\d\d-\d\d|20\d\d\d\d", p["slug"]):
            issues.append(("주소", "주소에 연월 포함(주소는 바꾸지 않음 — 참고)"))
        # 수치·가격 주장: 원 단위 금액이 있는데 공식 출처 링크가 없으면 확인 필요
        ext = [urllib.parse.urlparse(u).netloc for u in re.findall(r'href="(https?://[^"]+)"', body_h)
               if "wontheland.com" not in u]
        official = [d for d in ext if any(d.endswith(o) for o in OFFICIAL)]
        money = re.findall(r"\d[\d,]*\s?(?:만\s?)?원", body)
        pct = re.findall(r"\d+(?:\.\d+)?\s?%", body)
        if not official:
            issues.append(("출처", "공식 출처 링크 0개" + (f" — 금액 {len(money)}곳" if money else "")))
        if len(pct) >= 3 and not official:
            issues.append(("수치", f"백분율 {len(pct)}곳, 출처 링크 없음"))
        # 내부 링크 상태
        for u in set(re.findall(r'href="(https://wontheland\.com/[^"#?]+)"', body_h)):
            if u not in link_cache:
                link_cache[u] = status(u)
            if link_cache[u] not in (200,):
                issues.append(("링크", f"내부 링크 {link_cache[u]}: {u.replace(site, '')[:60]}"))
        # 구조화 데이터
        for s in re.findall(r'<script type="application/ld\+json">(.*?)</script>', h, re.S):
            try:
                json.loads(s)
            except Exception:
                issues.append(("구조화", "JSON-LD 해석 실패"))
        # 첫 문장 상투어
        first = body[:120]
        if re.search(r"(알아보겠습니다|알아볼까요|살펴보겠습니다|궁금하시죠|고민이시죠)", first):
            issues.append(("문장", "첫 문장 상투어"))
        if len(title) > 45:
            issues.append(("제목", f"제목 {len(title)}자(검색 결과에서 잘림)"))
        out.append({"id": p["id"], "title": title, "link": p["link"], "chars": n, "h2": h2,
                    "date": p["date"][:10], "modified": p["modified"][:10], "issues": issues})
    # 같은 의도 의심 쌍
    pairs = []
    if sim:
        for i in range(len(out)):
            for j in range(i + 1, len(out)):
                s = sim(out[i]["title"], out[j]["title"])
                if s >= 0.30:
                    pairs.append((round(s, 2), out[i]["id"], out[j]["id"], out[i]["title"], out[j]["title"]))
    pairs.sort(reverse=True)
    return out, pairs


def report(out, pairs, site):
    today = date.today().isoformat()
    cnt = Counter(k for o in out for k, _ in o["issues"])
    lines = [f"# 원더랜드 공개 글 전수 점검 ({today})", "",
             f"- 대상: 공개 글 {len(out)}편 · 읽기 전용 점검(사이트는 바꾸지 않음) · 도구 `scripts/content_audit.py`",
             f"- 분량 중앙값 {sorted(o['chars'] for o in out)[len(out)//2]:,}자 · 문제 없는 글 {sum(1 for o in out if not o['issues'])}편", "",
             "## 문제 종류별", "", "| 종류 | 글 수 |", "|---|---:|"]
    for k, v in cnt.most_common():
        lines.append(f"| {k} | {sum(1 for o in out if any(x == k for x, _ in o['issues']))} |")
    lines += ["", "## 같은 의도 의심 쌍(제목 유사도 0.30 이상 — 판단 필요)", ""]
    lines += [f"- {s} · #{a} {ta} ↔ #{b} {tb}" for s, a, b, ta, tb in pairs[:15]] or ["- 없음"]
    lines += ["", "## 글별 목록(문제 많은 순)", ""]
    for o in sorted(out, key=lambda o: -len(o["issues"])):
        if not o["issues"]:
            continue
        lines.append(f"- **#{o['id']}** {o['title']} ({o['chars']:,}자)")
        for k, v in o["issues"]:
            lines.append(f"  - [{k}] {v}")
    return "\n".join(lines) + "\n"


if __name__ == "__main__":
    site = "https://wontheland.com"
    if "--site" in sys.argv:
        site = sys.argv[sys.argv.index("--site") + 1].rstrip("/")
    out, pairs = audit(site)
    os.makedirs(os.path.join(BASE, "dashboard", "data"), exist_ok=True)
    json.dump({"at": date.today().isoformat(), "posts": out, "pairs": pairs},
              open(os.path.join(BASE, "dashboard", "data", "content_audit.json"), "w", encoding="utf-8"),
              ensure_ascii=False, indent=1)
    md = report(out, pairs, site)
    p = os.path.join(BASE, "docs", f"content_audit_{date.today().strftime('%Y%m%d')}.md")
    open(p, "w", encoding="utf-8").write(md)
    print(md[:3000])
