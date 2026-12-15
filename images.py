"""
images.py - 글에 들어갈 이미지를 '자동 생성'.

제공자(config.images.provider):
  - "free"     : (권장·무료) 무료 스톡 사진 시도 → 실패 시 코드 썸네일. 비용 0.
  - "stock"    : 무료 스톡 사진만(Pexels/Unsplash). 키 필요(무료 발급).
  - "thumbnail": 코드로 제목 썸네일 생성만. 키 불필요, 항상 성공, 완전 무료.
  - "openai"   : OpenAI 이미지(gpt-image-1). OPENAI 키 필요(유료).
  - "gemini"   : Google Imagen. Gemini 키(이미지 모델 권한) 필요(유료).
  - "none"     : 생성 안 함 → generator가 자리 표시(placeholder)로 대체.

생성된 PNG는 out_dir에 저장하고, 상황에 맞게:
  - WordPress 게시 시: 미디어로 업로드해 URL 사용(publisher.upload_media)
  - 그 외: base64 data URI로 본문에 인라인 삽입(복붙/미리보기에서 바로 보임)
실패해도 파이프라인이 멈추지 않도록 항상 안전하게 None을 반환한다.
"""

import os
import re
import time
import base64


# ── 스타일 프리셋 4종 (2026-09-04 품질 개편) ─────────────────────────
# 옛 방식(모든 이미지 = 납작한 도해 1종)이 저퀄 원인. 글 내용에 맞는 스타일을
# LLM([[IMG:스타일|묘사]] 마커) 또는 휴리스틱으로 고르고, 스타일별 고품질 프롬프트를 쓴다.
# 텍스트 정책(v4, 2026-12-15): 그림 안 글자 전면 금지 + 생성 후 자동 검수(_check_text)로 글자가 보이면 재생성.
STYLE_PRESETS = {
    "photo": (   # 실사 사진 — 생활 장면·공간·작업 모습
        "Ultra-realistic editorial photograph for a Korean lifestyle blog. "
        "Full-frame camera look, 50mm lens at f/2.8, soft natural window light, "
        "shallow depth of field, true-to-life colors and material textures, and the small "
        "imperfections of a real, lived-in ordinary Korean home so it reads as a genuine photo. "
        "People may appear with clearly visible, natural faces and honest expressions; "
        "hands and skin must look anatomically correct. "
        "No watermark, no brand logos."),
    "object": (  # 정물/제품 — 특정 도구·재료·제품 클로즈업
        "Minimal studio still-life photograph: one hero object centered on a clean neutral "
        "backdrop with a soft gradient, professional softbox lighting, crisp focus, fine detail, "
        "a gentle grounded shadow — premium magazine product-page quality. "
        "No watermark, no brand logos."),
    "diagram": ( # 도해 — 구조·과정·원리·비교
        "Premium isometric 3D illustration that explains the concept at a glance with icons and "
        "arrows only (no labels or words): rounded friendly shapes, a cohesive 3-color palette, soft shadows, clear visual "
        "hierarchy and generous white space — modern tech-blog quality, not a flat clipart. "
        "No watermark, no brand logos."),
    "illust": (  # 일러스트 — 감성·비유·주의 환기
        "Warm editorial illustration in a hand-drawn style with subtle paper grain, muted cozy "
        "color palette, charming friendly mood like a Korean lifestyle magazine spot illustration, "
        "thoughtful composition with breathing room. "
        "No watermark, no brand logos."),
}
_STYLE_ALIASES = {
    "photo": "photo", "실사": "photo", "사진": "photo",
    "object": "object", "정물": "object", "제품": "object",
    "diagram": "diagram", "도해": "diagram", "인포": "diagram",
    "illust": "illust", "일러스트": "illust", "카툰": "illust", "cartoon": "illust",
}


def parse_marker(desc):
    """'스타일|묘사' 형식이면 (style, 묘사), 아니면 (None, 원문)."""
    d = str(desc or "").strip()
    if "|" in d:
        tag, rest = d.split("|", 1)
        s = _STYLE_ALIASES.get(tag.strip().lower())
        if s:
            return s, rest.strip()
    return None, d


def pick_style(desc, category=""):
    """마커가 없을 때의 휴리스틱 — 설명 텍스트로 어울리는 스타일 추정."""
    t = f"{category} {desc}"
    if any(k in t for k in ("구조", "원리", "단계", "과정", "순서", "비교", "흐름", "배치도")):
        return "diagram"
    if any(k in t for k in ("도구", "제품", "재료", "기기", "공구", "클로즈업", "부품")):
        return "object"
    if any(k in t for k in ("느낌", "분위기", "비유", "캐릭터", "주의", "경고")):
        return "illust"
    return "photo"   # 기본은 실사 — 블로그 체감 퀄리티가 가장 높다


def build_prompt(desc, category, style=None):
    """스타일 프리셋 + 구체 묘사 결합. (구 config.images.style 문자열은 폐기 — 저퀄 원인)
    2026-09-05 강화: '글과 무관한 이미지' 재발 방지 — 묘사를 문자 그대로, 소재 중심으로 그리게 강제."""
    key = style if style in STYLE_PRESETS else pick_style(desc, category)
    subject = (f"Depict this exact subject, literally and specifically: {desc}. "
               "The described subject must be the unmistakable focus of the frame. "
               "Do NOT add unrelated scenery, random people, or generic stock-photo filler; "
               "every element in the image must clearly belong to this subject and to the article's topic. "
               f"Context: an image for a Korean blog post about {category or 'daily life and home'}. "
               # 텍스트 정책(2026-09-05 v2): 짧은 한글 라벨은 허용하되, 생성 후 자동 검수로 깨짐을 잡는다
               # 텍스트 정책 v3(2026-09-16): 생성 후 비전 검수가 깨진 글자를 걸러 '대체'하므로
               # 버튼 이름 수준의 짧은 한글 라벨은 허용한다(폰 화면 그림에 필요).
               # 텍스트 정책 v4(2026-12-15 대표 지시: 그림 품질): 무료 FLUX·유료 모두 한글을 자주 깨뜨려
               # 발행본 55장 중 14장이 깨진 글자였다 → 그림 안 글자는 전면 금지(설명은 본문·캡션이 맡는다).
               "TEXT POLICY: render absolutely NO written characters of any kind — no text, letters, "
               "numbers, labels, captions, logos, signs or UI words. Phone screens show only simple "
               "blank colored shapes and plain icons.")
    return f"{STYLE_PRESETS[key]} {subject}"


# 검수 실패 시 재생성에 덧붙이는 무텍스트 강제문
# 두 번째 대체 시도: 글자를 빼는 것을 넘어 구도 자체를 바꿔 '다른 이미지'를 만든다
REFRAME_RETRY = (" Also change the composition entirely: a different camera angle, distance, "
                 "and arrangement of the same subject, so this reads as a completely different photo.")

NO_TEXT_RETRY = (" STRICT OVERRIDE: render absolutely NO written characters of any kind — "
                 "no text, letters, numbers, labels, signs, or handwriting; use blank surfaces instead.")


def _check_text(img_bytes, cfg):
    """자동 확대검수 — 생성 이미지 속 글자를 비전 모델이 읽고 깨짐 판정.
    반환: 'none'(글자 없음)/'ok'(정상)/'broken'(깨짐). 검사 자체가 실패하면 None(통과 처리)."""
    try:
        import base64 as _b64
        import requests as _rq
        url = ("https://generativelanguage.googleapis.com/v1beta/models/"
               "gemini-3.8-flash:generateContent")
        body = {"contents": [{"parts": [
            {"inline_data": {"mime_type": "image/png",
                             "data": _b64.b64encode(img_bytes).decode()}},
            {"text": "이미지 안의 글자를 검수한다. 한글·영문·숫자가 왜곡·오탈자·비문·"
                     "존재하지 않는 글자꼴로 깨져 보이면 broken=true. 읽은 글자는 30자 이내로만 요약. "
                     '다른 말 없이 JSON만: {"has_text":true,"broken":false,"read":"30자 이내"}'}]}],
            # 2026-09-17 실측: 응답에서 JSON을 못 찾아 매번 '검수 실패(통과 처리)'로
            # 흘렀다 — 즉 글자 검수가 사실상 꺼져 있었다. 응답 형식을 JSON으로 강제한다.
            "generationConfig": {"maxOutputTokens": 400, "temperature": 0,
                                 "responseMimeType": "application/json"}}
        r = _rq.post(url, json=body, timeout=60,
                     headers={"x-goog-api-key": cfg.get("api_key", ""),
                              "Content-Type": "application/json"})
        t = r.json()["candidates"][0]["content"]["parts"][0]["text"]
        import json as _js
        import re as _re
        t = (t or "").strip()
        m = _re.search(r"\{.*\}", t, _re.S)      # 서문·```json 펜스가 앞뒤에 붙어 와도 본문만
        if m:
            try:
                j = _js.loads(m.group(0))
                if not j.get("has_text"):
                    return "none"
                return "broken" if j.get("broken") else "ok"
            except Exception:
                pass
        # JSON이 잘렸거나 깨진 경우의 관대한 해석(2026-09-17 실측: read 필드가 길어
        # 토큰 상한에서 잘리면 닫는 중괄호가 없어 전체가 '통과 처리'로 흘렀다)
        ht = _re.search(r'"has_text"\s*:\s*(true|false)', t)
        bk = _re.search(r'"broken"\s*:\s*(true|false)', t)
        if ht and ht.group(1) == "false":
            return "none"
        if bk:
            return "broken" if bk.group(1) == "true" else "ok"
        print(f"[images] ⚠️ 검수 응답 해석 불가(통과 처리): {t[:120]!r}")
        return None
    except Exception as e:
        print(f"[images] 글자 검수 실패(통과 처리): {type(e).__name__}: {e}")
        return None


def _cf_has_text(img_bytes, cfg):
    """무료 글자 검수(2026-12-15): Cloudflare Workers AI 비전 모델(LLaVA, 무료 뉴런 한도 안).
    반환 True(글자 있음)/False(없음)/None(검사 불가 → 다음 방법으로)."""
    if not _cf_ready(cfg):
        return None
    try:
        import requests as _rq
        acc = cfg.get("cf_account_id") or os.getenv("CF_ACCOUNT_ID")
        tok = cfg.get("cf_api_token") or os.getenv("CF_API_TOKEN")
        model = os.getenv("CF_VISION_MODEL") or "@cf/llava-hf/llava-1.5-7b-hf"
        r = _rq.post(f"https://api.cloudflare.com/client/v4/accounts/{acc}/ai/run/{model}",
                     headers={"Authorization": f"Bearer {tok}"},
                     json={"image": list(img_bytes), "max_tokens": 8,
                           "prompt": "Does this image contain any written letters, words, numbers or "
                                     "characters (any language), including on screens or signs? "
                                     "Answer with exactly one word: yes or no."}, timeout=90)
        if r.status_code != 200:
            print(f"[images] 무료 글자 검수 HTTP {r.status_code}")
            return None
        ans = str(((r.json() or {}).get("result") or {}).get("description", "")).strip().lower()
        if ans.startswith("yes"):
            return True
        if ans.startswith("no"):
            return False
        print(f"[images] 무료 글자 검수 응답 해석 불가: {ans[:40]!r}")
    except Exception as e:
        print(f"[images] 무료 글자 검수 실패: {type(e).__name__}: {str(e)[:80]}")
    return None


def _ocr_has_text(img_bytes):
    """보조 검수: tesseract 한국어 모델이 있을 때만. 신뢰도 70 이상 2글자+ 단어가 2개 이상이면 글자 있음."""
    import shutil, subprocess, tempfile
    if not shutil.which("tesseract"):
        return None
    try:
        langs = subprocess.run(["tesseract", "--list-langs"], capture_output=True, text=True).stdout
        if "kor" not in langs:
            return None
        with tempfile.NamedTemporaryFile(suffix=".png") as f:
            f.write(img_bytes); f.flush()
            out = subprocess.run(["tesseract", f.name, "-", "-l", "kor+eng", "--psm", "11", "tsv"],
                                 capture_output=True, text=True, timeout=60).stdout
        n = 0
        for line in out.splitlines()[1:]:
            c = line.split("\t")
            if len(c) == 12 and c[11].strip():
                try:
                    conf = float(c[10])
                except ValueError:
                    continue
                if conf >= 70 and len(re.sub(r"[^0-9A-Za-z가-힣]", "", c[11])) >= 2:
                    n += 1
        return n >= 2
    except Exception as e:
        print(f"[images] OCR 검수 실패: {str(e)[:80]}")
        return None


def text_verdict(img_bytes, cfg):
    """'clean'(글자 없음) / 'text'(글자 있음) / None(검사 수단 없음). 유료 허용 시 Gemini 우선."""
    if os.getenv("IMAGE_ALLOW_PAID") == "1" and cfg.get("api_key"):
        v = _check_text(img_bytes, cfg)
        if v is not None:
            return "clean" if v == "none" else "text"
    for fn in (lambda: _cf_has_text(img_bytes, cfg), lambda: _ocr_has_text(img_bytes)):
        v = fn()
        if v is not None:
            return "text" if v else "clean"
    return None


def generate_image(desc, cfg_images, out_dir, idx=0, category=""):
    """desc(한국어 설명)로 이미지 1장 생성 → 저장 경로 반환(실패 시 None)."""
    cfg_images = cfg_images or {}
    provider = cfg_images.get("provider", "none")
    if provider in ("none", None, ""):
        return None
    size = cfg_images.get("size", "1024x1024")

    # 스타일 결정: [[IMG:스타일|묘사]] 마커 우선, 없으면 휴리스틱
    style, desc = parse_marker(desc)
    if not style:
        style = pick_style(desc, category)
    globals()["LAST_STYLE"] = style
    globals()["LAST_DESC"] = desc

    data = None
    global LAST_KIND
    LAST_KIND = "photo"
    if provider == "free":
        # 무료 우선(2026-11-10, 사용자 지시: 펙셀 제외·최대한 무료):
        # ①Cloudflare FLUX(무료 일 10,000 뉴런) ②Pollinations(키 없음, IMAGE_FREE_POLLINATIONS=1일 때만)
        # ③코드 썸네일(대표 1장) ④Gemini 이미지(IMAGE_ALLOW_PAID=1일 때만 — 유료 키 과금).
        if _cf_ready(cfg_images):
            data = _cloudflare(build_prompt(_en_scene(desc), category, style), cfg_images, size)
            if data: LAST_KIND = "ai"
        if not data and os.getenv("IMAGE_FREE_POLLINATIONS") == "1":
            data = _pollinations(build_prompt(_en_scene(desc), category, style), size)
            if data: LAST_KIND = "ai"
        if not data and idx <= 1 and THUMB_TITLE:
            # 글자 썸네일은 대표 1장만, 글 제목으로만(2026-12-15: 묘사문이 찍힌 카드 2장 발견 → 제목 없으면 만들지 않음)
            data = _thumbnail(THUMB_TITLE, category, size)
        if not data and _image_paid_ok(cfg_images):
            data = _gemini(build_prompt(desc, category, style), cfg_images)
            if data: LAST_KIND = "ai"
            elif "429" in str(globals().get("LAST_ERR", "")) or "403" in str(globals().get("LAST_ERR", "")):
                _GEMINI_OFF[0] = True
                print("[images] Gemini 이미지 한도/권한 문제 → 이번 실행은 Gemini 건너뜀")
    elif provider in ("stock", "pexels", "unsplash"):
        data = _stock(desc, category, cfg_images, size)
    elif provider in ("thumbnail", "thumb", "code"):
        data = _thumbnail(desc, category, size)
    elif provider == "openai":
        data = _openai(build_prompt(desc, category, style), cfg_images, size)
    elif provider in ("gemini", "imagen", "google"):
        data = _gemini(build_prompt(desc, category, style), cfg_images)
        if data: LAST_KIND = "ai"
    # 자동 확대검수(2026-09-16 개편): 글자가 멀쩡하면 그대로 쓰고, 깨졌으면 '대체'한다.
    # 종전 버그 — 재생성 결과를 다시 검수하지 않았고, 재생성이 실패하면 깨진 이미지를
    # 그대로 발행했다. 이제 통과할 때까지 교체하고, 끝내 안 되면 그 이미지는 버린다.
    # 자동 글자 검수 v4(2026-12-15): 무료 경로에도 적용(종전엔 유료일 때만 돌아 깨진 글자가 그대로 발행됐다).
    # 글자가 보이면 무텍스트·구도 변경으로 최대 2회 재생성, 끝내 남으면 그 그림은 버린다(본문은 그림 없이 발행).
    if data and LAST_KIND == "ai":
        v = text_verdict(data, cfg_images)
        tries = 0
        while v == "text" and tries < 2:
            tries += 1
            extra = NO_TEXT_RETRY if tries == 1 else (NO_TEXT_RETRY + REFRAME_RETRY)
            print(f"[images] 🔍 그림 속 글자 감지 → 재생성 {tries}/2")
            d2 = None
            if _cf_ready(cfg_images):
                d2 = _cloudflare(build_prompt(_en_scene(desc), category, style) + extra, cfg_images, size)
            if not d2 and _image_paid_ok(cfg_images):
                d2 = _gemini(build_prompt(desc, category, style) + extra, cfg_images)
            if not d2:
                break
            data, v = d2, text_verdict(d2, cfg_images)
        if v == "text":
            print("[images] ⚠️ 재생성에도 글자 남음 → 이 그림은 쓰지 않음")
            globals()["LAST_ERR"] = "그림 속 글자 반복 — 그림 생략"
            data = _thumbnail(THUMB_TITLE, category, size) if (idx <= 1 and THUMB_TITLE) else None
            if data:
                LAST_KIND = "photo"
        elif v is None:
            print("[images] ⚠️ 글자 검수 수단 없음(무검수 통과)")

    if not data:
        globals()["LAST_ERR"] = globals().get("LAST_ERR") or f"provider '{provider}' 결과 없음(스톡 키·Pillow 확인)"
        return None

    # 사용량/비용 집계(유료 provider만 비용 발생)
    try:
        import monitor
        monitor.bump_image(paid=provider in ("openai", "gemini", "imagen", "google"))
    except Exception:
        pass

    os.makedirs(out_dir, exist_ok=True)
    path = os.path.join(out_dir, f"img_{int(time.time()*1000)}_{idx}.png")
    with open(path, "wb") as f:
        f.write(data)
    return path


# ── 무료 스톡 사진 (Pexels / Unsplash) ─────────────────────────────
_STOCK_KW = {
    "금융": "finance money savings", "재테크": "finance investment savings",
    "건강": "health wellness lifestyle", "생활": "daily life home",
    "경제": "economy business chart", "IT": "technology laptop office",
    "부동산": "real estate house", "대출": "money loan finance",
    "보험": "insurance protection", "투자": "investment stock market",
    "다이어트": "diet healthy food", "여행": "travel trip",
    "인테리어": "home interior renovation", "수리": "home repair tools",
    "시공": "home improvement work", "집": "house interior",
    "요리": "cooking kitchen", "육아": "parenting baby", "반려": "pet dog cat",
}


def _stock_query(desc, category):
    """한국어 desc/카테고리 → 스톡 검색용 영어 키워드.
    매칭이 없으면 None — 주제와 무관한 사진(옛 'business abstract')은 심사관에게
    '내용과 이미지 불일치' 신호라, 차라리 중립 썸네일로 폴백한다(2026-09-01)."""
    text = f"{category} {desc}"
    for k, v in _STOCK_KW.items():
        if k in text:
            return v
    return None


def _http_get(url, headers=None, params=None, timeout=15):
    import requests
    return requests.get(url, headers=headers or {}, params=params or {}, timeout=timeout)


def _stock(desc, category, cfg, size):
    """무료 스톡 사진 1장의 바이트를 반환(실패 시 None)."""
    query = _stock_query(desc, category)
    if not query:          # 주제 매칭 실패 → 무관한 사진 대신 썸네일 폴백에 맡긴다
        return None
    pexels = cfg.get("pexels_key") or os.getenv("PEXELS_API_KEY")
    unsplash = cfg.get("unsplash_key") or os.getenv("UNSPLASH_ACCESS_KEY")
    try:
        if pexels:
            r = _http_get("https://api.pexels.com/v1/search",
                          headers={"Authorization": pexels},
                          params={"query": query, "per_page": 1, "orientation": "landscape"})
            if r.status_code == 200:
                photos = r.json().get("photos", [])
                if photos:
                    src = photos[0]["src"].get("large") or photos[0]["src"].get("original")
                    img = _http_get(src)
                    if img.status_code == 200:
                        print(f"[images] 무료 스톡(Pexels) 사용: {query}")
                        return img.content
            else:
                print(f"[images] Pexels 응답 {r.status_code}")
        if unsplash:
            r = _http_get("https://api.unsplash.com/search/photos",
                          headers={"Authorization": f"Client-ID {unsplash}"},
                          params={"query": query, "per_page": 1, "orientation": "landscape"})
            if r.status_code == 200:
                res = r.json().get("results", [])
                if res:
                    src = res[0]["urls"].get("regular")
                    img = _http_get(src)
                    if img.status_code == 200:
                        print(f"[images] 무료 스톡(Unsplash) 사용: {query}")
                        return img.content
    except Exception as e:
        print(f"[images] 스톡 사진 실패(무시): {e}")
    return None


# ── 코드 썸네일 (Pillow, 완전 무료·키 불필요) ────────────────────────
_CAT_COLOR = {
    "금융": (124, 92, 255), "재테크": (124, 92, 255),
    "건강": (46, 179, 127), "생활": (46, 179, 127),
    "경제": (255, 138, 76), "IT": (74, 144, 226),
}


def _find_kr_font():
    """시스템에서 한글 지원 폰트 경로를 찾는다(없으면 None)."""
    candidates = [
        "/usr/share/fonts/opentype/noto/NotoSansCJK-Bold.ttc",
        "/usr/share/fonts/opentype/noto/NotoSansCJK-Regular.ttc",
        "/usr/share/fonts/truetype/nanum/NanumGothicBold.ttf",
        "/usr/share/fonts/truetype/nanum/NanumGothic.ttf",
        "/Library/Fonts/AppleSDGothicNeo.ttc",
        "/System/Library/Fonts/AppleSDGothicNeo.ttc",
        "C:\\Windows\\Fonts\\malgunbd.ttf",
    ]
    for p in candidates:
        if os.path.exists(p):
            return p
    return None


def _short_title(desc):
    t = re.sub(r"\s+", " ", str(desc or "")).strip()
    t = re.sub(r"[\"'“”‘’]", "", t)
    return t[:40] if len(t) > 40 else t


def _thumbnail(desc, category, size):
    """제목을 얹은 브랜드 썸네일 이미지 바이트 생성(완전 무료)."""
    try:
        from PIL import Image, ImageDraw, ImageFont
    except Exception as e:
        print(f"[images] Pillow 없음(썸네일 건너뜀): {e}")
        return None
    try:
        w, h = (int(x) for x in str(size).lower().split("x"))
    except Exception:
        w, h = 1024, 1024
    base = next((c for k, c in _CAT_COLOR.items() if k in f"{category}"), (124, 92, 255))
    # 세로 그라데이션 배경
    img = Image.new("RGB", (w, h), base)
    top = tuple(min(255, int(v * 0.55)) for v in base)   # 위는 진하게
    for y in range(h):
        t = y / max(1, h - 1)
        row = tuple(int(top[i] + (base[i] - top[i]) * t) for i in range(3))
        for x in range(0, w, w):  # 한 줄씩
            pass
        img.paste(Image.new("RGB", (w, 1), row), (0, y))
    draw = ImageDraw.Draw(img)

    font_path = _find_kr_font()
    title = _short_title(desc)
    if font_path:
        # 제목 폰트 크기: 이미지 폭에 맞춰 조정
        fsize = max(28, int(w / 12))
        try:
            font = ImageFont.truetype(font_path, fsize)
            small = ImageFont.truetype(font_path, max(16, int(w / 34)))
        except Exception:
            font = ImageFont.load_default(); small = font
        # 제목 줄바꿈(폭 기준)
        lines, cur = [], ""
        for ch in title:
            test = cur + ch
            if draw.textlength(test, font=font) > w * 0.82 and cur:
                lines.append(cur); cur = ch
            else:
                cur = test
        if cur:
            lines.append(cur)
        lines = lines[:4]
        line_h = fsize + int(fsize * 0.35)
        total_h = line_h * len(lines)
        y = (h - total_h) // 2
        for ln in lines:
            tw = draw.textlength(ln, font=font)
            x = (w - tw) // 2
            draw.text((x + 2, y + 2), ln, font=font, fill=(0, 0, 0))       # 그림자
            draw.text((x, y), ln, font=font, fill=(255, 255, 255))
            y += line_h
        # 상단 카테고리 태그
        tag = f"{category}".strip() or "원더랜드"
        draw.text((int(w * 0.06), int(h * 0.06)), tag, font=small, fill=(255, 255, 255))
        # 하단 브랜드
        draw.text((int(w * 0.06), int(h * 0.90)), "원더랜드", font=small, fill=(255, 255, 255))   # 2026-12-15: 도구 이름(Scripto) 대신 사이트 이름
    else:
        print("[images] 한글 폰트 없음 → 글자 없는 배경 썸네일 생성")

    import io
    buf = io.BytesIO()
    img.save(buf, format="PNG")
    print(f"[images] 코드 썸네일 생성: {title[:20]}")
    return buf.getvalue()


def to_data_uri(path):
    with open(path, "rb") as f:
        return "data:image/png;base64," + base64.b64encode(f.read()).decode()


LAST_KIND = "photo"   # generate_image가 갱신: "ai"(생성) / "photo"(스톡·썸네일)
LAST_STYLE = "photo"  # generate_image가 갱신: photo/object/diagram/illust
LAST_DESC = ""        # 마커 태그를 뗀 순수 묘사(alt/캡션용)
LAST_ERR = ""         # 마지막 실패 사유(관측용) — status.json에 실린다


def _mask_secret(text):
    """예외 문구에 섞인 키·쿼리 문자열을 가린다(공개 레포 status.json 보호, 2026-12-07)."""
    import re as _re
    text = _re.sub(r"([?&](key|token|api_key|access_token)=)[^&\s'\"]+", r"\1***", text)
    return _re.sub(r"AIza[0-9A-Za-z_\-]{20,}", "AIza***", text)

def figure_html(src, alt, note=None):
    a = (alt or "").replace('"', "'")
    return (f'<figure style="margin:22px 0;text-align:center">'
            f'<img src="{src}" alt="{a}" loading="lazy" '
            f'style="max-width:100%;height:auto;border-radius:10px">'
            f'<figcaption style="font-size:13px;color:#98a2b3;margin-top:6px">{a}{(" — "+note) if note else ""}</figcaption>'
            f'</figure>')


def _openai(prompt, cfg, size):
    try:
        from openai import OpenAI
        client = OpenAI(api_key=cfg.get("api_key") or os.getenv("OPENAI_API_KEY"))
        r = client.images.generate(model=cfg.get("model", "gpt-image-1"),
                                    prompt=prompt, size=size, n=1)
        return base64.b64decode(r.data[0].b64_json)
    except Exception as e:
        print(f"[images] openai 생성 실패: {e}")
        return None


_GEMINI_OFF = [False]
THUMB_TITLE = ""   # generator가 글마다 설정
LLM_CFG = {}       # main/reimage가 설정 — FLUX용 영어 장면 번역에 사용


def _en_scene(desc):
    """FLUX는 한국어 묘사를 거의 못 알아듣는다(11/2 실측: 'A35 업데이트' 글에 커피머신 사진).
    한국어면 LLM으로 짧은 영어 장면 묘사로 바꾼다. 실패 시 원문."""
    d = str(desc or "")
    if not re.search(r"[가-힣]", d) or not LLM_CFG.get("api_key"):
        return d
    try:
        from llm import chat
        out = chat("Rewrite this Korean blog image description as ONE concise English scene for a "
                   "photorealistic image generator (max 45 words). Keep the key object exactly "
                   "(e.g. the specific smartphone model as 'a modern Samsung Galaxy smartphone'), "
                   "people as Korean seniors when relevant, no text or logos in the image; any phone screen shows "
                   "only simple blank colored shapes and icons, never readable words. "
                   "Output only the English sentence.\n\n" + d[:400],
                   LLM_CFG, max_tokens=200, temperature=0.3)
        out = re.sub(r"\s+", " ", str(out or "")).strip().strip('"')
        return out if len(out) > 10 else d
    except Exception as e:
        print(f"[images] 영어 장면 변환 실패(원문 사용): {str(e)[:80]}")
        return d


def _cf_ready(cfg):
    return bool((cfg.get("cf_account_id") or os.getenv("CF_ACCOUNT_ID"))
                and (cfg.get("cf_api_token") or os.getenv("CF_API_TOKEN")))


def _fit(img_bytes, size):
    """정사각 생성물을 블로그 규격(기본 1200x675, 디스커버 1200px 이상)으로 중앙 크롭·확대."""
    try:
        from PIL import Image
        import io
        w, h = (int(x) for x in str(size or "1200x675").lower().split("x"))
        im = Image.open(io.BytesIO(img_bytes)).convert("RGB")
        sc = max(w / im.width, h / im.height)
        im = im.resize((round(im.width * sc), round(im.height * sc)), Image.LANCZOS)
        l, t = (im.width - w) // 2, (im.height - h) // 2
        out = io.BytesIO()
        im.crop((l, t, l + w, t + h)).save(out, "PNG", optimize=True)
        return out.getvalue()
    except Exception as e:
        print(f"[images] 크기 맞춤 생략: {e}")
        return img_bytes


def _cloudflare(prompt, cfg, size=None):
    """Cloudflare Workers AI — FLUX.1 schnell(무료 플랜 일 10,000 뉴런, 2026-10-30 도입).
    Gemini 이미지가 무료 등급에서 '사용 불가'라 무료로 AI 이미지를 유지하는 경로."""
    try:
        import requests as _rq
        acc = cfg.get("cf_account_id") or os.getenv("CF_ACCOUNT_ID")
        tok = cfg.get("cf_api_token") or os.getenv("CF_API_TOKEN")
        model = cfg.get("cf_model") or os.getenv("CF_IMAGE_MODEL") or "@cf/black-forest-labs/flux-1-schnell"
        r = _rq.post(f"https://api.cloudflare.com/client/v4/accounts/{acc}/ai/run/{model}",
                     headers={"Authorization": f"Bearer {tok}"},
                     json={"prompt": prompt[:2048], "steps": 8}, timeout=120)
        if r.status_code != 200:
            globals()["LAST_ERR"] = f"cloudflare HTTP {r.status_code}: {r.text[:150]}"
            print(f"[images] {globals()['LAST_ERR']}")
            return None
        if r.headers.get("content-type", "").startswith("image/"):
            raw = r.content
        else:
            b64 = ((r.json() or {}).get("result") or {}).get("image")
            if not b64:
                print("[images] cloudflare 응답에 이미지 없음")
                return None
            raw = base64.b64decode(b64)
        print("[images] Cloudflare FLUX 생성 성공")
        return _fit(raw, size)
    except Exception as e:
        globals()["LAST_ERR"] = f"cloudflare 예외: {str(e)[:150]}"
        print(f"[images] cloudflare 생성 실패: {e}")
    return None


def _image_paid_ok(cfg):
    """Gemini 이미지는 유료 키로 과금될 수 있어 IMAGE_ALLOW_PAID=1일 때만 쓴다(2026-11-10)."""
    return os.getenv("IMAGE_ALLOW_PAID") == "1" and bool(cfg.get("api_key")) and not _GEMINI_OFF[0]


def _pollinations(prompt, size=None):
    """Pollinations 레거시 무료 엔드포인트(키 없음·익명 요청 속도 제한). 기본 꺼짐(IMAGE_FREE_POLLINATIONS=1).
    정책·지속성은 공식 문서로 재확인 전이라 보조 경로로만 둔다(2026-11-10, 미확인 ❓)."""
    try:
        import requests as _rq
        from urllib.parse import quote
        w, h = (size or "1024x1024").split("x")
        r = _rq.get("https://image.pollinations.ai/prompt/" + quote(prompt[:800]),
                    params={"width": w, "height": h, "nologo": "true", "model": "flux"}, timeout=90)
        if r.status_code == 200 and r.headers.get("content-type", "").startswith("image/") and len(r.content) > 5000:
            return _fit(r.content, size)
        globals()["LAST_ERR"] = f"pollinations HTTP {r.status_code}"
    except Exception as e:
        globals()["LAST_ERR"] = f"pollinations 예외: {str(e)[:150]}"
    return None


def _gemini(prompt, cfg):
    """Gemini 이미지 생성 — REST 직접 호출.
    옛 코드는 google-generativeai SDK의 ImageGenerationModel을 썼는데 그런 API가 없어
    항상 예외로 죽었다(대시보드에서 잘 도는 REST 방식으로 교체, 2026-08-30).
    무료 등급 키로 동작(gemini-*-flash-image 계열)."""
    try:
        import requests as _rq
        model = cfg.get("model") or "gemini-3.1-flash-image"
        if model.startswith(("imagen", "gemini-2.")):   # 옛·종료 예정 모델이 시크릿에 남아 있어도 현행으로
            model = "gemini-3.1-flash-image"
        # 2026-12-07 코드리뷰 #3: 키는 URL 쿼리 대신 헤더로(예외 메시지·status.json에 키가 실리지 않게)
        url = ("https://generativelanguage.googleapis.com/v1beta/models/"
               f"{model}:generateContent")
        r = _rq.post(url, json={"contents": [{"parts": [{"text": prompt}]}]}, timeout=90,
                     headers={"x-goog-api-key": cfg.get("api_key", ""), "Content-Type": "application/json"})
        j = r.json()
        if r.status_code != 200:
            global LAST_ERR
            LAST_ERR = f"gemini HTTP {r.status_code}: {str(j.get('error',{}).get('message',''))[:150]}"
            print(f"[images] {LAST_ERR}")
            return None
        for part in (j.get("candidates") or [{}])[0].get("content", {}).get("parts", []):
            blob = part.get("inlineData") or part.get("inline_data") or {}
            if blob.get("data"):
                return base64.b64decode(blob["data"])
        print("[images] gemini 응답에 이미지 없음")
    except Exception as e:
        msg = _mask_secret(str(e))
        globals()["LAST_ERR"] = f"gemini 예외: {msg[:150]}"
        print(f"[images] gemini 생성 실패: {msg}")
    return None
