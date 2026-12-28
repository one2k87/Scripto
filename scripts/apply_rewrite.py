"""승인된 글 수정안을 한 번에 적용(2026-12-28).

수정안 목록(manifest, JSON)을 읽어 글마다 본문만 바꾸고, 끝부분(검증·기준일·작성자·관련 글·JSON-LD)은 그대로 둔다.
적용 전 원본을 data/rewrite/backup/<id>_<날짜>.html 로 남기고, 적용 후 IndexNow로 알린다.
기본은 시험 실행(--apply 없으면 바꾸지 않음). 러너에서 config.json(시크릿)으로 실행한다.

manifest 형식:
{"items": [
  {"id": 3442, "mode": "replace_body", "html": "data/rewrite/fix_3442_1228.html", "title": "(선택) 새 제목"},
  {"id": 3172, "mode": "insert_before", "html": "data/rewrite/add_3172_1228.html", "before": "<h2>자주 묻는 질문"},
  {"id": 2663, "mode": "replace_text", "pairs": [["2026년 9월 기준으로", ""]]}
]}
사용: python scripts/apply_rewrite.py data/rewrite/manifest_1228.json [--apply]
"""
import base64
import json
import os
import re
import sys
import time
from datetime import date

import requests

BASE = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
TAIL = re.compile(r'<p class="(?:verified|freshness|author-box|ai-notice)')


# stale "as of" filler: "2026년 10월 기준, ..." adds no fact and ages the post.
# Sentences with prices/fees/percent keep their date (the date qualifies a number) and are only flagged.
_STALE = re.compile(r"(?:(?<=[\s>(])|^)(20\d\d)년\s?(?:\d{1,2}월\s?)?(?:현재\s?기준|기준|현재)(?:으로|에도|도)?(?:,\s?|\s(?!확인|이며|입니다|의\s|작성))")
_SELF_DATED = re.compile(r"이 글은 [^.]*20\d\d년[^.]*(?:기준|현재)[^.]*작성")
_STALE_PAREN = re.compile(r"\s?\(20\d\d년\s?(?:\d{1,2}월\s?)?기준\)")
_STALE_TAIL = re.compile(r",\s?20\d\d년\s?(?:\d{1,2}월\s?)?기준\)")
_NUMERIC = re.compile(r"\d[\d,]*\s?(?:원|만\s?원|%|GB|기가)|요금|비용|가격|수수료")


def strip_stale_filler(body, pid):
    parts = re.split(r"(?<=[.!?])(\s+)", body)
    out = []
    for s in parts:
        if _SELF_DATED.search(s) and "<" not in s:
            print(f"  [{pid}] 문장 삭제: {s.strip()[:90]}")
            continue
        if not (_STALE.search(s) or _STALE_PAREN.search(s) or _STALE_TAIL.search(s)):
            out.append(s)
            continue
        if _NUMERIC.search(re.sub(r"<[^>]+>", "", s)):
            print(f"  [{pid}] 유지(수치 문장): {re.sub(r'<[^>]+>', '', s)[:90]}")
            out.append(s)
            continue
        t = _STALE.sub("", _STALE_TAIL.sub(")", _STALE_PAREN.sub("", s)))
        print(f"  [{pid}] - {re.sub(r'<[^>]+>', '', s).strip()[:90]}\n  [{pid}] + {re.sub(r'<[^>]+>', '', t).strip()[:90]}")
        out.append(t)
    return re.sub(r"(?<=[.!?]) {2,}", " ", "".join(out))


def main():
    if len(sys.argv) < 2:
        print(__doc__)
        return 1
    apply = "--apply" in sys.argv
    man = json.load(open(os.path.join(BASE, sys.argv[1]), encoding="utf-8"))
    cfg = json.load(open(os.path.join(BASE, "config.json"), encoding="utf-8"))
    wp = cfg.get("wordpress") or {}
    site = (wp.get("site_url") or "").rstrip("/")
    tok = base64.b64encode(f"{wp.get('username','')}:{wp.get('app_password','')}".encode()).decode()
    H = {"Authorization": f"Basic {tok}", "User-Agent": "Mozilla/5.0 (ScriptoBot)"}
    bdir = os.path.join(BASE, "data", "rewrite", "backup")
    os.makedirs(bdir, exist_ok=True)
    done, urls = [], []
    for it in man.get("items", []):
        pid = int(it["id"])
        p = None
        for k in range(3):
            r = requests.get(f"{site}/wp-json/wp/v2/posts/{pid}", headers=H, params={"context": "edit"}, timeout=30)
            try:
                p = r.json() if r.status_code == 200 else None
            except ValueError:
                p = None
            if p and "content" in p:
                break
            print(f"[{pid}] 읽기 재시도 {k + 1} ({r.status_code}, {r.headers.get('content-type', '')})")
            time.sleep(5 + k * 5)
        if not (p and "content" in p):
            print(f"[{pid}] 읽기 실패 — 건너뜀")
            continue
        raw = p["content"]["raw"]
        m = TAIL.search(raw)
        body, tail = (raw[:m.start()], raw[m.start():]) if m else (raw, "")
        mode = it.get("mode")
        if mode == "set_categories":
            old_c, new_c = p.get("categories", []), [int(c) for c in it["categories"]]
            print(f"[{pid}] 분류 {old_c} → {new_c}{'' if apply else ' [시험]'}")
            if apply and old_c != new_c:
                w = requests.post(f"{site}/wp-json/wp/v2/posts/{pid}", headers=H, json={"categories": new_c}, timeout=60)
                print(f"[{pid}] 저장 {w.status_code}")
            continue
        if mode == "replace_body":
            # keep the related-posts block (internal links) that sits before the tail
            rel = re.search(r"<h2[^>]*>(?:(?!</h2>).)*?함께 보면 좋은 글", body, re.S)
            keep = body[rel.start():] if rel else ""
            new_body = open(os.path.join(BASE, it["html"]), encoding="utf-8").read().strip() + "\n" + keep
        elif mode == "insert_before":
            add = open(os.path.join(BASE, it["html"]), encoding="utf-8").read().strip() + "\n"
            hm = re.search(r"<h2[^>]*>(?:(?!</h2>).)*?" + re.escape(it.get("before", "")), body, re.S)
            if not hm:
                print(f"[{pid}] 넣을 자리(제목 '{it.get('before')}') 없음 — 건너뜀")
                continue
            new_body = body[:hm.start()] + add + body[hm.start():]
        elif mode == "strip_stale_filler":
            new_body = strip_stale_filler(body, pid)
        elif mode == "replace_text":
            new_body = body
            for a, b in it.get("pairs", []):
                new_body = new_body.replace(a, b)
        else:
            print(f"[{pid}] 알 수 없는 mode {mode}")
            continue
        if new_body == body and not it.get("title"):
            print(f"[{pid}] 바뀐 것 없음")
            continue
        n_old = len(re.sub(r"\s|<[^>]+>", "", body))
        n_new = len(re.sub(r"\s|<[^>]+>", "", new_body))
        print(f"[{pid}] {mode}: 본문 {n_old}자 → {n_new}자{' · 제목 변경' if it.get('title') else ''}{'' if apply else ' [시험]'}")
        if not apply:
            continue
        open(os.path.join(bdir, f"{pid}_{date.today().strftime('%Y%m%d')}.html"), "w", encoding="utf-8").write(raw)
        data = {"content": new_body + tail}
        if it.get("title"):
            data["title"] = it["title"]
        w = requests.post(f"{site}/wp-json/wp/v2/posts/{pid}", headers=H, json=data, timeout=60)
        print(f"[{pid}] 저장 {w.status_code}")
        if w.status_code == 200:
            done.append(pid)
            urls.append(w.json().get("link"))
    key = (wp.get("indexnow_key") or "").strip()
    if apply and urls and key:
        body = {"host": site.split("//")[1], "key": key, "keyLocation": f"{site}/{key}.txt", "urlList": urls}
        for ep in ("https://api.indexnow.org/indexnow", "https://searchadvisor.naver.com/indexnow"):
            try:
                print("IndexNow", ep.split("/")[2], requests.post(ep, json=body, timeout=30).status_code)
            except Exception as e:
                print("IndexNow 실패", e)
    print(f"적용 {len(done)}편: {done}" if apply else "시험 실행 끝(바꾼 것 없음)")
    return 0


if __name__ == "__main__":
    sys.exit(main())
