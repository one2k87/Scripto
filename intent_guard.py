"""같은 검색 의도 차단(2026-12-15 대표 지시: 「다시 합치기 안 나오게」).

12/15 실측: 공개 글 60편 중 같은 의도 5쌍이 있었다(#3444↔#3813 아이폰 13 알림, #3863↔#3823 강제 재부팅,
#3787↔#3458 벨소리, #3107↔#2640 사진 백업, #3514↔#3876 잠금화면 시계). 기존 ds_dup은 '기종 + 첫 주제어'가
완전히 같을 때만 막아서 기종명이 없거나 주제어 순서가 다르면 통과했다.

방식: ①지금 사이트에 공개된 글 제목 전체를 기준으로 ②문자 유사도로 가까운 기존 글 5편을 뽑고
③LLM 한 번 호출로 '검색한 사람이 기존 글로 답을 얻는가'를 판정한다. LLM이 실패하면 규칙만으로 막는다.
"""
import json
import re
import time
import urllib.request

_CACHE = {}

# 기종 번호를 지우면 같은 절차인 주제(강제 재부팅·알림 설정 등)를 같은 의도로 본다
_MODEL = re.compile(r"(아이폰|갤럭시)\s*(?:[a-zA-Z]{0,2}\s?\d{1,2}(?:\s?(?:프로|플러스|울트라|미니|pro|plus|ultra|mini|max|fe))*)", re.I)
_STOP = {"방법", "해결", "설정", "확인", "때", "할", "법", "하는", "안", "됨", "순서", "가지", "단계", "쉽게",
         "혼자서", "시니어", "어르신", "부모님", "정리", "실전", "끝내기", "3단계", "3가지", "2가지"}


def live_titles(site="https://wontheland.com"):
    """공개 글 제목(+id). 실행당 1회만 가져온다. 실패하면 빈 목록(→ 기존 history 기반 검사만)."""
    if site in _CACHE:
        return _CACHE[site]
    # 2026-12-28: 호스팅 봇 확인 화면이 가끔 JSON 대신 나와(클라우드 실측) 한 번 실패하면 검사 전체가 조용히 축소됐다 → 재시도
    ua = {"User-Agent": "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/124.0 Safari/537.36 ScriptoBot"}
    out = []
    for attempt in range(3):
        out = []
        try:
            for page in range(1, 6):
                u = f"{site}/wp-json/wp/v2/posts?per_page=100&page={page}&_fields=id,title"
                rows = json.loads(urllib.request.urlopen(urllib.request.Request(u, headers=ua), timeout=30).read().decode("utf-8"))
                if not rows:
                    break
                out += [(r["id"], re.sub(r"<[^>]+>", "", r["title"]["rendered"])) for r in rows]
                if len(rows) < 100:
                    break
            break
        except Exception as e:
            print(f"  · 공개 글 제목 조회 실패 {attempt + 1}/3: {str(e)[:80]}")
            time.sleep(8 * (attempt + 1))
    if not out:
        print("  · 공개 글 제목을 못 가져옴 — 의도 검사가 history 기준으로만 동작")
    _CACHE[site] = out
    return out


def _norm(t):
    t = re.sub(r"&#\d+;|&[a-z]+;", " ", str(t))
    t = _MODEL.sub(lambda m: m.group(1), t)          # 아이폰 13 → 아이폰
    t = re.sub(r"[^0-9A-Za-z가-힣 ]", " ", t)
    words = [w for w in t.lower().split() if w not in _STOP]
    return " ".join(words)


def _grams(t):
    s = re.sub(r"\s+", "", _norm(t))
    return {s[i:i + 2] for i in range(len(s) - 1)}


def sim(a, b):
    ga, gb = _grams(a), _grams(b)
    return len(ga & gb) / max(1, len(ga | gb))


def nearest(text, titles, k=6):
    # 12/15 실측: 진짜 중복 쌍의 유사도가 0.12~0.41로 낮다 → 후보는 넓게(0.08) 뽑고 판정은 LLM이 한다
    sc = sorted(((sim(text, t), t) for t in titles), reverse=True)
    return [t for s, t in sc[:k] if s > 0.08]


def _llm_dups(cands, titles, chat, llm_cfg):
    """후보별 가까운 기존 글을 보여 주고 같은 의도인 후보 번호를 받는다. 실패 시 None."""
    blocks = []
    for i, c in enumerate(cands):
        near = nearest(c, titles)
        if near:
            blocks.append(f"[{i}] 새 주제: {c}\n" + "\n".join(f"   - 기존 글: {t}" for t in near))
    if not blocks:
        return set()
    prompt = (
        "블로그에 새 글을 쓰기 전 중복 검사다. 각 새 주제가 기존 글 중 하나와 '같은 검색 의도'인지 판정하라.\n"
        "같은 의도 = 그 검색어로 들어온 사람이 기존 글만 읽어도 원하는 답을 얻는 경우.\n"
        "예) '아이폰 13 카톡 알림 안옴'과 '아이폰 13 알림 안옴' → 같음 / "
        "'아이폰 15 강제 재부팅'과 '아이폰 13 강제 재부팅' → 같음(절차 동일) / "
        "'갤럭시 S24 와이파이 끊김'과 '갤럭시 S24 데이터 끊김' → 다름 / "
        "'구글 포토 vs 네이버 MYBOX 백업'과 '구글 포토 자동 백업 방법' → 같음.\n"
        "애매하면 같음으로 본다(얇은 중복 글은 사이트 전체 평가를 깎는다).\n"
        '다른 말 없이 JSON만: {"dup": [같은 의도인 새 주제 번호들]}\n\n' + "\n\n".join(blocks))
    try:
        raw = chat(prompt, llm_cfg, max_tokens=300, temperature=0)
        m = re.search(r"\{.*\}", str(raw), re.S)
        return {int(x) for x in json.loads(m.group(0)).get("dup", [])} if m else None
    except Exception as e:
        print(f"  · 의도 중복 LLM 판정 실패(규칙만 적용): {str(e)[:80]}")
        return None


def filter_candidates(cands, extra_titles=None, chat=None, llm_cfg=None, site="https://wontheland.com",
                      key=lambda c: c["keyword"]):
    """같은 의도 후보를 뺀 목록을 돌려준다. 같은 실행 안의 후보끼리도 겹치면 뒤쪽을 뺀다."""
    titles = [t for _, t in live_titles(site)] + [t for t in (extra_titles or []) if t]
    texts = [key(c) for c in cands]
    hard = {i for i, t in enumerate(texts) if any(sim(t, x) >= 0.55 for x in titles)}
    llm = _llm_dups(texts, titles, chat, llm_cfg) if (chat and llm_cfg) else None
    soft = llm if llm is not None else {i for i, t in enumerate(texts) if any(sim(t, x) >= 0.35 for x in titles)}
    drop = hard | soft
    kept, kept_txt = [], []
    for i, c in enumerate(cands):
        if i in drop:
            print(f"  · 같은 의도 기존 글 있음 → 제외: {texts[i][:40]} (≈ {(nearest(texts[i], titles, 1) or ['?'])[0][:40]})")
            continue
        if any(sim(texts[i], k) >= 0.55 for k in kept_txt):
            print(f"  · 같은 실행 후보끼리 의도 겹침 → 제외: {texts[i][:40]}")
            continue
        kept.append(c); kept_txt.append(texts[i])
    return kept
