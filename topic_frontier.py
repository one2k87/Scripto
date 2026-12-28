"""주제 영역 자동 확장(2026-12-28 대표 지시: 「내가 아니어도 주제 범위가 자동으로 이동하거나 넓어지게」).

배경(실측): 12/18·22·25 세 번 모두 글 0편. 세부 영역이 5개로 고정돼 있었고 그중 2개(통신비·요금제,
사기 예방)는 금지어(요금제·알뜰폰·피싱 등)에 걸려 실제로 쓸 수 없는 영역이었다. 남은 3개 영역에서는
AI가 이미 쓴 주제만 다시 내놓아 같은 의도 차단(intent_guard)과 수요 하한에 전부 걸렸다.

동작:
  1) 영역 상태를 dashboard/data/topic_frontier.json에 기록한다(러너가 커밋).
     active(사용) · trial(새로 찾은 영역, 첫 글 전) · saturated(소재 고갈, 쉬는 중) · policy(금지어 영역)
  2) 오늘 영역 순서: 글이 적은 영역·새 영역을 앞에 둔다(고갈 영역은 쉬는 동안 빠짐).
  3) 주제가 0개로 끝난 날: 앞에 섰던 영역의 '빈손 횟수'를 올리고 2회면 21일 쉬게 한 뒤,
     새 영역을 찾아(LLM 제안 → 금지어·니치 검사 → 네이버 검색량 검증) 같은 실행 안에서 다시 시도한다.
  4) 쓸 수 있는 영역이 5개보다 적으면(7일에 1번) 미리 확장한다.
규칙·품질 관문(금지어, 같은 의도 차단, 수요 하한, 2,000자)은 그대로 — 넓히는 것은 '어디서 찾느냐'뿐이다.
"""
import json
import os
import re
from datetime import date, timedelta

BASE = os.path.dirname(os.path.abspath(__file__))
STATE = os.path.join(BASE, "dashboard", "data", "topic_frontier.json")

MIN_USABLE = 5          # 쓸 수 있는 영역이 이보다 적으면 미리 확장
SAT_EMPTY_RUNS = 2      # 앞에 섰는데 빈손 2번이면 고갈
SAT_REST_DAYS = 21      # 고갈 영역 휴식 기간
EXPAND_COOLDOWN = 7     # 미리 확장은 7일에 1번(빈손 날 확장은 쿨다운 없음)
MAX_NEW_PER_EXPAND = 2  # 한 번에 들이는 새 영역 수
POLICY_RATIO = 0.15     # 영역 이름에 금지어가 있거나, focus 단어 중 금지어 비율이 이 이상이면 policy 영역
                        # (12/28 실측: 통신비·요금제 0.21, 사기 예방 0.17, 정부·공공 0.07)


def _today():
    return date.today().isoformat()


def load():
    try:
        with open(STATE, encoding="utf-8") as f:
            return json.load(f)
    except Exception:
        return {"areas": [], "log": []}


def save(st):
    st["log"] = (st.get("log") or [])[-60:]
    os.makedirs(os.path.dirname(STATE), exist_ok=True)
    with open(STATE, "w", encoding="utf-8") as f:
        json.dump(st, f, ensure_ascii=False, indent=2)


def _words(text):
    return [w for w in re.split(r"[,·\s/()]+", str(text or "")) if len(w) >= 2]


def _is_policy(area, ban):
    if any(b and b in area.get("name", "") for b in ban):
        return True
    ws = _words(area.get("focus", "")) + _words(area.get("name", ""))
    if not ws:
        return False
    hit = sum(1 for w in ws if any(b and b in w for b in ban))
    return hit / len(ws) >= POLICY_RATIO


def sync(st, subtopics, ban):
    """site_categories.json의 기본 영역을 상태에 합친다(새 영역은 active, 금지어 영역은 policy)."""
    have = {a["slug"]: a for a in st.get("areas", [])}
    for s in subtopics or []:
        slug = s.get("slug") or s.get("name")
        if slug not in have:
            a = {"name": s.get("name", ""), "slug": slug, "focus": s.get("focus", ""),
                 "parent": s.get("parent"), "status": "active", "born": _today(),
                 "source": "site_categories", "empty_runs": 0}
            st.setdefault("areas", []).append(a)
            have[slug] = a
    for a in st.get("areas", []):
        if a.get("status") in ("active", "trial") and _is_policy(a, ban):
            a["status"] = "policy"
            st.setdefault("log", []).append(f"{_today()} {a['name']}: 금지어 영역 → policy(주제 프롬프트에서 제외)")
        if a.get("status") == "saturated" and a.get("sat_until", "") <= _today():
            a["status"], a["empty_runs"] = "active", 0
            st.setdefault("log", []).append(f"{_today()} {a['name']}: 휴식 끝 → active")
    return st


def refresh_counts(st, site):
    """영역별 공개 글 수(WP 공개 카테고리 count). 실패하면 이전 값 유지."""
    try:
        import urllib.request
        import time
        u = f"{site}/wp-json/wp/v2/categories?per_page=100&_fields=slug,count"
        ua = {"User-Agent": "Mozilla/5.0 (Macintosh; Intel Mac OS X 10_15_7) AppleWebKit/537.36 Chrome/120 Safari/537.36",
              "Accept": "application/json"}
        rows = None
        for _ in range(3):   # 12/28 실측: 짧은 간격 요청은 가끔 JSON 대신 차단 페이지가 온다
            try:
                rows = json.loads(urllib.request.urlopen(urllib.request.Request(u, headers=ua), timeout=30).read().decode("utf-8"))
                break
            except ValueError:
                time.sleep(5)
        if rows is None:
            raise ValueError("JSON 아님(3회)")
        cnt = {r["slug"]: r["count"] for r in rows}
        for a in st.get("areas", []):
            if a["slug"] in cnt:
                a["posts"] = cnt[a["slug"]]
                if a.get("status") == "trial" and a["posts"] > 0:
                    a["status"] = "active"
    except Exception as e:
        print(f"  · 영역별 글 수 조회 실패(이전 값 사용): {str(e)[:60]}")
    return st


def usable(st):
    return [a for a in st.get("areas", []) if a.get("status") in ("active", "trial")]


def order_today(st):
    """오늘 영역 순서: 새 영역(trial) → 글 적은 영역. 같은 조건이면 날짜로 회전."""
    # 하위 영역으로 나뉜 부모는 순서에서 뺀다(12/28 모의 실행: 분할 뒤 자기 글 0편이라 맨 앞에 섰다).
    # 부모 주제는 하위 영역이 나눠 받는다 — 글 배치용 목록(usable)에는 그대로 남는다.
    split_parents = {a.get("parent") for a in st.get("areas", []) if a.get("parent")}
    us = [a for a in usable(st) if a["slug"] not in split_parents]
    if not us:
        return []
    doy = date.today().timetuple().tm_yday
    rot = {a["slug"]: (i - doy) % len(us) for i, a in enumerate(us)}
    return sorted(us, key=lambda a: (a.get("status") != "trial", a.get("posts", 0) // 4, rot[a["slug"]]))


def as_subtopics(areas):
    return [{"name": a["name"], "slug": a["slug"], "focus": a.get("focus", ""), "parent": a.get("parent"),
             "seeds": a.get("seeds") or []} for a in areas]


def on_empty_run(st, lead):
    """주제 0개로 끝난 날 — 앞에 섰던 영역의 빈손 횟수를 올리고, 기준을 넘으면 쉬게 한다."""
    for a in st.get("areas", []):
        if a["slug"] == (lead or {}).get("slug"):
            a["empty_runs"] = int(a.get("empty_runs", 0)) + 1
            if a["empty_runs"] >= SAT_EMPTY_RUNS:
                a["status"] = "saturated"
                a["sat_until"] = (date.today() + timedelta(days=SAT_REST_DAYS)).isoformat()
                st.setdefault("log", []).append(f"{_today()} {a['name']}: 빈손 {a['empty_runs']}회 → {SAT_REST_DAYS}일 휴식")
    return st


def on_topics(st, topics, match):
    """주제가 나온 영역은 빈손 횟수를 0으로."""
    for t in topics or []:
        s = match(t.get("keyword", ""))
        for a in st.get("areas", []):
            if s and a["slug"] == s.get("slug"):
                a["empty_runs"] = 0
    return st


def need_expand(st, empty_today=False):
    if empty_today:
        return True
    if len(usable(st)) >= MIN_USABLE:
        return False
    last = st.get("last_expand", "")
    return not last or (date.fromisoformat(last) + timedelta(days=EXPAND_COOLDOWN)) <= date.today()


def _slugify(name, used):
    base = re.sub(r"[^a-z0-9-]", "", re.sub(r"\s+", "-", str(name).lower())) or "area"
    s, i = f"senior-{base}"[:40].strip("-"), 2
    while s in used:
        s, i = f"senior-{base}-{i}"[:40], i + 1
    return s


def expand(st, cat, chat, llm_cfg, mcfg, ban, titles, blocked=None, offniche=None):
    """새 영역 찾기: LLM 제안 → 금지어·니치·중복 검사 → 검색량 검증 → 최대 2개 trial로 추가."""
    have = st.get("areas", [])
    names = [a["name"] for a in have]
    prompt = (
        "한국어 블로그의 '세부 영역'을 새로 찾는다. 블로그 니치는 고정이다: "
        f"{cat.get('name','')} — {(cat.get('desc') or '')[:300]}\n"
        f"이미 있는 영역(다시 내지 말 것): {', '.join(names)}\n"
        f"이미 쓴 글 제목 일부: {' / '.join(titles[:40])}\n"
        f"절대 다루지 않는 단어(이 단어가 들어간 영역 금지): {', '.join(ban)}\n"
        "조건: 위 니치 안에서 아직 다루지 않은 생활 장면이어야 한다(예: 은행·병원·교통·쇼핑·사진·영상통화·"
        "TV·생활기기처럼 어르신이 실제로 막히는 디지털 상황). 금융 상품 추천·건강 치료·투자·사기 대응은 제외.\n"
        "각 영역마다 실제 사람들이 검색할 짧은 검색어 5개(2~4단어)를 함께 낸다.\n"
        '다른 말 없이 JSON 배열만: [{"name":"영역 이름(띄어쓰기·가운뎃점을 살린 자연스러운 한국어, 예: 은행 앱, 병원·약국)","slug":"english-slug","focus":"다룰 장면 나열",'
        '"seeds":["검색어1","검색어2","검색어3","검색어4","검색어5"]}] — 6개.')
    try:
        raw = chat(prompt, llm_cfg, max_tokens=1600, temperature=0.8)
        m = re.search(r"\[.*\]", str(raw), re.S)
        cands = json.loads(m.group(0)) if m else []
    except Exception as e:
        print(f"  · 새 영역 제안 실패: {str(e)[:80]}")
        return st, []
    try:
        import intent_guard as _ig
        _sim = _ig.sim
    except Exception:
        _sim = lambda a, b: 0.0
    ok = []
    for c in cands:
        text = " ".join([c.get("name", ""), c.get("focus", "")] + list(c.get("seeds") or []))
        if not c.get("name") or not c.get("seeds"):
            continue
        if any(b and b in text for b in ban) or (blocked and blocked(text)) or (offniche and offniche(text)):
            print(f"  · 새 영역 후보 제외(금지·니치 밖): {c.get('name')}")
            continue
        if any(_sim(c["name"] + " " + c.get("focus", ""), a["name"] + " " + a.get("focus", "")) >= 0.45 for a in have):
            print(f"  · 새 영역 후보 제외(기존 영역과 겹침): {c.get('name')}")
            continue
        ok.append(c)
    # 수요 검증: 검색어 5개 중 2개 이상이 하한을 넘어야 한다(측정 불가면 1개만 시험 채택)
    floor = int((mcfg or {}).get("low_volume_floor", 30))
    measured = (mcfg or {}).get("provider", "none") not in ("none", None)
    picked = []
    for c in ok:
        if len(picked) >= MAX_NEW_PER_EXPAND:
            break
        n_pass = None
        if measured:
            try:
                import metrics
                items = [{"keyword": s} for s in c["seeds"][:5]]
                metrics.enrich(items, mcfg, geo="KR")
                n_pass = sum(1 for x in items if (x.get("volume") or 0) >= floor)
            except Exception as e:
                print(f"  · 새 영역 수요 측정 실패: {str(e)[:60]}")
        if n_pass is not None and n_pass < 2:
            print(f"  · 새 영역 후보 제외(검색 수요 부족 {n_pass}/5): {c['name']}")
            continue
        if n_pass is None and picked:
            break
        used = {a["slug"] for a in have}
        slug = c.get("slug") or ""
        slug = _slugify(slug or c["name"], used) if (not slug or slug in used or not slug.isascii()) else \
            (slug if slug.startswith("senior-") else _slugify(slug, used))
        a = {"name": c["name"][:12], "slug": slug, "focus": c.get("focus", "")[:200],
             "seeds": c["seeds"][:5], "parent": None, "status": "trial", "born": _today(),
             "source": "frontier", "empty_runs": 0, "demand": n_pass}
        have.append(a)
        picked.append(a)
        st.setdefault("log", []).append(f"{_today()} 새 영역 {a['name']}({slug}) 추가 — 수요 {n_pass}/5")
        print(f"  · 새 영역 추가: {a['name']} — {a['focus'][:40]} (수요 {n_pass}/5)")
    st["areas"] = have
    st["last_expand"] = _today()
    return st, picked
