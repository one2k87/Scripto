"""사이트 탭 자동 구성(2026-12-28 대표 지시: 「주제에 맞게 탭을 자동으로 나눠서 점차 늘어나게」).

러너에서 config.json(시크릿으로 생성)의 WP 계정으로 실행한다. 하는 일:
  1) 분할: 한 영역에 글이 SPLIT_MIN편 이상 몰리면(12/28 실측: 스마트폰 기초 31편) LLM이 글 제목으로
     하위 영역 2~4개를 제안하고 글을 나눠 담는다 → WP 하위 카테고리 생성 + 글 재배치(주소는 안 바뀜:
     고유주소가 /글이름/ 구조). 한 번 실행에 1개 영역만, 같은 영역은 다시 나누지 않는다.
  2) 탭: 글이 TAB_MIN편 이상인 영역을 메인 메뉴에 탭으로 단다. 큰 영역부터 MAX_TOP개는 HOME 바로 뒤
     맨 위 탭, 나머지는 「시니어 디지털 가이드」 아래 펼침 메뉴, 하위 영역은 부모 탭 아래 펼침 메뉴.
     이 스크립트가 만든 메뉴 항목(클래스 auto-tab)만 만들고 고치고 지운다 — 소개·문의 등 기존 항목은 손대지 않는다.
사용: python scripts/site_structure.py [--dry]
"""
import json
import os
import re
import sys

BASE = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, BASE)
import requests  # noqa: E402

import topic_frontier as tf  # noqa: E402

TAB_MIN = 3        # 탭이 되는 최소 공개 글 수
SPLIT_MIN = 15     # 하위 영역으로 나누는 기준
SUB_MIN = 3        # 나눈 하위 영역이 가져야 할 최소 글 수(못 넘으면 부모에 남김)
MAX_TOP = 4        # 맨 위 탭 최대 수 — 실제 값은 site_categories.json tabs.max_top(기본 0: 전부 펼침 메뉴)
TAG = "auto-tab"
LOG = os.path.join(BASE, "dashboard", "data", "site_structure.json")
TABS = {}   # site_categories.json의 "tabs" 설정(main에서 채움)


def _cfg():
    with open(os.path.join(BASE, "config.json"), encoding="utf-8") as f:
        return json.load(f)


class WP:
    def __init__(self, wp):
        import base64
        self.base = (wp.get("site_url") or "").rstrip("/")
        tok = base64.b64encode(f"{wp.get('username','')}:{wp.get('app_password','')}".encode()).decode()
        self.h = {"Authorization": f"Basic {tok}"}

    def get(self, path, **params):
        out, page = [], 1
        while True:
            r = requests.get(f"{self.base}/wp-json/wp/v2/{path}", headers=self.h,
                             params={**params, "per_page": 100, "page": page}, timeout=30)
            if r.status_code != 200:
                if page == 1:
                    raise RuntimeError(f"GET {path} {r.status_code}: {r.text[:120]}")
                break
            rows = r.json()
            out += rows if isinstance(rows, list) else [rows]
            if not isinstance(rows, list) or len(rows) < 100:
                break
            page += 1
        return out

    def post(self, path, data):
        r = requests.post(f"{self.base}/wp-json/wp/v2/{path}", headers=self.h, json=data, timeout=30)
        if r.status_code not in (200, 201):
            raise RuntimeError(f"POST {path} {r.status_code}: {r.text[:160]}")
        return r.json()

    def delete(self, path):
        r = requests.delete(f"{self.base}/wp-json/wp/v2/{path}", headers=self.h, params={"force": "true"}, timeout=30)
        return r.status_code


def _cat_tree(cats):
    by_slug = {c["slug"]: c for c in cats}
    kids = {}
    for c in cats:
        kids.setdefault(c["parent"], []).append(c)
    def total(c):
        return c["count"] + sum(total(k) for k in kids.get(c["id"], []))
    return by_slug, kids, total


def split_one(wp, st, cats, chat, llm_cfg, ban, dry):
    """글이 몰린 영역 하나를 하위 영역으로 나눈다. 나눴으면 True."""
    by_slug, kids, total = _cat_tree(cats)
    parents_split = {a.get("parent") for a in st["areas"] if a.get("parent")}
    cand = [a for a in st["areas"] if a.get("status") in ("active", "trial") and not a.get("parent")
            and a["slug"] in by_slug and a["slug"] not in parents_split
            and by_slug[a["slug"]]["count"] >= SPLIT_MIN and not a.get("split_done")]
    if not cand:
        print("[분할] 나눌 영역 없음")
        return False
    area = max(cand, key=lambda a: by_slug[a["slug"]]["count"])
    cat = by_slug[area["slug"]]
    posts = wp.get("posts", categories=cat["id"], status="publish", _fields="id,title")
    rows = [(p["id"], re.sub(r"<[^>]+>|&#?\w+;", "", p["title"]["rendered"])) for p in posts]
    print(f"[분할] {area['name']} {len(rows)}편 → 하위 영역 제안 요청")
    prompt = (
        f"블로그 '{area['name']}' 분류에 글이 {len(rows)}편 몰려 있다. 독자가 메뉴에서 찾기 쉽게 하위 분류 2~4개로 나눈다.\n"
        "조건: 하위 분류마다 글이 3편 이상, 이름은 띄어쓰기·가운뎃점을 살린 자연스러운 한국어(예: 화면·소리 설정, 사진 백업), 서로 겹치지 않게. 어디에도 안 맞는 글은 넣지 않는다.\n"
        f"쓰지 않는 단어: {', '.join(ban)}\n"
        "글 목록(번호: 제목):\n" + "\n".join(f"{i}: {t}" for i, t in rows) +
        '\n\n다른 말 없이 JSON만: {"subareas":[{"name":"이름","slug":"english-slug","focus":"다루는 장면","posts":[글번호들]}]}')
    try:
        raw = chat(prompt, llm_cfg, max_tokens=2500, temperature=0.2)
        subs = json.loads(re.search(r"\{.*\}", str(raw), re.S).group(0)).get("subareas", [])
    except Exception as e:
        print(f"[분할] 제안 해석 실패: {str(e)[:100]}")
        return False
    ids = {i for i, _ in rows}
    used, plan = set(), []
    for s in subs:
        name = str(s.get("name", "")).strip()[:12]
        pids = [int(x) for x in s.get("posts", []) if int(x) in ids and int(x) not in used]
        if not name or any(b and b in name for b in ban) or len(pids) < SUB_MIN:
            print(f"[분할] 하위 영역 제외: {name or '?'} ({len(pids)}편)")
            continue
        used.update(pids)
        plan.append((name, s.get("slug") or "", str(s.get("focus", ""))[:200], pids))
    if len(plan) < 2:
        print("[분할] 쓸 만한 하위 영역이 2개 미만 — 나누지 않음")
        area["split_done"] = tf._today()
        return False
    slugs = {c["slug"] for c in cats}
    for name, slug, focus, pids in plan:
        slug = tf._slugify(slug if slug and slug.isascii() else name, slugs)
        slugs.add(slug)
        print(f"[분할] + {name} ({slug}) {len(pids)}편{' [DRY]' if dry else ''}")
        if not dry:
            c = wp.post("categories", {"name": name, "slug": slug, "parent": cat["id"],
                                       "description": focus})
            for pid in pids:
                wp.post(f"posts/{pid}", {"categories": [c["id"]]})
        st["areas"].append({"name": name, "slug": slug, "focus": focus, "parent": area["slug"],
                            "status": "active", "born": tf._today(), "source": "split", "empty_runs": 0})
    area["split_done"] = tf._today()
    st.setdefault("log", []).append(f"{tf._today()} {area['name']} 분할 → {', '.join(p[0] for p in plan)}")
    return True


def sync_names(wp, st, cats, dry):
    """영역 이름(topic_frontier.json)과 WP 카테고리 이름을 맞춘다 — 이름을 고치면 다음 실행에 탭·분류명이 따라간다."""
    by_slug = {c["slug"]: c for c in cats}
    for a in st["areas"]:
        c = by_slug.get(a["slug"])
        if c and c["name"] != a["name"]:
            print(f"[이름] {c['name']} → {a['name']}{' [DRY]' if dry else ''}")
            if not dry:
                wp.post(f"categories/{c['id']}", {"name": a["name"]})
                c["name"] = a["name"]


def sync_tabs(wp, st, cats, dry):
    """영역 탭을 메인 메뉴에 맞춘다. 만든 항목(auto-tab)만 관리."""
    r = requests.get(f"{wp.base}/wp-json/wp/v2/menu-locations", headers=wp.h, timeout=30)
    locs = r.json() if r.status_code == 200 else {}
    menu_id = next((v.get("menu") for k, v in (locs or {}).items() if k == "primary" and v.get("menu")), None) \
        or next((v.get("menu") for v in (locs or {}).values() if v.get("menu")), None)
    if not menu_id:
        print(f"[탭] 메인 메뉴를 찾지 못함(menu-locations {r.status_code}) — 건너뜀")
        return
    items = wp.get("menu-items", menus=menu_id)
    by_slug, kids, total = _cat_tree(cats)
    by_id = {c["id"]: c for c in cats}
    mine = {it["object_id"]: it for it in items if TAG in (it.get("classes") or [])}
    others = [it for it in items if TAG not in (it.get("classes") or [])]
    hub = next((it for it in others if it.get("object") == "category"
                and by_id.get(it.get("object_id"), {}).get("parent") == 0
                and by_id.get(it.get("object_id"), {}).get("slug") != "uncategorized"), None)
    home = next((it for it in others if it.get("parent") == 0), None)

    areas = [a for a in st["areas"] if a.get("status") in ("active", "trial", "saturated", "policy") and a["slug"] in by_slug]
    top = sorted([a for a in areas if not a.get("parent") and total(by_slug[a["slug"]]) >= TAB_MIN],
                 key=lambda a: -total(by_slug[a["slug"]]))
    subs = [a for a in areas if a.get("parent") and by_slug[a["slug"]]["count"] >= TAB_MIN]
    want = []   # (area, parent_kind, parent_ref)
    max_top = min(MAX_TOP, int(TABS.get("max_top", 0)))
    for i, a in enumerate(top):
        want.append((a, "top" if i < max_top else "hub", None))
    for a in subs:
        want.append((a, "area", a["parent"]))
    print(f"[탭] 원하는 탭 {len(want)}개 · 현재 자동 탭 {len(mine)}개 · 맨 위 {min(len(top), max_top)}개")

    # 법적 페이지 묶기(12/28 대표 결정 「맨 위로 올리기」): 문의·개인정보처리방침·이용약관·면책조항을
    # 「소개」 펼침 메뉴 아래로 옮겨 맨 위 자리를 영역 탭에 준다. 페이지 자체는 그대로 열린다.
    legal = [int(x) for x in (TABS.get("legal_items") or [])] if TABS.get("group_legal") else []
    legal_parent = int(TABS.get("legal_parent") or 0)
    if legal and legal_parent:
        for n, it in enumerate([x for x in others if x["id"] in legal]):
            want_order = 50 + legal.index(it["id"])
            if it.get("parent") != legal_parent or it.get("menu_order") != want_order:
                print(f"[탭] 법적 페이지 → 소개 아래: {re.sub(r'<[^>]+>', '', it.get('title', {}).get('rendered', ''))}{' [DRY]' if dry else ''}")
                if not dry:
                    wp.post(f"menu-items/{it['id']}", {"parent": legal_parent, "menu_order": want_order})
                it["parent"] = legal_parent
    # 맨 위 순서(12/28 정정): 기존 항목 순서는 tabs.top_order(메뉴 항목 id 목록)로 고정한다.
    # 첫 적용 때 API 순서로 다시 매기다 「도구 모음」이 HOME 앞으로 간 사고가 있었다.
    fixed = [int(x) for x in (TABS.get("top_order") or [])]
    top_others = [it for it in others if it.get("parent") == 0]
    if fixed:
        top_others.sort(key=lambda x: fixed.index(x["id"]) if x["id"] in fixed else len(fixed) + x.get("menu_order", 0))
    else:
        top_others.sort(key=lambda x: x.get("menu_order", 0))
    order, top_slots, seq = {}, {}, 1
    for it in top_others[:1]:
        order[it["id"]] = seq; seq += 1
    for a, kind, _ in want:
        if kind == "top":
            top_slots[a["slug"]] = seq; seq += 1
    for it in top_others[1:]:
        order[it["id"]] = seq; seq += 1
    reorder = bool(fixed) or bool(top_slots)

    made = {}
    def upsert(a, parent_item_id, menu_order):
        cid = by_slug[a["slug"]]["id"]
        data = {"title": a["name"], "type": "taxonomy", "object": "category", "object_id": cid,
                "menus": menu_id, "parent": parent_item_id or 0, "menu_order": menu_order,
                "status": "publish", "classes": [TAG]}
        cur = mine.get(cid)
        if cur and cur.get("parent") == (parent_item_id or 0) and cur.get("menu_order") == menu_order \
                and re.sub(r"<[^>]+>", "", cur.get("title", {}).get("rendered", "")) == a["name"]:
            made[a["slug"]] = cur["id"]
            return
        print(f"[탭] {'고침' if cur else '추가'}: {a['name']} (위치 {'맨 위' if not parent_item_id else '펼침'}){' [DRY]' if dry else ''}")
        if dry:
            made[a["slug"]] = cur["id"] if cur else -1
            return
        res = wp.post(f"menu-items/{cur['id']}" if cur else "menu-items", data)
        made[a["slug"]] = res["id"]

    for a, kind, _ in want:                      # 부모 먼저(맨 위·허브), 하위는 다음
        if kind == "top":
            upsert(a, 0, top_slots[a["slug"]])
        elif kind == "hub":
            upsert(a, hub["id"] if hub else 0, 100 + len(made))
    for a, kind, ref in want:
        if kind == "area":
            pid = made.get(ref)
            if pid and pid > 0:
                upsert(a, pid, 200 + len(made))
    if not dry and reorder:
        for it in top_others:                       # 기존 맨 위 항목은 순서만 맞춘다(내용은 그대로)
            if order.get(it["id"]) and order[it["id"]] != it.get("menu_order"):
                wp.post(f"menu-items/{it['id']}", {"menu_order": order[it["id"]]})
    keep = {by_slug[a["slug"]]["id"] for a, _, _ in want}
    for cid, it in mine.items():
        if cid not in keep:
            print(f"[탭] 내림(조건 미달): {re.sub(r'<[^>]+>', '', it.get('title', {}).get('rendered', ''))}{' [DRY]' if dry else ''}")
            if not dry:
                wp.delete(f"menu-items/{it['id']}")


def main():
    dry = "--dry" in sys.argv
    cfg = _cfg()
    wp = WP(cfg.get("wordpress") or {})
    if not wp.base:
        print("[구조] WP 설정 없음 — 건너뜀")
        return
    from llm import chat
    ban = (cfg.get("safety", {}) or {}).get("blocklist_extra", []) or []
    try:
        site = json.load(open(os.path.join(BASE, "data", "site_categories.json"), encoding="utf-8"))
        subs = (site.get("categories") or [{}])[0].get("subtopics") or []
        TABS.update(site.get("tabs") or {})
    except Exception:
        subs = []
    st = tf.load()
    tf.sync(st, subs, ban)
    cats = wp.get("categories", _fields="id,name,slug,parent,count")
    if split_one(wp, st, cats, chat, cfg["llm"], ban, dry):
        cats = wp.get("categories", _fields="id,name,slug,parent,count")
    tf.refresh_counts(st, wp.base)
    sync_names(wp, st, cats, dry)
    sync_tabs(wp, st, cats, dry)
    if not dry:
        tf.save(st)
    try:
        log = json.load(open(LOG, encoding="utf-8"))
    except Exception:
        log = []
    log = (log + [{"at": tf._today(), "dry": dry, "areas": [(a["name"], a.get("status"), a.get("posts"))
                                                            for a in st["areas"]]}])[-30:]
    if not dry:
        json.dump(log, open(LOG, "w", encoding="utf-8"), ensure_ascii=False, indent=2)


if __name__ == "__main__":
    main()
