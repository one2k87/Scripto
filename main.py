"""
main.py - 카테고리 집중 애드센스 수익형 파이프라인 (한국어 전용).

하루 흐름:
1) 히스토리(과거 발행 제목) 로드 → 중복 방지용
2) 선택한 고단가 카테고리 안에서 주제 생성
     long   = 저경쟁 롱테일 (상위노출 쉬움)
     season = 시즌/이벤트 선점 (2~4주 미리)
3) (옵션) 네이버 검색량 실측으로 저경쟁 후보 선별
4) 각 주제로 수익형 글 생성 (이전 글로 내부링크 → 카테고리 클러스터)
5) (옵션) WordPress 게시 / 복붙 HTML 저장
6) 히스토리 갱신 + 구글시트 로깅 + 대시보드 데이터 저장

실행: python main.py   설정: config.json
"""

import os
import re
import json
import time
import html as html_mod
from datetime import datetime

import random
import topics
import metrics
import images
import quality
import strategy
import ramp
import accuracy
import monitor
import notify
import insights
import supabase_client
from llm import chat, classify_error
import generator                      # AD_CODE 배선용(모듈 전역을 세팅해야 하므로 모듈째 import)
from generator import generate_article, generate_series
from publisher import (publish_to_wordpress, upload_media, add_update_banner,
                       submit_indexnow, get_post, update_post_content, trash_post)
from sheets import log_rows

BASE = os.path.dirname(os.path.abspath(__file__))
OUT_DIR = os.path.join(BASE, "output")
DASH_DATA = os.path.join(BASE, "dashboard", "data")
HISTORY = os.path.join(DASH_DATA, "history.json")


LOW_DEMAND_SKIPS = []   # 2026-12-13: 수요 하한 미달로 건너뛴 레인(0편 경보 문구 구분용)


def load_config():
    path = os.path.join(BASE, "config.json")
    if not os.path.exists(path):
        raise SystemExit("config.json 이 없습니다. config.example.json 을 복사해 만드세요.")
    with open(path, encoding="utf-8") as f:
        return json.load(f)


def load_history():
    if os.path.exists(HISTORY):
        try:
            with open(HISTORY, encoding="utf-8") as f:
                return json.load(f)
        except Exception:
            pass
    return {"articles": []}   # [{title, slug, url, kind, keyword, date}]


def save_history(hist):
    os.makedirs(DASH_DATA, exist_ok=True)
    with open(HISTORY, "w", encoding="utf-8") as f:
        json.dump(hist, f, ensure_ascii=False, indent=2)


def get_categories(cfg):
    """config에서 카테고리 목록을 만든다(구버전 site.category 호환).

    ⚠️ 원본 dict의 키를 '버리지 않는다'. 화이트리스트로 재조립하던 옛 구현이
    같은 사고를 두 번 냈다(2026-09-16 subtopics 누락 → 하위영역 순환 무효,
    2026-09-17 counts 누락 → 카테고리별 발행량 2편 설정이 전역 기본값 1편으로
    되돌아가 하루 1편만 생산). 카테고리 설정에 키를 추가하는 사람이 이 함수를
    같이 고쳐야 한다면, 그건 언젠가 잊힌다.
    """
    if cfg.get("categories"):
        out = []
        for c in cfg["categories"]:
            d = dict(c)                                   # 원본 보존이 기본
            d.setdefault("name", "")
            d.setdefault("desc", "")
            d["wp_category"] = c.get("wp_category") or c.get("name", "")
            d.setdefault("wp_slug", "")
            d["subtopics"] = c.get("subtopics") or []
            out.append(d)
        return out
    site = cfg.get("site", {})
    return [{"name": site.get("category", ""), "desc": site.get("category_desc", ""),
             "wp_category": site.get("category", ""), "wp_slug": ""}]


def collect_lane(cfg, cat, lane, n_slots, exclude):
    """
    한 카테고리(cat) 안에서 한 갈래(lane)의 주제를 n_slots개 확보한다.
      1) 후보 생성 → 2) 저경쟁/시즌 지속 판별 → 3) long은 네이버 실측 선별
    """
    mcfg = cfg.get("metrics", {}) or {}
    measured = mcfg.get("provider", "none") not in ("none", None)
    # 하위 영역(subtopics) 주입 후 후보 다양성이 줄 수 있어 여유를 준다
    # (2026-09-16: 슬롯 2인데 1편만 생산된 건의 원인 후보 — 후보 수를 로그로 남겨 내일 판정)
    pool = max(4, n_slots + 3)

    _lt = []
    # 검색어 갭(2026-11-02, serp_loop): 실제로 구글에 노출됐는데 맞는 글이 없는 검색어 = 검증된 수요.
    # 자동완성보다 앞에 둔다(자동완성은 '있을 법한' 수요, 갭은 '우리에게 이미 노출된' 수요).
    try:
        _gq = json.load(open(os.path.join(DASH_DATA, "query_gaps.json"), encoding="utf-8")).get("queries", [])
        _gq = [q for q in _gq if not topics.ds_dup(q, exclude) and q not in exclude]
        if _gq:
            print(f"  · 검색어 갭(GSC 실측) {len(_gq)}개 우선 반영 (예: {_gq[0]})")
            _lt = _gq[:8]
    except Exception:
        pass
    if lane == "long" and "시니어" in str(cat.get("name", "")):
        try:
            _lt = _lt + topics.longtail_seeds(exclude=exclude)
            print(f"  · 기종+증상 자동완성 후보 {len(_lt)}개" + (f" (예: {_lt[0]})" if _lt else ""))
        except Exception as e:
            print(f"  · 자동완성 건너뜀: {e}")
    # 2026-12-29 실측: 이미 글이 있는 씨앗(지메일 비밀번호 찾기 등)이 매번 후보를 독차지해 같은 의도로 전부 막혔다
    # → 공개 글과 가까운 씨앗은 미리 빼고, 영역을 바꾼 재시도에서는 씨앗 없이 새 영역만 보게 한다.
    if _lt:
        try:
            import intent_guard
            _titles = [t for _, t in intent_guard.live_titles(
                ((cfg.get("wordpress") or {}).get("site_url") or "https://wontheland.com").rstrip("/"))]
            _before = len(_lt)
            def _covered(q):
                gq = intent_guard._grams(q)
                return bool(gq) and any(len(gq & intent_guard._grams(t)) / len(gq) >= 0.6 for t in _titles)
            _lt = [q for q in _lt if not _covered(q)]
            if len(_lt) < _before:
                print(f"  · 이미 글이 있는 씨앗 {_before - len(_lt)}개 제외(남은 씨앗 {len(_lt)}개)")
        except Exception as e:
            print(f"  · 씨앗 중복 정리 건너뜀: {e}")
    if cat.get("_area_focus"):
        _lt = []
        print("  · 영역 재시도: 검색어 씨앗 없이 새 영역 중심으로 후보 생성")
    raw = chat(topics.build_topic_prompt(cat["name"], cat["desc"], lane, pool, exclude=exclude,
                                         winners=cfg.get("_insight_hints"),
                                         intent=cfg.get("_today_intent"), longtail=_lt),
               cfg["llm"], max_tokens=1400, temperature=0.9)   # 2026-10-14: 900이면 마지막 줄이 잘려 깨진 주제가 들어갔다
    cand = topics.parse_topics(raw, pool)
    # 백로그 주제 재고 합류(#49, 2026-09-07): 옛 초안에서 추출한 주제를 후보의 절반까지 공급.
    # 재고 주제도 이후의 모든 검증(금지·기업 필터 → 저경쟁/시즌 판별 → 네이버 실측 →
    # 본문 최신성 검증)을 신규 주제와 똑같이 통과해야 발행된다. 케이던스는 늘지 않는다.
    try:
        import backlog
        bl = backlog.draw(cat["name"], max(1, pool // 2), exclude)
        if bl:
            print(f"  · 백로그 재고 주제 {len(bl)}개 합류(전체 재검증 대상)")
            cand = bl + cand
    except Exception as e:
        print(f"  · 백로그 합류 건너뜀: {e}")
    # 금지·위험 주제 필터(성인/도박/과장의료/저작권/전쟁 등 자동 제외)
    extra_block = (cfg.get("safety", {}) or {}).get("blocklist_extra", [])
    before = len(cand)
    cand = [c for c in cand if not topics.is_blocked(c["keyword"], extra_block)]
    if len(cand) < before:
        print(f"  · 금지·위험 주제 {before - len(cand)}개 제외")
    # 일반인이 클릭 안 하는 기업·전문가·B2B 주제 제거(안전망)
    before = len(cand)
    cand = [c for c in cand if not topics.is_corporate(c["keyword"])]
    _meta = [c for c in cand if topics.is_meta_topic(c["keyword"])]
    if _meta:
        print(f"  · 메타 주제 제외 {len(_meta)}건: {[c['keyword'][:30] for c in _meta]}")
    cand = [c for c in cand if not topics.is_meta_topic(c["keyword"])]
    if len(cand) < before:
        print(f"  · 기업·전문가용 주제 {before - len(cand)}개 제외(일반인 관점 유지)")
    # 니치 이탈 차단(2026-09-11, 6회차 반려 대응): 정책·금융류는 신규든 백로그 재고든 전부 제외
    before = len(cand)
    cand = [c for c in cand if not topics.is_offniche(c["keyword"])]
    if len(cand) < before:
        print(f"  · 니치 이탈 주제 {before - len(cand)}개 제외(현재 니치 고정)")
    # 자기 사이트 기종+주제 중복 차단(2026-11-02): 문자열이 달라도 같은 기종·같은 주제면 제외
    before = len(cand)
    _kept = []
    for c in cand:
        if topics.ds_dup(c["keyword"], list(exclude or []) + [k["keyword"] for k in _kept]):
            continue
        _kept.append(c)
    cand = _kept
    if len(cand) < before:
        print(f"  · 기종+주제 중복 {before - len(cand)}개 제외")
    # 같은 검색 의도 차단(2026-12-15 대표 지시: 합치기 5쌍 재발 방지) — 공개 글 전체 대비, LLM 판정 + 규칙 백업
    try:
        import intent_guard
        before = len(cand)
        cand = intent_guard.filter_candidates(cand, extra_titles=list(exclude or []), chat=chat, llm_cfg=cfg.get("llm"),
                                              site=((cfg.get("wordpress") or {}).get("site_url") or "https://wontheland.com").rstrip("/"))
        if len(cand) < before:
            print(f"  · 같은 의도 {before - len(cand)}개 제외")
    except Exception as e:
        print(f"  · 의도 중복 검사 건너뜀: {e}")
    # 형제 사이트(픽담) 동일 제목 회피(2026-09-08): 9/1 두 사이트가 완전히 같은 제목을
    # 생성한 실측 사고의 대칭 방어. 공개 제목만 사용, 회피 전용(내부링크 등 불사용).
    try:
        import sibling
        before = len(cand)
        cand = [c for c in cand if not sibling.is_dup(c["keyword"])]
        if len(cand) < before:
            print(f"  · 형제 사이트 중복 주제 {before - len(cand)}개 제외")
    except Exception as e:
        print(f"  · 형제 중복 회피 건너뜀: {e}")

    # 지속 판별(저경쟁 vs 시즌). 속도 위해 perf.classify=false 면 건너뜀
    # (이미 lane별 프롬프트로 생성했으므로 끄더라도 분류 자체는 유지됨)
    if cfg.get("perf", {}).get("classify", True):
        print(f"  · 주제 판별(저경쟁/시즌) 중…")
        topics.classify_topics(cand, cat["name"], chat, cfg["llm"])
        match = [c for c in cand if c.get("lane_ai") == lane]
        ordered = match + [c for c in cand if c.get("lane_ai") != lane]  # 부족하면 나머지로 보충
    else:
        ordered = cand

    # 3) long은 네이버 실측 + '비율(traffic_ratio)'로 선별
    #    traffic_ratio: 검색량 우선의 비율(0~100). 0=상위노출만, 100=검색량만, 30=상위노출 위주+검색량 약간
    ratio = cfg.get("traffic_ratio")
    if ratio is None:  # 구버전 keyword_strategy 호환
        ratio = {"rankable": 0, "traffic": 100, "balanced": 30}.get(
            (cfg.get("keyword_strategy") or "balanced").lower(), 30)
    ratio = max(0, min(100, int(ratio)))
    traffic_set = set()

    if measured:   # 2026-11-11: season 레인도 수요 검증
        print(f"  · {lane} 후보 검색량 측정(네이버)… (검색량 비율={ratio}%)")
        metrics.enrich(ordered, mcfg, geo="KR", want_steadiness=True)
        floor = mcfg.get("low_volume_floor", 1000)
        comp_rank = {"낮음": 0, "중간": 1, "높음": 2, "": 1}

        def v(x):
            return x.get("volume") if x.get("volume") is not None else (x.get("interest") or 0)

        # 측정 불가(응답 없음)만 통과시키고, 응답이 왔는데 빠진 키워드는 희귀어로 탈락(2026-11-11).
        above = [x for x in ordered
                 if (x.get("volume") is None and not x.get("measured")) or v(x) >= floor]
        # 2026-12-13 대표 결정(s-floor-1213): 하한을 넘는 후보가 없으면 그날은 발행하지 않는다
        # (예전엔 `or ordered`로 전부 통과 → 검색량 최소값 글이 나갔다, 마크토 12/8 구멍 A).
        if not above:
            print(f"  · 수요 하한 {floor} 넘는 후보 0 — 오늘 이 레인은 발행 안 함")
            LOW_DEMAND_SKIPS.append(lane)
            return []
        # 주제 검수(2026-11-11): 클릭 매력도 2 이하는 슬롯이 남을 때만 뺀다.
        _weak = [x for x in above if 0 < (x.get("click") or 0) <= 2]
        if _weak and len(above) - len(_weak) >= n_slots:
            print(f"  · 클릭 매력 낮은 주제 {len(_weak)}건 제외: {[(x.get('query') or x['keyword'])[:20] for x in _weak]}")
            above = [x for x in above if x not in _weak]
        print(f"  · 수요 하한 {floor}: 측정 {sum(1 for x in ordered if x.get('measured'))}/{len(ordered)} · 통과 {len(above)}")
        n_traffic = round(n_slots * ratio / 100.0)          # 검색량 우선으로 뽑을 개수
        n_rank = n_slots - n_traffic                        # 상위노출(경쟁낮음) 우선 개수
        rank_sorted = sorted(above, key=lambda x: (comp_rank.get(str(x.get("competition", "")), 1), -v(x)))
        traffic_sorted = sorted(above, key=lambda x: (-v(x), -(x.get("click") or 0)))

        picked = []
        for x in rank_sorted:                               # 상위노출 몫 먼저
            if len(picked) >= n_rank:
                break
            if x not in picked:
                picked.append(x)
        for x in traffic_sorted:                            # 검색량 몫
            if len([p for p in picked if id(p) in traffic_set]) >= n_traffic:
                break
            if x not in picked:
                picked.append(x); traffic_set.add(id(x))
        for x in rank_sorted + traffic_sorted:              # 모자라면 채우기
            if len(picked) >= n_slots:
                break
            if x not in picked:
                picked.append(x)
        print("  · 선별(검색어/검색량/경쟁/클릭):", [(p.get("query") or p["keyword"], p.get("volume"), p.get("competition"), p.get("click")) for p in picked[:n_slots]])
        ordered = picked

    sel = ordered[:n_slots]
    if len(sel) < n_slots:
        print(f"  · ⚠️ 슬롯 미충족 — 요청 {n_slots} / 확보 {len(sel)}(후보 {len(cand)}→선별 {len(ordered)})")
    # 상위노출 강화 대상 표시: 검색량 몫으로 뽑혔거나 경쟁도 중간/높음이면 강화 글로 작성
    for kw in sel:
        comp = str(kw.get("competition", ""))
        kw["competitive"] = (id(kw) in traffic_set) or (comp in ("중간", "높음")) or (ratio >= 60 and not measured)
    return sel


IMG_ERRS = []   # 이미지 생성 실패 사유 수집(관측용)
import threading as _threading
_IMG_LOCK = _threading.Lock()   # 2026-12-07 코드리뷰 #10

def make_image_resolver(cfg, auto_publish, category="", budget=None):
    """[[IMG:설명]] → 실제 이미지 자동 생성 후 <figure> 반환하는 콜백(카테고리별).
    budget={"used":n,"max":N} 로 실행 1회당 이미지 개수를 제한(비용 상한)."""
    imgcfg = dict(cfg.get("images", {}) or {})
    if imgcfg.get("provider") in ("gemini", "imagen", "google", "free") and not imgcfg.get("api_key"):
        imgcfg["api_key"] = cfg["llm"].get("api_key_paid") or cfg["llm"].get("api_key", "")   # Gemini 키 재사용(free도 도해 1순위)
    wp_cfg = cfg.get("wordpress", {})
    out = os.path.join(OUT_DIR, "images")
    try:
        import images as _im
        _im.LLM_CFG = cfg.get("llm", {}) or {}
    except Exception:
        pass

    if imgcfg.get("provider", "none") in ("none", None, ""):
        return None

    def resolver(desc, idx):
        # 2026-12-07 코드리뷰 #10: 병렬 생성 시 images 모듈 전역값(LAST_*)과 예산 차감이 글끼리 섞이지 않게
        # 생성~전역값 읽기를 잠금 안에서 한 번에 처리한다(이미지 생성만 직렬화, 글 생성은 계속 병렬).
        with _IMG_LOCK:
            if budget is not None and budget.get("used", 0) >= budget.get("max", 10 ** 9):
                return None                      # 비용 상한 초과 → 자리표시로 대체
            path = images.generate_image(desc, imgcfg, out, idx, category=category)
            if not path:
                err = getattr(images, "LAST_ERR", "")
                if err:
                    IMG_ERRS.append(err[:180])
                return None
            if budget is not None:
                budget["used"] = budget.get("used", 0) + 1
            alt = getattr(images, "LAST_DESC", "") or desc   # 스타일 태그 뗀 순수 묘사
            _style, _kind = getattr(images, "LAST_STYLE", ""), getattr(images, "LAST_KIND", "")
        src = None
        if auto_publish and wp_cfg.get("enabled"):
            src = upload_media(path, wp_cfg, alt=alt)
        if not src:
            src = images.to_data_uri(path)     # 미게시/업로드 실패 시 인라인
        # 스타일별 정직한 캡션(AI 생성 고지 유지 — 애드센스 정직성)
        _notes = {"diagram": "이해를 돕기 위한 도해입니다",
                  "illust": "내용을 표현한 일러스트입니다",
                  "photo": "참고용 연출 이미지입니다",   # 2026-12-15: 'AI' 문구 삭제(대표 결정)
                  "object": "참고용 연출 이미지입니다"}
        note = (_notes.get(_style, None) if _kind == "ai" else None)
        return images.figure_html(src, alt, note)

    return resolver


def save_copy_html(article):
    os.makedirs(OUT_DIR, exist_ok=True)
    safe = "".join(c for c in article["keyword"][:40] if c.isalnum() or c in " _-").strip()
    cat = "".join(c for c in article.get("category", "")[:10] if c.isalnum())
    fname = f"{datetime.now():%Y%m%d}_{cat}_{article['kind']}_{safe}.html"
    path = os.path.join(OUT_DIR, fname)
    doc = (f'<!doctype html><html lang="ko"><head><meta charset="utf-8">'
           f'<title>{html_mod.escape(article["title"])}</title>'
           f'<meta name="description" content="{html_mod.escape(article["meta"])}"></head>'
           f'<body>{article["html"]}</body></html>')
    with open(path, "w", encoding="utf-8") as f:
        f.write(doc)
    return path


def _category_active_today(cat):
    """카테고리별 '격일' 운영. active_days: all(기본)/odd(홀수날)/even(짝수날).
    day-of-year 기준이라 요일과 무관하게 정확히 하루걸러 하루 실행된다."""
    mode = str(cat.get("active_days") or "all").strip().lower()
    if mode not in ("odd", "even"):
        return True
    doy_is_odd = (datetime.now().timetuple().tm_yday % 2 == 1)
    return doy_is_odd if mode == "odd" else (not doy_is_odd)


def _pick_subtopics(cat, n=0):
    """오늘 다룰 하위 영역 — 전부 열되 '순서'만 날짜로 돌린다(2026-09-17 개편).

    종전에는 하루 2개 영역으로 좁혔다. 글이 9편 쌓이자 그 좁은 창 안에서
    소재가 말라 '기존글과유사(중복위험)'로 전량 폐기되는 날이 이어졌다(9/17 실측).
    파이프라인 주제(카테고리)는 여전히 1개라 램프의 topic_width·완충 가드는
    그대로 지켜진다 — 넓히는 것은 그 안의 세부 영역뿐이다.

    n을 주면 그만큼만(옛 동작), 0이면 전 영역을 날짜 기준 회전 순서로 돌려준다.
    앞쪽 영역이 프롬프트에서 더 강조되므로 회전만으로도 날마다 무게중심이 바뀐다.
    """
    subs = cat.get("subtopics") or []
    if not subs:
        return []
    doy = datetime.now().timetuple().tm_yday
    k = len(subs) if not n else max(1, int(n))
    start = doy % len(subs)
    return [subs[(start + i) % len(subs)] for i in range(min(k, len(subs)))]


def _inject_areas(cat, subs, orig_desc):
    """세부 영역 목록을 카테고리 설명에 넣어 주제 생성이 그 영역 안에서 나오게 한다."""
    out = dict(cat)
    if not subs:
        return out
    _focus = "\n".join(f"{i+1}) {s['name']} — {s['focus']}" for i, s in enumerate(subs))
    out["desc"] = (f"{orig_desc}\n\n"
                   "[세부 영역 — 아래 전부가 이 사이트의 범위다]\n"
                   f"{_focus}\n"
                   "※ 오늘 뽑는 주제들은 '서로 다른 영역'에서 하나씩 고른다. "
                   "한 영역에서 둘 이상 뽑지 말 것(같은 날 비슷한 글이 나와 중복으로 폐기된다). "
                   f"※ 앞번호({subs[0]['name']})를 우선 고려하되 거기서 좋은 주제가 "
                   "없으면 주저 말고 다른 영역으로 넘어갈 것.")
    print(f"  · 세부 영역 {len(subs)}개 개방 (오늘 선두: {subs[0]['name']})")
    return out


def _match_subtopic(text, subs):
    """생성된 글을 어느 하위 카테고리에 넣을지 판정(제목·키워드 기준, 실패 시 None=상위)."""
    t = str(text or "")
    best, score = None, 0
    for s in subs:
        words = [w for w in re.split(r"[,·\s]+", (s.get("focus") or "") + " " + s.get("name", "") + " "
                                     + " ".join(s.get("seeds") or [])) if len(w) >= 2]
        hit = sum(1 for w in set(words) if w in t)
        hit += 0.5 if (hit and s.get("parent")) else 0   # 동점이면 더 좁은(하위) 영역
        if hit > score:
            best, score = s, hit
    return best if score else None


def _theme_guard(cats, hist, topic_width=None):
    """주제(카테고리) 전환 완충 장치.

    왜: 카테고리를 바꾸면 다음 실행부터 새 주제가 최대 물량으로 나간다.
    승인 직후 주제가 갑자기 바뀌는 것은 '검수 없는 대량 발행'과 함께
    애드센스가 가장 싫어하는 신호다(실제로 인테리어 블로그에 자격증
    초안이 하루 만에 생성된 사고가 있었다).

    규칙:
      · 그 주제로 이미 발행된 글 수(n)에 따라 하루 상한을 둔다
        n 0~4편 → 하루 1편, 5~9 → 2편, 10~14 → 3편, 15편↑ → 제한 없음
      · 램프의 topic_width(단계별 주제 폭)를 실제로 집행한다 —
        기존 주제를 우선하고, 폭을 넘는 '새' 주제는 이번 단계에선 보류
      · 블로그 자체가 새것(총 기록 10편 미만)이면 제한하지 않는다
        (승인 준비 단계의 첫 주제가 여기 해당)
    """
    arts = (hist or {}).get("articles") or []
    counts = {}
    for a in arts:
        c = a.get("category")
        if c:
            counts[c] = counts.get(c, 0) + 1
    total = sum(counts.values())
    if total < 10:
        return cats, []

    kept, notes = [], []
    ranked = sorted(cats, key=lambda c: -counts.get(c.get("name", ""), 0))
    width = len(ranked) if not topic_width else max(1, int(topic_width))
    for i, c in enumerate(ranked):
        n = counts.get(c.get("name", ""), 0)
        if i >= width and n == 0:
            notes.append(f"'{c['name']}' 보류 — 현 단계 주제 폭({width})을 넘는 새 주제")
            continue
        c = dict(c)
        if n < 15:
            cap = 1 + n // 5
            c["_daily_cap"] = cap
            notes.append(f"'{c['name']}' 완충 — 누적 {n}편이라 하루 최대 {cap}편(시리즈 금지)")
        kept.append(c)
    if not kept and ranked:            # 전부 보류되는 극단은 막는다
        c = dict(ranked[0]); c["_daily_cap"] = 1; kept = [c]
        notes.append(f"'{c['name']}' 최소 1편 유지")
    return kept, notes


def _plan_slots(cfg, cat=None):
    """각 갈래의 슬롯을 (series/single)로 계획. 시리즈=1슬롯(여러 편 생성).
    카테고리 dict에 'counts'가 있으면 그 카테고리 전용 발행량으로 우선 사용(없으면 전역 기본값)."""
    c = (cat or {}).get("counts") or cfg.get("counts", {})
    smin = c.get("series_min_parts", 2)
    smax = c.get("series_max_parts", 3)

    def parts():
        return random.randint(smin, smax)

    slots = []
    for _ in range(c.get("long_series", 2)):
        slots.append(("long", "series", parts()))
    for _ in range(c.get("long_single", 2)):
        slots.append(("long", "single", 1))
    for _ in range(c.get("season_series", 1)):
        slots.append(("season", "series", parts()))
    for _ in range(c.get("season_single", 1)):
        slots.append(("season", "single", 1))

    # 주제 전환 완충: 새 주제는 슬롯 수를 줄이고 시리즈(한 번에 여러 편)를 금지한다.
    cap = (cat or {}).get("_daily_cap")
    if cap:
        slots = [(lane, "single", 1) for lane, _m, _n in slots][:int(cap)]
    return slots


def _recent_for_template(hist, limit=30):
    """템플릿성 비교용 최근 글 목록. history.json에는 본문이 없으므로 제목만 사용한다
    (제목 어미 중복은 제목만으로 판정 가능. 도입부 비교는 같은 실행 내 글끼리 이뤄진다)."""
    arts = (hist or {}).get("articles", []) or []
    return [{"title": a.get("title", ""), "html": "", "opening": ""} for a in arts[-limit:]]


def _log_hold(cfg, article, reason):
    """보류 사유를 누적 기록한다(dashboard/data/quality_log.json).

    나중에 이 로그를 통째로 AI에게 넘기면, 어떤 사유가 반복되는지 보고
    생성 로직(프롬프트·임계값)을 한 번에 고칠 수 있다.
    """
    path = os.path.join("dashboard", "data", "quality_log.json")
    try:
        log = json.load(open(path, encoding="utf-8")) if os.path.exists(path) else {"entries": [], "counts": {}}
    except Exception:
        log = {"entries": [], "counts": {}}
    items = quality.classify(reason)
    entry = {
        "date": datetime.now().strftime("%Y-%m-%d"),
        "title": article.get("title", ""),
        "keyword": article.get("keyword", ""),
        "category": article.get("category", ""),
        "reason": reason,
        "codes": [c["code"] for c in items],
        "kind": "discard" if quality.is_discard(reason) else "retry",
    }
    log.setdefault("entries", []).append(entry)
    log["entries"] = log["entries"][-1000:]          # 너무 커지지 않게 최근 1000건만
    counts = log.setdefault("counts", {})
    for c in items:
        counts[c["code"]] = counts.get(c["code"], 0) + 1
    log["updated"] = datetime.now().strftime("%Y-%m-%d %H:%M")
    # 가장 많이 걸리는 사유 = 로직을 고쳐야 할 지점
    log["top"] = sorted(counts.items(), key=lambda kv: -kv[1])[:5]
    try:
        os.makedirs(os.path.dirname(path), exist_ok=True)
        json.dump(log, open(path, "w", encoding="utf-8"), ensure_ascii=False, indent=2)
    except Exception as e:
        print(f"[품질로그] 기록 실패: {e}")


def _run_category(cfg, cat, hist, auto_publish, img_budget=None):
    """한 카테고리에 대해 슬롯 계획대로 글을 생성해 리스트로 반환."""
    name = cat["name"]
    blog_url = cfg.get("blog_url", "") or cfg.get("site", {}).get("blog_url", "")
    insert_ads = cfg.get("ads", {}).get("insert_slots", True)
    # 실제 광고 코드가 없으면 generator._ad_slot()이 빈 문자열을 돌려주어 상자를 만들지 않는다.
    generator.AD_CODE = cfg.get("ads", {}).get("code", "") or ""
    author = cfg.get("author") or "편집부"
    author_bio = cfg.get("author_bio") or ""
    author_type = cfg.get("author_type") or "Organization"
    # 페르소나 단일 소스(2026-09-14): persona.json의 필명·정체성이 시크릿 AUTHOR_NAME보다 우선.
    # 주제가 바뀌면 페르소나만 갈아끼우면 바이라인·E-E-A-T 서명이 함께 따라온다.
    try:
        _pj = json.load(open("data/persona.json", encoding="utf-8"))
        _pa = _pj.get(_pj.get("mode", "auto")) or {}
        if not (_pj.get("mode") == "custom" and not _pa.get("pen_name")):
            if _pa.get("pen_name"):
                author = _pa["pen_name"]
                author_bio = (_pa.get("identity") or author_bio)   # 2026-11-13: [:120] 자르기가 문장 중간 잘림(71/79편)의 원인
                author_type = "Person"
    except Exception:
        pass
    wp_cfg = cfg.get("wordpress", {})
    resolver = make_image_resolver(cfg, auto_publish, name, img_budget)

    # 오늘의 하위 영역 주입(토픽 클러스터) — 주제 생성이 이 영역 안에서 나오게 한다
    # 2026-12-28: 영역 목록은 topic_frontier가 관리한다(고갈 영역 휴식·금지어 영역 제외·새 영역 자동 발견).
    _orig_desc = cat.get("desc", "")
    _base_cat = dict(cat)
    _frontier, _tf = None, None
    _ban = (cfg.get("safety", {}) or {}).get("blocklist_extra", []) or []
    _site_url = ((cfg.get("wordpress") or {}).get("site_url") or "https://wontheland.com").rstrip("/")
    _titles_hist = [a.get("title", "") for a in hist["articles"] if a.get("category") == name][-60:]

    def _expand(empty_today=False):
        if _tf.need_expand(_frontier, empty_today=empty_today):
            print("  · 주제 영역 자동 확장 시도" + (" (오늘 주제 0개)" if empty_today else ""))
            _tf.expand(_frontier, _base_cat, chat, cfg["llm"], cfg.get("metrics", {}), _ban, _titles_hist,
                       blocked=lambda t: topics.is_blocked(t, _ban), offniche=topics.is_offniche)

    try:
        import topic_frontier as _tf
        _frontier = _tf.load()
        _tf.sync(_frontier, cat.get("subtopics") or [], _ban)
        _tf.refresh_counts(_frontier, _site_url)
        _expand()
        _subs_today = _tf.as_subtopics(_tf.order_today(_frontier))
        cat = dict(cat)
        cat["subtopics"] = _tf.as_subtopics(_tf.usable(_frontier))   # 글 배치(하위 카테고리)에도 같은 목록
        _base_cat["subtopics"] = cat["subtopics"]
        _pol = [a["name"] for a in _frontier["areas"] if a.get("status") == "policy"]
        _sat = [a["name"] for a in _frontier["areas"] if a.get("status") == "saturated"]
        if _pol or _sat:
            print(f"  · 제외 영역 — 금지어: {_pol or '없음'} · 휴식: {_sat or '없음'}")
    except Exception as e:
        print(f"  · 주제 영역 관리 건너뜀(기존 순환 사용): {e}")
        _frontier = None
        _subs_today = _pick_subtopics(cat)          # 전 영역 개방(순서만 날짜로 회전)
    _subs_today = _subs_today[:6]
    if _subs_today:
        _keep_subs = cat.get("subtopics")
        cat = _inject_areas(_base_cat, _subs_today, _orig_desc)
        cat["subtopics"] = _keep_subs

    # 이 카테고리의 과거 글만으로 중복방지 + 내부링크
    cat_hist = [a for a in hist["articles"] if a.get("category") == name]
    exclude = [a["title"] for a in cat_hist] + [a.get("keyword", "") for a in cat_hist]
    # 2026-10-16(#3105): 관련글에 폐기·초안(md5 슬러그, ?p= 주소) 글이 섞여 404 링크가 생겼다 → 공개된 글만
    def _live(a):
        st = str(a.get("status") or "")
        u = str(a.get("post_url") or a.get("url") or "")
        sl = str(a.get("slug") or "")
        return (st in ("게시됨", "publish", "published") and u.startswith("http") and "?p=" not in u
                and not re.fullmatch(r"post-[0-9a-f]{8}", sl) and not a.get("integrity_hold"))
    related_pool = [a for a in reversed(cat_hist) if _live(a)][:6]

    print(f"\n########## [{name}] ##########")
    slots = _plan_slots(cfg, cat)
    need = {"long": sum(1 for s in slots if s[0] == "long"),
            "season": sum(1 for s in slots if s[0] == "season")}
    topic_q = {}
    for lane in ("long", "season"):
        if need[lane] <= 0:
            continue
        label = "저경쟁 롱테일" if lane == "long" else "시즌 선점"
        print(f"[{label}] 슬롯 {need[lane]}개용 주제 확보…")
        got = collect_lane(cfg, cat, lane, need[lane], exclude)
        # 보충 재시도(2026-09-16): 하위 영역 주입이 후보를 좁혀 슬롯을 못 채우는 경우가 실측됐다
        # (9/16: 슬롯 2 → 1편 생산). 부족하면 '영역 제한 없이' 한 번 더 받아 채운다.
        # 케이던스는 늘지 않는다 — 원래 계획한 슬롯 수를 채우는 것뿐이다.
        if len(got) < need[lane] and (cat.get("subtopics") or _orig_desc):
            _wide = dict(cat); _wide["desc"] = _orig_desc or cat.get("desc", "")
            _more = collect_lane(cfg, _wide, lane, need[lane] - len(got),
                                 exclude + [t["keyword"] for t in got])
            if _more:
                print(f"  · 보충 {len(_more)}건(영역 제한 없이 재수집)")
                got = got + _more
        # 2026-12-28: 이 레인이 빈손이면 앞에 선 영역을 기록하고, 새 영역을 찾아 같은 실행 안에서 한 번 더 시도
        if not got and _frontier is not None and _subs_today:
            try:
                _tf.on_empty_run(_frontier, _subs_today[0])
                _expand(empty_today=True)
                _retry_subs = _tf.as_subtopics(_tf.order_today(_frontier))[:6]
                if _retry_subs and _retry_subs[0]["slug"] != _subs_today[0]["slug"]:
                    _subs_today = _retry_subs
                    cat = _inject_areas(_base_cat, _subs_today, _orig_desc)
                    cat["subtopics"] = _tf.as_subtopics(_tf.usable(_frontier))
                    cat["_area_focus"] = True
                    print(f"  · 영역을 바꿔 재시도 (선두: {_subs_today[0]['name']})")
                    got = collect_lane(cfg, cat, lane, need[lane], exclude)
            except Exception as e:
                print(f"  · 영역 재시도 건너뜀: {e}")
        if _frontier is not None:
            _tf.on_topics(_frontier, got, lambda k: _match_subtopic(k, cat.get("subtopics") or []))
        topic_q[lane] = got
        print(f"  · 주제:", [t["keyword"] for t in got])
        exclude += [t["keyword"] for t in got]
    if _frontier is not None:
        try:
            _tf.save(_frontier)
        except Exception as e:
            print(f"  · 영역 상태 저장 실패: {e}")

    # 슬롯 → 작업 목록 구성(주제 배정). 내부링크는 과거 글 기준(병렬 안전).
    related = [{"title": r["title"], "slug": r.get("slug", ""),
                "url": r.get("post_url") or r.get("url", "")} for r in related_pool[:3]]
    jobs = []
    slot_count = {"long": 0, "season": 0}
    for lane, mode, n_parts in slots:
        q = topic_q.get(lane, [])
        if not q:
            continue
        kw = q.pop(0)
        if not kw["keyword"]:
            continue
        slot_count[lane] += 1
        jobs.append((lane, mode, n_parts, kw))

    def gen_job(job):
        lane, mode, n_parts, kw = job
        comp = bool(kw.get("competitive"))
        try:
            if mode == "series":
                print(f"-> [시리즈 {n_parts}편][{lane}]{'[상위노출강화]' if comp else ''} {kw['keyword']}")
                arts = generate_series(kw["keyword"], lane, n_parts, cfg["llm"],
                                       category=name, related=related, blog_url=blog_url,
                                       insert_ads=insert_ads, image_resolver=resolver, author=author,
                                       author_bio=author_bio, author_type=author_type,
                                       competitive=comp)
            else:
                print(f"-> [단일][{lane}]{'[상위노출강화]' if comp else ''} {kw['keyword']}")
                arts = generate_article(kw["keyword"], lane, cfg["llm"],
                                        category=name, related=related, blog_url=blog_url,
                                        insert_ads=insert_ads, image_resolver=resolver, author=author,
                                        author_bio=author_bio, author_type=author_type,
                                        competitive=comp,
                                        search_query=(kw.get("query") if kw.get("measured") else ""))
        except Exception as e:
            print(f"[오류] '{kw['keyword']}' 글 생성 실패(건너뜀): {e}")
            return []
        for a in arts:
            a["category"] = name
            a["wp_category"] = cat.get("wp_category", name)
            a["wp_category_slug"] = cat.get("wp_slug", "")
            # 하위 카테고리 배치(상위는 그대로 유지 — 사이트 구조만 깊어진다)
            _sub = _match_subtopic(f"{a.get('title','')} {a.get('keyword','')}", cat.get("subtopics") or [])
            if _sub:
                _par = next((x for x in (cat.get("subtopics") or []) if _sub.get("parent") and x["slug"] == _sub["parent"]), None)
                a["wp_parent_category"] = _par["name"] if _par else cat.get("wp_category", name)
                a["wp_parent_slug"] = _par["slug"] if _par else cat.get("wp_slug", "")
                a["wp_category"] = _sub["name"]
                a["wp_category_slug"] = _sub.get("slug", "")
            # 독창성 층(2026-10-10): 하위 영역에 맞는 실측 표·도구·공공 화면을 본문에 끼운다.
            # 네트워크 없이 dashboard/data/originality/*.json만 읽으므로 생성 속도에 영향 없음.
            try:
                import originality as _orig
                a["html"], _oc = _orig.enrich_html(a.get("html", ""), a.get("wp_category_slug", ""), title=a.get("title", ""))
                if _oc: print(f"  · 독창성 층 삽입 [{a.get('wp_category_slug')}]")
            except Exception as _e:
                print("  ⚠️ 독창성 층 건너뜀:", _e)
            a["volume"] = kw.get("volume")
            a["competition"] = kw.get("competition", "")
            a["steadiness"] = kw.get("steadiness")
            a["interest"] = kw.get("interest")
            a["lane_reason"] = kw.get("lane_reason", "")
        return arts

    # 생성은 병렬(이미지·글 대기시간 겹치기), 게시/저장은 순차(WP 안정)
    workers = max(1, int(cfg.get("perf", {}).get("workers", 3)))
    generated = []
    if workers > 1 and len(jobs) > 1:
        from concurrent.futures import ThreadPoolExecutor
        with ThreadPoolExecutor(max_workers=workers) as ex:
            for arts in ex.map(gen_job, jobs):
                generated += arts
    else:
        for job in jobs:
            generated += gen_job(job)

    # 품질 게이트: 분량·구조·키워드 스터핑·중복 검사 (같은 실행 글끼리 유사도 비교)
    safety = cfg.get("safety", {}) or {}
    force_draft = safety.get("force_draft", True)
    # 템플릿성 비교용: 최근 생성/발행 글(제목·도입부)
    recent_ref = _recent_for_template(hist, limit=int(safety.get("template_window", 30)))
    for i, a in enumerate(generated):
        others = [b["html"] for j, b in enumerate(generated) if j != i]
        peers = recent_ref + [{"title": b.get("title", ""), "html": b.get("html", "")}
                              for j, b in enumerate(generated) if j < i]
        ok, reason = quality.check(a, others, safety, recent=peers)
        a["quality"] = "통과" if ok else "보류"
        a["quality_reason"] = reason
        # 최신성·정확성 검증(연도/진행상태/불확실 주장) → 문제 있으면 '글을 다시 씀'
        try:
            hold, summ = accuracy.check(a, chat, cfg.get("llm", {}), safety)
            a["accuracy_summary"] = summ
            # 점검에서 끝내지 않고 실제 재작성(자동). safety.auto_revise=false면 표시만.
            auto_revise = safety.get("auto_revise", True) and str(safety.get("verify_accuracy", "flag")).lower() != "off"
            if auto_revise and (a.get("accuracy") in ("warn", "stale") or a.get("accuracy_issues")):
                if accuracy.revise(a, chat, cfg.get("llm", {})):
                    print(f"  · 최신성 재작성 완료: {a['keyword']}")
                    # 재작성 후 다시 점검해 상태 갱신
                    hold, summ = accuracy.check(a, chat, cfg.get("llm", {}), safety)
                    a["accuracy_summary"] = summ
                    # 재작성으로 분량 등이 바뀌었을 수 있어 품질도 재확인
                    others2 = [b["html"] for b in generated if b is not a]
                    ok2, reason2 = quality.check(a, others2, safety)
                    a["quality"] = "통과" if ok2 else "보류"
                    a["quality_reason"] = reason2
            if hold and a["quality"] == "통과":
                a["quality"] = "보류"
                a["quality_reason"] = (a.get("quality_reason") or "") + ("; " if a.get("quality_reason") else "") + "최신성 문제(" + summ + ")"
        except Exception as e:
            print(f"  · 정확도 검증/재작성 건너뜀: {e}")

    # 폐기 직전 구제(2026-09-01): '보류' 글을 버리기 전에 감점 사유를 명시한 보강 재작성 1회.
    # 실측 계기: 9/1 아침 글이 '실전신호없음' 하나로 폐기돼 그날 새 글이 0편이 됐다.
    # 서버 점검·수리(daily_check_fix)의 재작성 루틴이 평균 96점을 검증했으므로 같은 패턴을
    # 생성 단계에도 적용한다. 주제 중복(discard)은 고쳐도 또 겹치므로 구제하지 않는다.
    for a in generated:
        # 버그 수정(2026-09-02 실측): is_discard()는 '사유가 있으면 무조건 True'라
        # 보류 글 전부가 구제 대상에서 빠져 이 루프가 데드 코드였다(픽담 연속 폐기로 발견).
        # 구제 제외는 원래 의도대로 '주제 중복'만 — 중복은 다시 써도 또 겹친다.
        _rsn = a.get("quality_reason", "") or ""
        if a.get("quality") != "보류" or ("중복" in _rsn or "유사" in _rsn):
            continue
        try:
            import re as _re
            fix_prompt = (
                "아래 한국어 블로그 글 HTML을 같은 주제로 다시 쓰세요. 반드시 고칠 것:\n"
                f"- 현재 감점 사유: {a.get('quality_reason','')}\n"
                "- 자주 나는 실수·실패 시나리오·조건 분기(예: '벽이 석고보드라면 A, 콘크리트라면 B')·"
                "방법 2가지 장단 비교 중 3개 이상 포함 (겪지 않은 1인칭 경험담은 창작 금지)\n"
                "- 실측형 수치 4개 이상(규격·가격대·시간·개수). 원문에 없는 수치는 범위로\n"
                "- 분량 절대 기준: 본문 텍스트 2,200자 이상(원문이 짧아도 반드시 늘릴 것), H2 소제목 4개 이상\n"
                "- 소제목(h2/h3)·이미지·광고 자리(<div class=\"ad-slot\">)는 그대로 유지\n"
                "[출력] 순수 HTML 본문만. 코드블록 금지. <p>로 시작.\n\n[원문]\n" + __import__("integrity").split_tail(a.get("html", ""))[0])
            neo = chat(fix_prompt, cfg["llm"], max_tokens=16000, temperature=0.7)
            import integrity as _integ
            neo = _integ.rewrite_guard(a.get("html", ""), neo)   # 잘림·플레이스홀더면 None, 채택 시 원문 꼬리 복원
            if neo:
                trial = dict(a); trial["html"] = neo
                ok3, reason3 = quality.check(trial, [b["html"] for b in generated if b is not a], safety)
                if ok3:
                    a["html"] = neo
                    a["quality"], a["quality_reason"] = "통과", ""
                    print(f"  · 폐기 구제(보강 재작성 1회): {a['keyword']}")
                else:
                    print(f"  · 구제 실패(여전히 보류: {reason3}): {a['keyword']}")
        except Exception as e:
            print(f"  · 구제 재작성 건너뜀: {e}")

    # 드립(분산) 발행: 한 번에 다 올리지 않고 '랜덤 간격'으로 시간차 예약
    drip_min = float(safety.get("drip_min_hours", 0) or 0)
    drip_max = float(safety.get("drip_max_hours", 0) or 0)
    _legacy = float(safety.get("drip_hours", 0) or 0)   # 하위호환(고정 간격)
    if drip_max <= 0 and _legacy > 0:
        drip_min = drip_max = _legacy
    if drip_min <= 0:
        drip_min = drip_max
    drip_i = 0
    drip_offset = 0.0        # 누적 시간(시간 단위)
    for a in generated:      # 제휴 삽입(설정 시): 애드센스 슬롯과 겹치지 않게 각각 다른 위치에
        _apply_coupang(a, cfg)      # 쿠팡: 2번째 소제목 앞
        _apply_affiliate(a, cfg)    # 제휴 SaaS: 3번째 소제목 앞
    out = []
    for a in generated:
        if auto_publish and a["quality"] == "통과":
            # 초안 강제: 사람이 검토 후 발행(대량 자동 발행 방지)
            wp = dict(wp_cfg, status="draft") if force_draft else wp_cfg
            scheduled = False
            if not force_draft and drip_max > 0:
                from datetime import datetime as _dt, timedelta as _td
                if drip_i > 0:                      # 첫 글은 즉시, 이후는 랜덤 간격 누적
                    drip_offset += random.uniform(drip_min, drip_max)
                a["_schedule_date"] = (_dt.now() + _td(hours=drip_offset)).isoformat()
                scheduled = drip_i > 0
                drip_i += 1
            url = publish_to_wordpress(a, wp)
            if not url:
                a["status"] = "게시실패"
            elif force_draft or a.get("integrity_hold") or a.get("wp_status") == "draft":
                # 2026-12-07 코드리뷰 #8: 무결성 보류로 초안이 된 글을 '게시됨'으로 적지 않는다(색인 통지 제외)
                a["status"] = "초안저장됨"
            elif scheduled:
                a["status"] = "예약발행"
            else:
                a["status"] = "게시됨"
            a["post_url"] = url or ""
        elif auto_publish and a["quality"] == "보류":
            # 보류 사유를 두 갈래로 나눈다.
            #   discard(주제 중복) = 고쳐도 또 겹침 → 즉시 폐기, 다시 쓰지 않음
            #   retry(분량·구조·템플릿) = 고쳐서 다시 쓸 수 있음 → 재생성 대기
            # 운영 방침: 품질 게이트에 걸린 글은 사유를 불문하고 즉시 폐기한다.
            # (사유는 quality_log.json에 남겨 생성 로직을 고치는 근거로만 쓴다)
            reason = a.get("quality_reason", "")
            _log_hold(cfg, a, reason)
            a["hold_detail"] = quality.classify(reason)
            a["status"] = "폐기"
            a["discarded"] = True
            a["post_url"] = ""
            # 이미 워드프레스에 초안이 올라갔다면 휴지통으로 보낸다(복구 가능)
            if a.get("post_id") and wp_cfg.get("enabled"):
                if trash_post(wp_cfg, a["post_id"]):
                    a["trashed"] = True
                    print(f"  · 폐기 → 워드프레스 휴지통: {a['keyword']} — {reason}")
                else:
                    print(f"  · 폐기(휴지통 이동 실패, 수동 확인 필요): {a['keyword']} — {reason}")
            else:
                print(f"  · 폐기: {a['keyword']} — {reason}")
        else:
            a["status"] = "복붙대기"
            a["post_url"] = ""
        a["copy_file"] = save_copy_html(a)
        out.append(a)
    print(f"  → [{name}] 슬롯 {sum(slot_count.values())}건 · 글 {len(out)}편"
          f"(폐기 {sum(1 for a in out if a.get('status')=='폐기')}편 · "
          f"휴지통 {sum(1 for a in out if a.get('trashed'))}편)")
    return out


def _apply_coupang(a, cfg):
    """쿠팡 파트너스(API 불필요): 위젯 + 필수 고지문을 삽입.
    - 위젯은 '본문 중간'(2번째 소제목 뒤)에 넣어 전환율을 높인다(하단은 CTR 낮음).
    - 고지문은 글 첫 부분 규정 준수를 위해 위젯 바로 앞에 함께 붙인다.
    - 애드센스 슬롯([[AD]])과 위치가 겹치지 않게 독립적으로 배치된다.
    """
    c = cfg.get("coupang", {}) or {}
    if not c.get("enabled"):
        return
    widget = ""
    if c.get("widget_html"):
        widget = f'<div class="coupang-widget" style="margin:22px 0;text-align:center">{c["widget_html"]}</div>'
    notice = ""
    if c.get("disclosure", True):
        notice = ('<p class="coupang-notice" style="font-size:12px;color:#98a2b3;margin:10px 0 4px;'
                  'padding:8px 12px;background:#fafbfc;border-left:3px solid #ff5a5f">'
                  '이 포스팅은 쿠팡 파트너스 활동의 일환으로, 이에 따른 일정액의 수수료를 제공받습니다.</p>')
    block = notice + widget
    if not block:
        return
    html = a.get("html", "") or ""
    # 본문 중간(2번째 <h2> 앞) 삽입 → 없으면 하단 append
    a["html"] = _insert_mid_body(html, block, nth_h2=2)


def _insert_mid_body(html, block, nth_h2=2):
    """<h2> 기준으로 본문 중간에 block을 끼워 넣는다(실패 시 하단 append)."""
    import re as _re
    idxs = [m.start() for m in _re.finditer(r"<h2\b", html)]
    if len(idxs) >= nth_h2:
        pos = idxs[nth_h2 - 1]           # nth번째 h2 '앞'에 삽입
        return html[:pos] + block + html[pos:]
    return html + block


def _apply_affiliate(a, cfg):
    """제휴 SaaS(쿠팡 외 일반 제휴): '추천 도구' 박스 + 고지문을 본문 중간에 삽입.
    - links: [{"name","url","desc"}] 목록을 카드형 박스로 렌더.
    - 링크는 rel='sponsored nofollow'(검색엔진 정책 준수).
    - 3번째 소제목 앞에 넣어 쿠팡(2번째)·애드센스 슬롯과 위치가 겹치지 않게 한다.
    """
    c = cfg.get("affiliate", {}) or {}
    if not c.get("enabled"):
        return
    links = [l for l in (c.get("links") or []) if l.get("url") and l.get("name")]
    if not links:
        return
    title = html_mod.escape(c.get("box_title") or "이 글에서 소개한 도구")
    items = ""
    for l in links:
        name = html_mod.escape(str(l.get("name", "")))
        url = html_mod.escape(str(l.get("url", "")), quote=True)
        desc = html_mod.escape(str(l.get("desc", "")))
        items += (
            f'<li style="margin:8px 0"><a href="{url}" target="_blank" '
            f'rel="sponsored nofollow noopener" style="font-weight:700;color:#2563eb;text-decoration:none">'
            f'{name} →</a>{(" — " + desc) if desc else ""}</li>')
    notice = ""
    if c.get("disclosure", True):
        notice = ('<p style="font-size:12px;color:#98a2b3;margin:0 0 6px">'
                  '※ 이 글에는 제휴 링크가 포함되어 있으며, 링크를 통해 가입·구매 시 '
                  '일정액의 수수료를 받을 수 있습니다(구매자 추가 부담 없음).</p>')
    box = (f'<div class="affiliate-box" style="margin:22px 0;padding:16px 18px;'
           f'border:1px solid #e5e7eb;border-radius:12px;background:#fafbfc">'
           f'<div style="font-weight:800;margin-bottom:6px">{title}</div>'
           f'{notice}<ul style="margin:6px 0 0;padding-left:18px">{items}</ul></div>')
    a["html"] = _insert_mid_body(a.get("html", "") or "", box, nth_h2=3)


def _kw_set(s):
    import re as _re
    return set(w for w in _re.findall(r"[가-힣A-Za-z0-9]+", str(s or "")) if len(w) > 1)


def _relink_old_posts(new_articles, hist, wp_cfg):
    """이번에 새로 쓴 글과 '같은 주제'인 과거 발행글을 찾아, 옛 글 상단에 최신글 링크 배너를 단다."""
    olds = [h for h in hist.get("articles", []) if h.get("post_id") and h.get("url")]
    if not olds:
        return
    done = 0
    for a in new_articles:
        if not a.get("post_url") or not a.get("post_id"):
            continue
        ka = _kw_set(a.get("keyword", ""))
        if not ka:
            continue
        linked = 0
        for h in olds:
            if h.get("category") != a.get("category"):
                continue
            kb = _kw_set(h.get("keyword", ""))
            if not kb:
                continue
            sim = len(ka & kb) / len(ka | kb)
            # 주제가 겹치면 옛 글 상단에 새 글 링크를 단다.
            # 제도·정책이 바뀌면 표현이 달라져 완전 일치하지 않으므로 기준을 55%로 둔다.
            if sim >= 0.55 and h.get("post_id") != a.get("post_id"):
                if add_update_banner(wp_cfg, h["post_id"], a["post_url"], a["title"]):
                    done += 1
                    linked += 1
                    if linked >= 3:      # 한 새 글이 옛 글 3개까지 갱신 표시
                        break
    if done:
        print(f"  · 예전글 {done}건에 최신글 링크 배너 추가")


STATUS_FILE = os.path.join(DASH_DATA, "status.json")


def _save_llm_alarm(cfg, kind, msg):
    """'결제·모델 상태' 경보(2026-10-30, F 지시). 402/429(선불 소진)/404(모델) 를
    status.json 의 llm_alarm 에 기록 → 대시보드 빨간 줄. 정상이면 지운다.
    10/24~ 실패가 '파이프라인 고장'으로 오인되지 않게 외부 원인을 분리해 보여준다."""
    try:
        st = json.load(open(STATUS_FILE, encoding="utf-8"))
    except Exception:
        st = {}
    prev = st.get("llm_alarm") or {}
    if kind:
        st["llm_alarm"] = {"kind": kind, "msg": msg[:200],
                           "since": prev.get("since") if prev.get("kind") == kind else monitor.now_kst(),
                           "at": monitor.now_kst()}
        lr = dict(st.get("last_run") or {})
        lr.update({"at": monitor.now_kst(), "ok": False, "articles": 0, "published": 0, "failed": 1})
        st["last_run"] = lr
        st["updated_at"] = monitor.now_kst()
    else:
        if not prev:
            return
        st.pop("llm_alarm", None)
    try:
        os.makedirs(DASH_DATA, exist_ok=True)
        json.dump(st, open(STATUS_FILE, "w", encoding="utf-8"), ensure_ascii=False, indent=2)
    except Exception as e:
        print(f"[status] 경보 저장 실패: {e}")
    if kind and prev.get("kind") != kind:      # 상태가 바뀔 때만 1회 알림(매일 스팸 방지)
        label = {"billing": "결제·선불 크레딧 소진", "model": "모델 없음/종료", "quota": "무료 한도"}.get(kind, "LLM 오류")
        try:
            notify.send(cfg, f"💳 <b>Scripto 생성 중단 — {label}</b>\n파이프라인 정상, 외부 원인입니다.\n{msg[:200]}")
        except Exception:
            pass


USD_KRW = 1400               # 대략 환율(예상비용 표시용)
IMAGEN_USD = 0.02            # 유료 이미지 1장(Imagen Fast)


def _save_status_and_notify(cfg, all_articles, start_t, ok=True, error=""):
    """헬스체크 + 사용량/비용 집계를 status.json 에 병합 저장하고 텔레그램 알림."""
    from datetime import date
    snap = monitor.snapshot()
    # 기존 status 로드(누적 유지)
    prev = {}
    try:
        with open(STATUS_FILE, encoding="utf-8") as f:
            prev = json.load(f)
    except Exception:
        prev = {}

    # 헬스: 이전 성공시각 + 이번 성공시각 병합
    health = dict(prev.get("health", {}))
    for name, ts in snap["marks"].items():
        health[name] = {"last_ok": ts}

    # 사용량 월 누적(월 바뀌면 리셋)
    month = date.today().strftime("%Y-%m")
    usage = prev.get("usage", {})
    if usage.get("month") != month:
        usage = {"month": month, "llm_calls": 0, "image_paid": 0, "image_free": 0}
    usage["llm_calls"] += snap["llm_calls"]
    usage["image_paid"] += snap["image_paid"]
    usage["image_free"] += snap["image_free"]
    cost_krw = int(usage["image_paid"] * IMAGEN_USD * USD_KRW)   # 유료 이미지만(텍스트 비용은 AI Studio가 정답)

    # 어떤 연동이 '오늘 기대됐는데 실패'인지
    today = monitor.now_kst()[:10]
    expected = ["gemini"]
    if str(cfg.get("metrics", {}).get("provider")) == "naver":
        expected.append("naver")
    if cfg.get("wordpress", {}).get("enabled"):
        expected.append("wordpress")
    health_bad = [n for n in expected
                  if not str(health.get(n, {}).get("last_ok", "")).startswith(today)]

    published = sum(1 for a in all_articles if a.get("status") == "게시됨")
    draft = sum(1 for a in all_articles if a.get("status") == "초안저장됨")
    held = sum(1 for a in all_articles if a.get("quality") == "보류")
    stats = {
        "at": monitor.now_kst(), "ok": ok and not error,
        "articles": len(all_articles), "published": published, "draft": draft,
        "held": held, "failed": 0 if ok else 1,
        "duration_s": int(time.time() - start_t),
        "cost": {"month_krw": cost_krw, "llm_calls": usage["llm_calls"]},
        "health_bad": health_bad,
        "image_errors": IMG_ERRS[-5:],   # 이미지 실패가 조용히 사라지지 않게(2026-08-30)
    }

    status = {
        "updated_at": monitor.now_kst(),
        "last_run": stats,
        "health": health,
        # 2026-10-30: est_cost_krw=0·free_llm_daily=1000 가정 삭제(실제론 선불 결제였음 — 오해 유발)
        "usage": {**usage, "llm_today": snap["llm_calls"]},
    }
    if prev.get("llm_alarm"):
        status["llm_alarm"] = prev["llm_alarm"]
    try:
        os.makedirs(DASH_DATA, exist_ok=True)
        with open(STATUS_FILE, "w", encoding="utf-8") as f:
            json.dump(status, f, ensure_ascii=False, indent=2)
    except Exception as e:
        print(f"[status] 저장 실패: {e}")

    # 텔레그램 알림
    if error:
        notify.send(cfg, f"⛔ <b>Scripto 실행 실패</b>\n🕖 {monitor.now_kst()}\n{str(error)[:400]}")
    else:
        notify.send(cfg, notify.run_summary(cfg, stats))
    # 0편 경보(2026-09-17 신설) — 워크플로는 success인데 생산이 0인 날이 조용히
    # 지나가면 D-day 계산이 어긋난다. 요약 메시지와 별개로 눈에 띄게 한 번 더 알린다.
    if not error and not all_articles and LOW_DEMAND_SKIPS:
        notify.send(cfg, "ℹ️ <b>오늘 발행 쉼</b> — 검색량 하한을 넘는 주제가 없어 건너뜀(정상, 2026-12-13 결정)\n"
                         f"🕖 {monitor.now_kst()} · 레인: {', '.join(map(str, LOW_DEMAND_SKIPS))}")
    elif not error and not all_articles:
        notify.send(cfg, "🚨 <b>오늘 발행 0편</b>\n"
                         f"🕖 {monitor.now_kst()}\n"
                         "생성 루프가 돌았지만 글이 하나도 나오지 않았습니다. "
                         "Actions 로그의 '[오류] … 글 생성 실패(건너뜀)' 줄을 확인하세요.")
    # 무결성 보류(2026-10-12): 발행 직전 관문이 깨진 글을 초안으로 돌린 경우 — 사람이 앱에서 확인 후 공개
    _held = [a for a in (all_articles or []) if a.get("integrity_hold")]
    if _held:
        notify.send(cfg, "🧬 <b>무결성 보류 → 초안</b>\n" + "\n".join(
            f"· {a.get('title','')[:40]} — {'; '.join(a['integrity_hold'][:3])}" for a in _held))
    return status


def _refresh_old_posts(cfg, hist, wp_cfg):
    """오래된 발행글을 주기적으로 최신화(옛 정보 → 현재 기준으로 다시 씀)."""
    from datetime import datetime as _dt
    safety = cfg.get("safety", {}) or {}
    days = int(safety.get("refresh_days", 0) or 0)
    if days <= 0:
        return
    maxn = int(safety.get("refresh_max_per_run", 2) or 2)
    today = _dt.now().date()
    cands = []
    for h in hist.get("articles", []):
        if not h.get("post_id"):
            continue
        # 마지막 최신화(또는 최초 발행)로부터 days 이상 지난 글
        base = h.get("last_refreshed") or h.get("date")
        try:
            d0 = _dt.strptime(str(base)[:10], "%Y-%m-%d").date()
        except Exception:
            continue
        if (today - d0).days >= days:
            cands.append(h)
    cands = cands[:maxn]
    done = 0
    for h in cands:
        post = get_post(wp_cfg, h["post_id"])
        if not post or not post.get("html"):
            continue
        art = {"html": post["html"], "title": post.get("title", ""),
               "focus_keyword": h.get("keyword", "")}
        accuracy.check(art, chat, cfg.get("llm", {}), safety)
        if accuracy.revise(art, chat, cfg.get("llm", {})):
            if update_post_content(wp_cfg, h["post_id"], art["html"]):
                h["last_refreshed"] = today.strftime("%Y-%m-%d")
                done += 1
    if done:
        print(f"  · 오래된 글 {done}편 최신화 완료(주기 {days}일)")


def run():
    start_t = time.time()
    cfg = load_config()

    # 승인 후 수익 최적화(광고 3개 등)는 '애드센스 승인됨'일 때만 적용
    _approved = bool(cfg.get("adsense_approved"))
    _rev = cfg.get("revenue", {}) or {}
    import generator as _gen
    _gen.ADS_BOOST = _approved and bool(_rev.get("ads_boost", True))
    # v1.1 픽 라인: 이 사이트가 쿠팡 트랙이면 생성 프롬프트를 구매의도형으로 전환
    _gen.COMMERCE_MODE = (cfg.get("track") == "coupang")
    if _gen.COMMERCE_MODE:
        print("[트랙] 🛒 픽 라인(쿠팡) — 커머스 모드로 생성합니다")
    # ── 라인 격리 가드(2026-09-07 사용자 확정) ─────────────────────
    # 애드센스 라인 사이트에는 시크릿 실수·설정 잔재로도 제휴 요소가 섞이면 안 된다
    # (제휴 혼입은 심사·정책 리스크이자, 이후 지식상품화 때 '순수 애드센스 사례'라는
    # 상품 가치를 훼손). line은 data/site_categories.json(단일 소스)에 선언한다.
    try:
        _sc = json.load(open("data/site_categories.json", encoding="utf-8"))
        if _sc.get("line", "adsense") == "adsense" and cfg.get("track") != "coupang":
            for _k in ("coupang", "affiliate"):
                if (cfg.get(_k) or {}).get("enabled"):
                    cfg[_k]["enabled"] = False
                    print(f"[격리] 애드센스 라인 — {_k} 삽입이 켜져 있어 강제 차단했습니다")
    except Exception:
        pass

    # 일시정지: 매일 자동 생성을 꺼둔 상태면 아무것도 하지 않고 종료(초안 안 쌓임, API 호출 0)
    if cfg.get("paused"):
        print("⏸️ 자동 생성 일시정지 상태 — 오늘 생성을 건너뜁니다.")
        try:
            notify.send(cfg, "⏸️ Scripto 일시정지 상태 — 오늘 자동 생성을 건너뛰었습니다.")
        except Exception:
            pass
        return

    wp_cfg = cfg.get("wordpress", {})
    auto_publish = wp_cfg.get("enabled", False)
    cats = get_categories(cfg)

    print(f"=== {datetime.now():%Y-%m-%d %H:%M} 수익형 글 생성 시작 · 카테고리 {len(cats)}개 ===")

    # --- LLM 사전 점검: 키/모델이 유효한지 먼저 확인(문제 시 명확히 실패) ---
    lcfg = cfg.get("llm", {})
    if not lcfg.get("api_key") or "여기에" in str(lcfg.get("api_key")):
        raise SystemExit("[치명적] LLM api_key 가 비어 있습니다. GitHub 시크릿 LLM_API_KEY 를 확인하세요.")
    try:
        t = chat("한 단어로 'OK' 만 답하세요.", lcfg, max_tokens=8, temperature=0)
        print(f"[preflight] LLM OK (provider={lcfg.get('provider')}, model={lcfg.get('model')}) → {str(t)[:30]!r}")
    except Exception as e:
        print("=" * 64)
        print("[치명적] LLM 호출 실패 — 키 또는 모델명을 확인하세요.")
        print(f"  provider={lcfg.get('provider')}  model={lcfg.get('model')}")
        print(f"  오류: {e}")
        kind = classify_error(e)
        print(f"  분류: {kind} — " + {
            "billing": "결제·선불 크레딧 문제. 코드·모델 문제 아님 → AI Studio 결제 또는 무료 키 교체",
            "model": "모델명이 없거나 종료됨 → LLM_MODEL 시크릿을 비우면 현행 기본값 사용",
            "quota": "무료 일일 한도 → 내일 자동 복구",
        }.get(kind, "LLM_API_KEY 가 올바른 Gemini API 키인지 확인"))
        print("=" * 64)
        _save_llm_alarm(cfg, kind, str(e))
        raise SystemExit(1)
    _save_llm_alarm(cfg, None, "")

    hist = load_history()

    # 성과·수익 실측 연동(선택) → insights.json 저장 + 잘 되는 주제를 다음 주제 선정에 반영
    try:
        ins = insights.collect(cfg)
        if ins:
            os.makedirs(DASH_DATA, exist_ok=True)
            with open(os.path.join(DASH_DATA, "insights.json"), "w", encoding="utf-8") as f:
                json.dump(ins, f, ensure_ascii=False, indent=2)
            cfg["_insight_hints"] = insights.winner_topics(ins)
            if cfg["_insight_hints"]:
                print(f"[insights] 성과 피드백 반영: {cfg['_insight_hints'][:5]}")
    except Exception as e:
        print(f"[insights] 건너뜀: {e}")

    # 이미지 비용 상한: 실행 1회당 최대 개수(카테고리 합산)
    img_budget = {"used": 0, "max": int(cfg.get("images", {}).get("max_per_run", 10 ** 9))}

    # 승인→수익 램프: 단계에 맞춰 광고·발행량·깊이를 config에 덮어쓴다
    ramp.apply_to_config(cfg)
    _bias = cfg.get("_ramp_intent_bias", "auto")

    # 주제 전환 완충 — 새 주제가 하루아침에 물량을 차지하지 못하게 한다
    cats, _tnotes = _theme_guard(cats, hist, cfg.get("_ramp_topic_width"))
    for _tn in _tnotes:
        print(f"[주제 완충] {_tn}")
    try:  # 전략 탭이 전환 진행률을 보여줄 수 있게 남긴다
        _shift = {"at": datetime.now().isoformat(timespec="seconds"),
                  "notes": _tnotes,
                  "maturity": [{"category": c["name"],
                                "published": sum(1 for a in hist["articles"] if a.get("category") == c["name"]),
                                "daily_cap": c.get("_daily_cap")} for c in cats]}
        os.makedirs(DASH_DATA, exist_ok=True)
        with open(os.path.join(DASH_DATA, "theme_shift.json"), "w", encoding="utf-8") as f:
            json.dump(_shift, f, ensure_ascii=False, indent=2)
    except Exception as e:
        print(f"[주제 완충] 상태 기록 건너뜀: {e}")

    # 오늘의 의도 배분(strategy.json 기반). 수익형/누적형을 요일별로 다르게 쓴다.
    _plan = strategy.load_plan()
    _todo = strategy.today_intents(_plan)
    # 램프 단계가 의도를 강제하면(승인 준비·전환 초기) 그쪽을 우선한다
    _ppd = int(cfg.get("_ramp_posts_per_day", 5))
    if _bias == "evergreen":
        _todo = {"revenue": 0, "evergreen": _ppd}
    elif _bias == "revenue":
        _todo = {"revenue": max(1, _ppd - 1), "evergreen": 1}
    elif _bias == "balanced":
        _todo = {"revenue": _ppd // 2, "evergreen": _ppd - _ppd // 2}
    _order = (["revenue"] * _todo.get("revenue", 0)) + (["evergreen"] * _todo.get("evergreen", 0))
    random.shuffle(_order)                      # 같은 의도가 몰려 보이지 않게 섞는다
    cfg["_intent_queue"] = _order
    print(f"[전략] 오늘 계획 — 수익형 {_todo.get('revenue',0)}편 · 누적형 {_todo.get('evergreen',0)}편"
          f" (기준 {_plan.get('data_status')})")
    if _plan.get("winners"):
        cfg["_insight_hints"] = _plan["winners"]

    all_articles = []
    for cat in cats:
        if not cat["name"]:
            continue
        if not _category_active_today(cat):
            print(f"[건너뜀] '{cat['name']}' — 오늘은 격일 휴무일(active_days={cat.get('active_days')})")
            continue
        q = cfg.get("_intent_queue") or []
        cfg["_today_intent"] = q.pop(0) if q else "evergreen"
        print(f"  · 의도: {'수익형' if cfg['_today_intent']=='revenue' else '누적형'}")
        try:
            all_articles += _run_category(cfg, cat, hist, auto_publish, img_budget)
        except Exception as e:
            import traceback
            print(f"[오류] '{cat['name']}' 카테고리 생성 실패(건너뜀): {e}")
            traceback.print_exc()

    # 예전글 → 최신글 링크: 이번에 발행한 글이 과거 글을 대체하면 옛 글 상단에 배너 추가
    if cfg.get("safety", {}).get("relink_old") and auto_publish:
        _relink_old_posts(all_articles, hist, wp_cfg)

    # 오래된 글 정기 리프레시(주기 설정 시): 옛 정보를 현재 기준으로 다시 씀
    if auto_publish:
        try:
            _refresh_old_posts(cfg, hist, wp_cfg)
        except Exception as e:
            print(f"  · 글 리프레시 건너뜀: {e}")

    today = datetime.now().strftime("%Y-%m-%d")
    for a in all_articles:
        # latest.json에도 date를 남긴다 — 없으면 앱 보관함(archiveBefore)이
        # ""<=기준일 비교로 새 글까지 전부 숨겼다(2026-09-08 글 탭 공백 실측).
        a.setdefault("date", today)
        hist["articles"].append({
            "title": a["title"], "slug": a.get("slug", ""), "url": a.get("post_url", ""),
            "post_id": a.get("post_id"), "status": a.get("status", ""),
            "kind": a["kind"], "keyword": a["keyword"], "category": a.get("category", ""),
            "intent": a.get("intent") or strategy.classify_intent(f"{a.get('title','')} {a.get('keyword','')}"),
            "date": today, "series_id": a.get("series_id", ""),
        })
    save_history(hist)
    log_rows(all_articles, cfg.get("sheets"))
    try:
        supabase_client.sync_backlog(cfg, all_articles, source="daily_run")
    except Exception as e:
        print(f"[supabase] 동기화 건너뜀: {e}")

    # 네이버·빙에 새 글 즉시 등록(IndexNow). 실제 '게시됨'(공개) 글만, 키가 있을 때만.
    inkey = wp_cfg.get("indexnow_key")
    if inkey:
        pub_urls = [a.get("post_url") for a in all_articles
                    if a.get("post_url") and a.get("status") == "게시됨"]
        if pub_urls:
            submit_indexnow(pub_urls, inkey, wp_cfg.get("site_url", ""),
                            key_location=wp_cfg.get("indexnow_key_location"))
        else:
            print("  · IndexNow: 공개 게시된 글이 없어 건너뜀(초안은 색인 대상 아님)")

    # 카테고리별 집계
    from collections import Counter
    per_cat = Counter(a.get("category", "") for a in all_articles)

    os.makedirs(DASH_DATA, exist_ok=True)
    payload = {
        "generated_at": datetime.now().isoformat(timespec="seconds"),
        "categories": [c["name"] for c in cats],
        "auto_publish": auto_publish,
        "per_category": dict(per_cat),
        "total_all": len(hist["articles"]),
        "articles": all_articles,
    }
    for p in (os.path.join(DASH_DATA, f"{today}.json"), os.path.join(DASH_DATA, "latest.json")):
        with open(p, "w", encoding="utf-8") as f:
            json.dump(payload, f, ensure_ascii=False, indent=2)

    n_series = len({a.get("series_id") for a in all_articles if a.get("series_id")})
    print(f"\n=== 완료: 카테고리 {len(cats)}개 · 실제 글 {len(all_articles)}편"
          f"(시리즈 {n_series}개) · 전체 누적 {len(hist['articles'])}편 ===")

    # 운영 안전망: 헬스체크·비용 저장 + 텔레그램 알림
    _save_status_and_notify(cfg, all_articles, start_t, ok=True)


if __name__ == "__main__":
    _start = time.time()
    try:
        run()
    except SystemExit:
        raise
    except Exception as e:
        # 예기치 못한 실패도 텔레그램으로 알림
        import traceback
        traceback.print_exc()
        try:
            _save_status_and_notify(load_config(), [], _start, ok=False, error=str(e))
        except Exception:
            pass
        raise
