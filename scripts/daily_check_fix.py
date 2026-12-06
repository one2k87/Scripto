# -*- coding: utf-8 -*-
"""매일 서버에서 점검하고, 옵트인 시 자동 수리까지 — '점검·수리의 서버 이전' v1 (2026-08-31).

왜: 종전엔 사용자가 대시보드를 열고 '전체 점검'과 '한 번에 고치기'를 눌러야 했다.
반복 작업은 자동화한다는 셀프서브 원칙에 따라, 대시보드의 본문 정밀 점검
(_dcQuickScore와 동일한 채점 스키마·임계값)을 파이썬으로 이식해 매일 실행에 넣었다.

- 결과는 dashboard/data/site_check.json → 앱의 '오늘 할 일' 인박스가 읽는다.
- data/site_categories.json 의 "auto_repair": true 면 60점 미만 글을
  Gemini로 재작성(하루 최대 5편 — 폭주 방지 캡)하고 검증 후 반영한다.
- 결과 요약을 텔레그램으로 보낸다(문제가 있거나 수리했을 때만).
"""
import json
import math
import os
import re
import sys
import datetime

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
import requests

cfg = json.load(open("config.json", encoding="utf-8"))
wp = cfg.get("wordpress", {}) or {}
site = (wp.get("site_url") or "").rstrip("/")
if not site or "your-blog" in site:
    print("[check] site_url 없음 — 건너뜀"); raise SystemExit(0)

try:
    site_file = json.load(open("data/site_categories.json", encoding="utf-8"))
except Exception:
    site_file = {}
AUTO_REPAIR = bool(site_file.get("auto_repair"))
REPAIR_CAP = int(site_file.get("auto_repair_cap", 5))

# ── 대시보드 _dcQuickScore 이식 (임계값은 실측 보정값 그대로) ─────────────
EXP = [r"실수", r"주의", r"조심", r"자주 (?:나|생기|발생)", r"흔히", r"잘못", r"실패",
       r"경고", r"이라면", r"라면 ", r"경우에 따라", r"에 따라 (?:다르|갈리)", r"장단", r"비교"]
CLICHE = [r"알아보겠습니다", r"살펴보겠습니다", r"이번 글에서는", r"도움이 되셨", r"마무리하겠습니다",
          r"함께 알아봐", r"참고하시기 바랍니다"]
FAKE = r"제가 (?:직접|경험|현장에서|작업할|시공|준비한)|겪었(?:습니다|기 때문|던)|겪으면서|경험 때문이었|현장을 경험|체감하게 된|느끼게 됐|(?:이해|정리)하게 된 건"


def strip_tags(h):
    return re.sub(r"\s+", " ", re.sub(r"<[^>]+>", " ", h or "")).strip()


def score_post(html):
    txt = strip_tags(html)
    sents = [s.strip() for s in re.split(r"(?<=[.!?다요죠])\s+", txt) if len(s.strip()) > 4]
    n = len(sents) or 1
    ends = {}
    for s in sents:
        m = re.search(r"(습니다|입니다|세요|해요|니다|있다|없다|한다|이다|까요|죠)\W*$", s)
        k = m.group(1) if m else "기타"
        ends[k] = ends.get(k, 0) + 1
    end_ratio = round(max(ends.values()) / n * 100) if ends else 0
    hedge = sum(1 for s in sents if re.search(r"(할 수 있습니다|일 수 있습니다|하는 것이 좋습니다|하시기 바랍니다)\W*$", s))
    hedge_ratio = round(hedge / n * 100)
    ordinal = len(re.findall(r"첫째[,.\s][\s\S]{0,120}?둘째[,.\s][\s\S]{0,120}?셋째", txt))
    comma3 = len(re.findall(r"[가-힣]+, [가-힣]+, [가-힣]+ 등", txt))
    triads = (ordinal + comma3) if (ordinal >= 2 or comma3 >= 4) else 0
    len_cv = 1.0
    if len(sents) >= 12:
        L = [len(s) for s in sents]
        mean = sum(L) / len(L)
        len_cv = math.sqrt(sum((x - mean) ** 2 for x in L) / len(L)) / mean if mean else 1
    fixed_end = bool(re.search(r"(결론적으로|요약하자면|지금까지 살펴본|이상으로)", txt[-260:]))
    exp = sum(1 for p in EXP if re.search(p, txt))
    cliche = sum(1 for p in CLICHE if re.search(p, txt))
    nums = len(re.findall(r"\d+(?:\.\d+)?\s*(?:mm|cm|m|만원|원|시간|분|kg|평|%|개|년|일)", txt))
    imgs = len(re.findall(r"<img", html or ""))
    fake_exp = len(re.findall(FAKE, txt))

    sc, issues = 100, []
    if exp == 0: sc -= 25; issues.append("실전 신호 0")
    elif exp <= 1: sc -= 10; issues.append("실전 신호 약함")
    if len(txt) < 800: sc -= 25; issues.append(f"본문 {len(txt)}자 — 너무 짧음")
    elif len(txt) < 1200: sc -= 12; issues.append(f"본문 {len(txt)}자 — 얇음")
    if nums < 3: sc -= 10; issues.append("구체 수치 부족")
    if end_ratio >= 80: sc -= 20; issues.append(f"어미 단조 {end_ratio}%")
    elif end_ratio >= 65: sc -= 10; issues.append(f"어미 단조 {end_ratio}%")
    if cliche >= 5: sc -= 20; issues.append(f"상투 표현 {cliche}종")
    elif cliche >= 3: sc -= 12; issues.append(f"상투 표현 {cliche}종")
    if imgs == 0: sc -= 8; issues.append("본문 이미지 없음")
    if hedge_ratio > 20: sc -= 12; issues.append(f"완충 표현 {hedge_ratio}%")
    if triads > 0: sc -= 8; issues.append(f"셋 묶음 {triads}회")
    if len_cv < 0.35: sc -= 10; issues.append(f"문장 길이 균일(CV {len_cv:.2f})")
    if fixed_end: sc -= 6; issues.append("고정 마무리")
    if fake_exp >= 3: sc -= 18; issues.append(f"1인칭 경험담 창작 의심 {fake_exp}건")
    elif fake_exp >= 1: sc -= 9; issues.append(f"1인칭 경험담 표현 {fake_exp}건")
    return max(0, sc), issues, len(txt)


# ── 글 수집·채점 ───────────────────────────────────────────────
posts = []
for pg in (1, 2):
    try:
        r = requests.get(f"{site}/wp-json/wp/v2/posts",
                         params={"per_page": 50, "page": pg, "_fields": "id,title,content,link"},
                         headers={"User-Agent": "Mozilla/5.0 (ScriptoBot)"}, timeout=30)
        if not r.ok: break
        chunk = r.json(); posts += chunk
        if len(chunk) < 50: break
    except Exception as e:
        print(f"[check] 목록 실패: {e}"); break

# 2026-09-16 실측: 10:25 실행에서 WP 목록이 0편으로 돌아와 site_check.json이 n=0·avg=0으로
# 덮였다(라이브에는 3편 존재). 앱·부검 봇·신청 게이트가 이 파일을 근거로 판단하므로
# '조용한 0'은 오판을 만든다. 0편이면 기존 파일을 보존하고 경고만 남긴다.
if not posts:
    print("[check] ⚠️ 발행 글 0편 조회 — 조회 실패로 보고 기존 site_check.json 보존(덮어쓰지 않음)")
    raise SystemExit(0)

scored = []
for p in posts:
    sc, issues, ln = score_post(p.get("content", {}).get("rendered", ""))
    scored.append({"id": p["id"], "title": strip_tags(p["title"]["rendered"])[:60],
                   "link": p.get("link", ""), "score": sc, "len": ln, "issues": issues})
fails = [x for x in scored if x["score"] < 60]
# 2026-10-12: 본문이 중간에 잘린 글(integrity 감사 '본문 잘림 의심') 또는 REPAIR_FORCE 지정 글은 점수와 무관하게 재작성 대상
_force = {int(x) for x in os.getenv("REPAIR_FORCE", "").replace(" ", ",").split(",") if x.strip().isdigit()}
try:
    _aud = json.load(open("dashboard/data/integrity_audit.json", encoding="utf-8"))
    _force |= {int(k) for k, v in (_aud.get("warnings") or {}).items() if any("잘림 의심" in m for m in v)}
except Exception:
    pass
if _force:
    _by = {x["id"]: x for x in scored}
    _forced = []
    for _id in sorted(_force, reverse=True):          # 최신 글부터
        if _id in _by:
            _by[_id]["issues"] = ["본문이 중간에 잘려 있음(문장을 끝까지 완성하고 빠진 뒷부분을 채울 것)"] + _by[_id]["issues"]
            _forced.append(_by[_id])
    fails = _forced + [x for x in fails if x not in _forced]   # 잘린 글이 하루 캡(5편)을 먼저 쓴다
    # 2026-12-07 코드리뷰 #11: 사이트 설정 auto_repair=false 를 덮어쓰지 않는다(공개 글을 동의 없이 재작성하지 않음).
    print(f"[check] 본문 잘림 재작성 대상 {len(_forced)}편 (auto_repair={AUTO_REPAIR}; 꺼져 있으면 보고만)")
avg = round(sum(x["score"] for x in scored) / len(scored)) if scored else 0
print(f"[check] {len(scored)}편 채점 — 평균 {avg}점 · 미달 {len(fails)}편")

# ── 자동 수리 (옵트인, 하루 캡) ─────────────────────────────────
repaired, repair_fail = [], []
if AUTO_REPAIR and fails:
    from llm import chat
    from publisher import update_post_content

    RULES = """[반드시 지킬 것 — 기계로 검사합니다]
1. 실전 신호 3개 이상: 자주 나는 실수·실패 시나리오, 조건 분기("벽이 석고보드라면 A, 콘크리트라면 B"),
   순서를 어기면 생기는 문제, 방법·부품 2가지 장단 비교.
   ⚠️ 겪지 않은 1인칭 경험담을 창작하지 말고, 원문에 있는 것("제가 경험했던"류)은 관찰형으로 바꾸세요.
2. 실측형 수치 4개 이상(규격·가격대·시간·개수). 원문에 없는 수치는 범위로.
3. 금지 문구: 알아보겠습니다/살펴보겠습니다/이번 글에서는/도움이 되셨기를/마무리하겠습니다.
4. 같은 어미 3문장 연속 금지, 10자 이하 짧은 문장 3개 이상.
5. 완충 표현 마무리 문장은 전체의 1/4 이하.
6. 셋 묶음 나열 금지(2개나 4개로).
7. 마지막 문단을 "결론적으로/요약하자면"으로 시작하지 말 것.
8. 이 글만의 정보 이득 1가지(비교표/실패 시나리오/분기표/실측 범위 중 택1).
9. 분량은 원문 이상(최소 1,300자). 소제목(h2/h3) 구조 유지.
10. 광고 자리(<div class="ad-slot">…</div>)와 기존 이미지·링크는 그대로 둘 것.
[출력] 순수 HTML 본문만. 코드블록 금지. <p>로 시작."""

    # 2026-12-07 코드리뷰 #11: 같은 글은 최대 2번까지만 자동 재작성(실패 글 무한 재호출·과금 방지)
    _att_path = "data/repair_attempts.json"
    try:
        _att = json.load(open(_att_path, encoding="utf-8"))
    except Exception:
        _att = {}
    _targets = [f for f in fails if _att.get(str(f["id"]), 0) < 2][:REPAIR_CAP]
    for f in _targets:
        _att[str(f["id"])] = _att.get(str(f["id"]), 0) + 1
    try:
        json.dump(_att, open(_att_path, "w", encoding="utf-8"), ensure_ascii=False, indent=1)
    except Exception as _e:
        print(f"[repair] 시도 기록 저장 실패: {_e}")
    for f in _targets:
        try:
            # 2026-10-12: rendered(플러그인 목차·wpautop 포함)가 아니라 raw를 읽고, 꼬리(FAQ·고지·JSON-LD)는
            # LLM에 보내지 않으며, 잘린 출력은 integrity.rewrite_guard가 버린다.
            import integrity
            from publisher import _auth_header
            _ah = {**_auth_header(wp["username"], wp["app_password"])} if wp.get("username") else {}
            r = requests.get(f"{site}/wp-json/wp/v2/posts/{f['id']}?_fields=content&context=edit",
                             headers=_ah, timeout=30)
            orig = (r.json().get("content", {}) or {}).get("raw") or r.json().get("content", {}).get("rendered", "")
            body, _tail = integrity.split_tail(orig)
            prompt = (f"아래 한국어 블로그 글 HTML을 '가치 있는 실전 글'로 다시 쓰세요. "
                      f"현재 감점 사유: {', '.join(f['issues'][:5])}\n\n{RULES}\n\n[원문]\n{body}")
            neo = chat(prompt, cfg["llm"], max_tokens=16000, temperature=0.7)
            neo = integrity.rewrite_guard(orig, neo) or ""
            nsc, nis, nlen = score_post(neo) if neo else (0, [], 0)
            if neo and nsc >= 70 and nlen >= max(1100, int(f["len"] * 0.85)) and not integrity.critical(integrity.check(neo)):
                if update_post_content(wp, f["id"], neo):
                    repaired.append(f"{f['title'][:24]} {f['score']}→{nsc}점")
                else:
                    repair_fail.append(f"{f['title'][:20]}(업로드)")
            else:
                repair_fail.append(f"{f['title'][:20]}(검증 {nsc}점)")
        except Exception as e:
            repair_fail.append(f"{f['title'][:20]}({str(e)[:30]})")
    print(f"[repair] 수리 {len(repaired)}편 · 실패 {len(repair_fail)}편")

# ── 인박스 검사 2종 (2026-09-07, 픽토 98c5230 이식) ─────────────
# 왜: 둘 다 "사람이 사이트를 직접 열어봐야" 알던 문제 — 감지는 앱이 한다.
#  ① 기본 글 존재: WP 기본 콘텐츠가 공개 중이면 색인 품질 신호를 깎는다(9/5 픽담 실측).
#  ② imgv2 미적용: reimage.yml이 건너뛰는 기준과 동일하게 content.raw의 마커를 센다.
IMGV2_MARK = "<!--imgv2-->"
DEFAULT_SLUGS = {"posts": ["hello-world"], "pages": ["sample-page"]}

_H = {"User-Agent": "Mozilla/5.0 (ScriptoBot)"}
try:
    from publisher import _auth_header
    if wp.get("username") and wp.get("app_password"):
        _H.update(_auth_header(wp["username"], wp["app_password"]))
except Exception as e:
    print(f"[check] WP 인증 헤더 없음({e}) — 공개 조회로 진행")


def _title_of(item):
    t = item.get("title") or {}
    return strip_tags(t.get("rendered") or t.get("raw") or "")[:40]


defaults_found = []
for _kind, _slugs in DEFAULT_SLUGS.items():
    for _slug in _slugs:
        try:
            r = requests.get(f"{site}/wp-json/wp/v2/{_kind}", headers=_H,
                             params={"slug": _slug, "status": "publish",
                                     "_fields": "id,title,link"}, timeout=20)
            for it in (r.json() if r.ok else []):
                defaults_found.append({"kind": _kind, "id": it["id"],
                                       "title": _title_of(it), "link": it.get("link", "")})
        except Exception as e:
            print(f"[check] 기본 글 조회 실패 {_kind}/{_slug}: {e}")

# ③ 라인 오염 감시(2026-09-07): 애드센스 라인 발행 글에 제휴(쿠팡)·픽담 흔적이 있으면
#    즉시 경고. 패턴은 site_categories.json의 line_forbid(단일 소스). imgv2 루프에 얹어 비용 0.
_forbid = []
try:
    _scj = json.load(open("data/site_categories.json", encoding="utf-8"))
    if _scj.get("line", "adsense") == "adsense":
        _forbid = _scj.get("line_forbid") or []
except Exception:
    pass

noimgv2, imgv2_checked, contamination = [], 0, []
try:
    _pg = 1
    while True:
        r = requests.get(f"{site}/wp-json/wp/v2/posts", headers=_H,
                         params={"per_page": 50, "page": _pg, "status": "publish",
                                 "context": "edit", "_fields": "id,title,content"}, timeout=30)
        if not r.ok:
            raise RuntimeError(f"HTTP {r.status_code}")
        batch = r.json()
        for it in batch:
            imgv2_checked += 1
            c = it.get("content") or {}
            body = c.get("raw") or c.get("rendered") or ""
            if IMGV2_MARK not in body:
                noimgv2.append({"id": it["id"], "title": _title_of(it)})
            hits = [f for f in _forbid if f in body]
            if hits:
                contamination.append({"id": it["id"], "title": _title_of(it), "hits": hits})
            # 목차 2중 제거(2026-09-14 실측): Easy TOC 플러그인이 자동 목차를 넣는데
            # 옛 파이프라인 자체 목차(nav.toc)가 본문에 남아 있으면 한 글에 목차가 둘 뜬다.
            # 생성기는 이미 목차를 안 넣도록 고쳤고, 여기서는 기발행분을 멱등하게 정리한다.
            if '<nav class="toc"' in body:
                import re as _re
                neo = _re.sub(r'<nav class="toc".*?</nav>', "", body, count=1, flags=_re.S)
                if neo != body:
                    try:
                        from publisher import update_post_content
                        if update_post_content(wp, it["id"], neo):
                            print(f"[check] 목차 2중 제거 #{it['id']}")
                    except Exception as _e:
                        print(f"[check] 목차 제거 실패 #{it['id']}: {_e}")
        if len(batch) < 50:
            break
        _pg += 1
except Exception as e:
    # context=edit는 인증 필요 — 막히면 이미 받아둔 rendered 본문으로 근사.
    print(f"[check] imgv2 정밀 조회 실패({e}) — rendered 본문으로 대체")
    imgv2_checked = len(posts)
    noimgv2 = [{"id": p["id"], "title": _title_of(p)}
               for p in posts
               if IMGV2_MARK not in ((p.get("content") or {}).get("rendered") or "")]

print(f"[check] 기본 글 잔존 {len(defaults_found)}건 · imgv2 미적용 {len(noimgv2)}/{imgv2_checked}편")

# ── 결과 저장 + 텔레그램 ───────────────────────────────────────
out = {"at": datetime.datetime.now().isoformat()[:19], "n": len(scored), "avg": avg,
       "fails": [{k: x[k] for k in ("id", "title", "score", "issues")} for x in fails],
       "auto_repair": AUTO_REPAIR, "repaired": repaired, "repair_fail": repair_fail,
       "defaults": defaults_found,
       "noimgv2": {"n": len(noimgv2), "of": imgv2_checked, "posts": noimgv2[:20]},
       "contamination": contamination[:20]}
os.makedirs("dashboard/data", exist_ok=True)
json.dump(out, open("dashboard/data/site_check.json", "w", encoding="utf-8"),
          ensure_ascii=False, indent=1)

try:
    import notify
    idx_line, ghost_line = "", ""
    try:
        idx = json.load(open("dashboard/data/index_status.json", encoding="utf-8"))
        pn = len([r for r in idx["results"] if r["url"] != idx["site"] + "/"])
        pp = len([r for r in idx["results"] if r["verdict"] == "PASS" and r["url"] != idx["site"] + "/"])
        idx_line = f"\n🚦 구글 색인 {pp}/{pn}편"
        ghosts = idx.get("ghosts") or []
        if ghosts:
            # 이미 SC 삭제 요청을 넣었으면 며칠간 색인 상태에 남는 게 정상 — 잔소리 대신 대기 안내.
            # 14일이 지나도 남아 있으면 그때 다시 행동 경고로 승격한다(2026-09-02 중복 알림 실측).
            req = ""
            try:
                req = (json.load(open("data/removed_urls.json", encoding="utf-8")) or {}).get("sc_removal_requested", "")
            except Exception:
                pass
            days = 99
            if req:
                import datetime as _dt
                days = (_dt.date.today() - _dt.date.fromisoformat(req)).days
            if req and days <= 14:
                ghost_line = f"\n👻 삭제 잔재 {len(ghosts)}건 — 삭제 요청 처리 대기 중({req} 요청, 보통 며칠 내 반영)"
            else:
                ghost_line = (f"\n👻 삭제 글 검색 잔재 {len(ghosts)}건 — SC 삭제 도구에서 제거하세요\n"
                              "https://search.google.com/search-console/removals")
    except Exception:
        pass
    # 2026-09-01부터 '무소식 = 정상'도 매일 한 줄로 알린다 — 앱을 안 열어도 아는 상태가 제품의 약속.
    msg = (f"📋 <b>스크립토 아침 점검</b>\n"
           f"글 {len(scored)}편 · 평균 {avg}점 · 미달 {len(fails)}편{idx_line}{ghost_line}")
    if contamination:
        msg += (f"\n🚨 라인 오염 감지! 애드센스 라인 글 {len(contamination)}편에서 제휴·픽담 흔적 발견 "
                f"({contamination[0]['title'][:20]}… · {' ,'.join(contamination[0]['hits'][:2])}) — 즉시 확인 필요")
    if defaults_found:
        msg += (f"\n🧹 워드프레스 기본 글 {len(defaults_found)}건이 아직 공개 중 "
                f"({' · '.join(d['title'] for d in defaults_found[:2])}) — 앱 유지관리 > 기본 콘텐츠 정리")
    if noimgv2:
        msg += f"\n🖼️ 이미지 v2 미적용 {len(noimgv2)}/{imgv2_checked}편 — 앱 유지관리 > 이미지 재교체"
    if repaired: msg += "\n🔧 자동 수리: " + " / ".join(repaired[:3])
    if repair_fail: msg += "\n⚠️ 수리 실패: " + " / ".join(repair_fail[:3])
    if fails and not AUTO_REPAIR: msg += "\n앱에서 '한 번에 고치기'를 실행하세요 (또는 자동 수리를 켜세요)"
    if not (fails or repaired or repair_fail or defaults_found or noimgv2 or contamination): msg += "\n✅ 이상 없음 (라인 격리 포함)"
    notify.send(cfg, msg)
except Exception as e:
    print(f"[notify] 건너뜀: {e}")
