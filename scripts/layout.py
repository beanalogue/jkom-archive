"""자동 레이아웃 판별 + bbox 좌표 기반 읽기순서 복원 (old-paper-upstage-pilot 검증 로직 일반화).

- 세로/가로 판별: 단어 이웃 투표(같은 x열 이웃 vs 같은 y행 이웃) + 엘리먼트 세로비 보조.
- 띠(밴드) 수: 본문 엘리먼트 bbox y구간 합집합에서 전체폭 빈 띠(min_gap)로 분할 — 단 수 하드코딩 없음.
- 정렬: 세로쓰기 → 각 띠 안에서 bbox 우변(x_max) 내림차순(우→좌), y 오름차순.
        가로쓰기 → 각 띠 안에서 y 오름차순(위→아래), x 오름차순(좌→우).
- 헤더/꼬리말은 앞뒤로 분리. 모델 출력 순서와 좌표 정렬 순서가 다르면 자동 재정렬(230형 역순 복원).
"""
from __future__ import annotations

import statistics


def _bbox_of(coords):
    xs = [c["x"] for c in coords]
    ys = [c["y"] for c in coords]
    return min(xs), min(ys), max(xs), max(ys)


def el_bbox(e):
    return _bbox_of(e["coordinates"])


def _words_of(e):
    out = []
    for w in e.get("words") or []:
        x0, y0, x1, y1 = _bbox_of(w["coordinates"])
        out.append({
            "text": w.get("text", ""), "x0": x0, "y0": y0, "x1": x1, "y1": y1,
            "cx": (x0 + x1) / 2, "cy": (y0 + y1) / 2,
            "w": x1 - x0, "h": y1 - y0, "conf": w.get("confidence"),
        })
    return out


def detect_orientation(ws, els=None):
    """단어 좌표 분포로 세로쓰기/가로쓰기 자동 판별.

    같은 x열(세로) 대 같은 y행(가로) 이웃 수를 비교한다.
    세로쓰기(우→좌 열)에서는 x가 같은 이웃이 훨씬 많다.
    """
    clean = [w for w in ws if (w["text"] or "").strip()]
    if not clean:
        return {"script": "unknown", "col_neighbors_avg": None, "row_neighbors_avg": None,
                "element_tall_ratio": None}
    step = max(1, len(clean) // 60)
    sample = clean[::step]
    col_n = row_n = 0
    for w in sample:
        cn = sum(1 for v in clean if v is not w and abs(v["cx"] - w["cx"]) < 0.010
                 and abs(v["cy"] - w["cy"]) > 0.02)
        rn = sum(1 for v in clean if v is not w and abs(v["cy"] - w["cy"]) < 0.008
                 and abs(v["cx"] - w["cx"]) > 0.02)
        col_n += cn
        row_n += rn
    col_avg = col_n / len(sample)
    row_avg = row_n / len(sample)

    # 보조 지표: 본문 엘리먼트 bbox 세로비(h/w > 1.5) 비율
    tall_ratio = None
    if els:
        ratios = []
        for e in els:
            if e.get("category") in ("header", "footer"):
                continue
            x0, y0, x1, y1 = el_bbox(e)
            w, h = max(x1 - x0, 1e-6), max(y1 - y0, 1e-6)
            ratios.append(h / w)
        if ratios:
            tall_ratio = round(sum(1 for r in ratios if r > 1.5) / len(ratios), 3)

    # 판정: 엘리먼트 세로비(h/w>1.5) 비율을 1차 지표로 쓰고, 애매하면(0.2~0.5) 단어 이웃 투표로 보조 판정.
    # 근거: 1960년대 세로쓰기 지면은 열 단위 엘리먼트가 세로로 길어 tall_ratio가 0.5 이상이며,
    # 단어 이웃 투표는 조판에 따라 역전되는 경우가 있었다(예: 1963 1권1호 98번 臨床小考 —
    # tall_ratio 0.875~1.0인데도 행 이웃이 더 많이 세어져 horizontal로 오판).
    if tall_ratio is not None and tall_ratio >= 0.5:
        script = "vertical"
        basis = "element_tall_ratio"
    elif tall_ratio is not None and tall_ratio <= 0.2:
        script = "horizontal"
        basis = "element_tall_ratio"
    else:
        script = "vertical" if col_avg > row_avg else "horizontal"
        basis = "word_neighbors"
    return {
        "script": script,
        "decision_basis": basis,
        "col_neighbors_avg": round(col_avg, 2),
        "row_neighbors_avg": round(row_avg, 2),
        "element_tall_ratio": tall_ratio,
    }


def detect_bands_from_elements(els, min_gap=0.015):
    """엘리먼트 bbox y구간으로 띠(밴드) 분할 (헤더/꼬리말 제외)."""
    body = [e for e in els if e["category"] not in ("header", "footer")]
    spans = sorted((el_bbox(e)[1], el_bbox(e)[3], e["id"]) for e in body)
    bands = []
    for y0, y1, eid in spans:
        if bands and y0 <= bands[-1]["y1"] + min_gap:
            bands[-1]["y1"] = max(bands[-1]["y1"], y1)
            bands[-1]["ids"].append(eid)
        else:
            bands.append({"y0": y0, "y1": y1, "ids": [eid]})
    return bands


def detect_bands_from_words(ws, min_gap=0.012):
    """본문 단어 y구간의 합집합에서 빈 가로띠(min_gap 이상)를 찾아 띠 경계로 쓴다.

    엘리먼트 bbox 분할은 제목 상자처럼 두 띠에 걸친 엘리먼트가 다리 역할을 해
    이웃한 띠를 합쳐 버릴 수 있다(예: 1963 1권1호 98번 臨床小考 p.1). 단어 좌표는
    띠 안에서만 연결되므로 띠 경계가 더 안정적이다.
    """
    iv = sorted((w["y0"], w["y1"]) for w in ws if (w.get("text") or "").strip())
    if not iv:
        return []
    merged = [[iv[0][0], iv[0][1]]]
    for a, b in iv[1:]:
        if a <= merged[-1][1] + 1e-9:
            merged[-1][1] = max(merged[-1][1], b)
        else:
            merged.append([a, b])
    bands = [[merged[0][0], merged[0][1]]]
    for a, b in merged[1:]:
        if a - bands[-1][1] >= min_gap:
            bands.append([a, b])
        else:
            bands[-1][1] = max(bands[-1][1], b)
    return [{"y0": a, "y1": b, "ids": []} for a, b in bands]


def analyze_page(p_els):
    """한 페이지의 엘리먼트 목록 → 레이아웃 분석 + 읽기순서."""
    body = [e for e in p_els if e["category"] not in ("header", "footer")]
    ws = [w for e in p_els for w in _words_of(e)]
    ws_body = [w for e in body for w in _words_of(e)]
    orient = detect_orientation(ws, body)

    bands_word = detect_bands_from_words(ws_body, min_gap=0.012) if ws_body else []
    bands_elem = detect_bands_from_elements(body, min_gap=0.015)
    # 두 분할(단어 좌표 / 엘리먼트 bbox) 중 더 잘게 나뉜 쪽을 쓴다.
    # - 제목 상자가 두 띠에 걸친 엘리먼트인 경우 엘리먼트 분할은 띠를 합쳐 버린다(98번 p.1) → 단어 분할이 유리
    # - 띠 사이를 잇는 단어 좌표가 있는 경우 단어 분할이 띠를 합쳐 버린다(133번 p.1) → 엘리먼트 분할이 유리
    if bands_word and len(bands_word) > len(bands_elem):
        bands_e = bands_word
        banding = "words"
        # 각 본문 엘리먼트를 중심 y가 속한 띠에 배정 (띠 경계에 걸친 엘리먼트는 가장 가까운 띠로)
        for e in body:
            y0, y1 = el_bbox(e)[1], el_bbox(e)[3]
            cy = (y0 + y1) / 2
            idx = None
            for i, b in enumerate(bands_e):
                if b["y0"] - 0.015 <= cy <= b["y1"] + 0.015:
                    idx = i
                    break
            if idx is None:
                idx = min(range(len(bands_e)),
                          key=lambda i: min(abs(cy - bands_e[i]["y0"]), abs(cy - bands_e[i]["y1"])))
            bands_e[idx]["ids"].append(e["id"])
    else:
        bands_e = bands_elem
        banding = "elements"

    ordered = []
    for bi, b in enumerate(bands_e):
        members = [e for e in body if e["id"] in b["ids"]]
        for e in members:
            e["_band"] = bi
        if orient["script"] == "vertical":
            # 우→좌: bbox 우변(x_max) 내림차순, 같은 열이면 위→아래(y0)
            members.sort(key=lambda e: (-el_bbox(e)[2], el_bbox(e)[1]))
        else:
            # 가로쓰기: 위→아래(y0), 좌→우(x0)
            members.sort(key=lambda e: (el_bbox(e)[1], el_bbox(e)[0]))
        ordered.extend(members)

    orig_ids = [e["id"] for e in body]
    new_ids = [e["id"] for e in ordered]
    same = orig_ids == new_ids

    page_info = {
        "element_count": len(p_els),
        "body_element_count": len(body),
        "word_count": len(ws),
        "orientation": orient,
        "band_count": len(bands_e),
        "banding_basis": banding,
        "bands": [
            {"band": i, "y0": round(b["y0"], 3), "y1": round(b["y1"], 3),
             "element_ids": sorted(e["id"] for e in body if e["id"] in b["ids"]),
             "order_ids": [e["id"] for e in ordered if e.get("_band") == i]}
            for i, b in enumerate(bands_e)
        ],
        "model_order_matches_coordinate_order": same,
        "model_order_ids": orig_ids,
        "coordinate_order_ids": new_ids,
    }
    return page_info, ordered


def analyze_parse(data: dict) -> dict:
    """document-parse(enhanced) 응답 전체 → 레이아웃 분석 + 좌표 재정렬 텍스트."""
    els = data.get("elements", [])
    pages = sorted(set(e["page"] for e in els))
    page_infos = []
    page_texts = []
    for p in pages:
        p_els = [e for e in els if e["page"] == p]
        info, ordered = analyze_page(p_els)
        info = {"page": p, **info}
        page_infos.append(info)

        lines = []
        headers = [e for e in p_els if e["category"] == "header"]
        footers = [e for e in p_els if e["category"] == "footer"]
        for e in headers:
            t = (e.get("content", {}).get("text") or "").strip()
            if t:
                lines.append(f"[HEADER] {t}")
        for e in ordered:
            t = (e.get("content", {}).get("text") or "").strip()
            if t:
                lines.append(t)
        for e in footers:
            t = (e.get("content", {}).get("text") or "").strip()
            if t:
                lines.append(f"[FOOTER] {t}")
        page_texts.append(f"=== page {p} ===\n" + "\n".join(lines))

    trimmed = []
    for e in els:
        x0, y0, x1, y1 = el_bbox(e)
        trimmed.append({
            "id": e["id"], "page": e["page"], "category": e["category"],
            "bbox": [round(x0, 4), round(y0, 4), round(x1, 4), round(y1, 4)],
            "word_count": len(e.get("words") or []),
            "text": (e.get("content", {}).get("text") or ""),
        })

    return {
        "pages": page_infos,
        "elements": trimmed,
        "ocr_reading_order": "\n\n".join(page_texts),
        "ocr_markdown_raw": (data.get("content", {}) or {}).get("markdown", ""),
    }


def detect_missing_band_regions(elements, page, strip=0.05, width_threshold=0.12,
                                min_run=0.10, y_min=0.085, y_max=0.945):
    """엘리먼트가 거의 없는 가로 띠(전체폭에 걸친 빈 영역)를 찾아 후보 (y0, y1) 목록을 반환.

    OCR이 페이지의 한 띠를 통째로 놓친 경우(예: 1963 1권1호 98번 臨床小考 p.1 상·중단 누락)를
    자동으로 찾아내 크롭 재판독(rescue)에 쓰기 위한 것.
    """
    body = [e for e in elements
            if e.get("page") == page and e.get("category") not in ("header", "footer")]
    n_strips = int(round(1 / strip))
    occ = []
    for i in range(n_strips):
        c = (i + 0.5) * strip
        intervals = []
        for e in body:
            x0, y0, x1, y1 = el_bbox(e)
            if y0 <= c <= y1:
                intervals.append((x0, x1))
        intervals.sort()
        length = 0.0
        cur = None
        for a, b in intervals:
            if cur is None:
                cur = [a, b]
            elif a <= cur[1]:
                cur[1] = max(cur[1], b)
            else:
                length += cur[1] - cur[0]
                cur = [a, b]
        if cur:
            length += cur[1] - cur[0]
        occ.append(length)

    empty = [v < width_threshold for v in occ]
    regions = []
    i = 0
    while i < n_strips:
        if empty[i]:
            j = i
            while j + 1 < n_strips and empty[j + 1]:
                j += 1
            y0 = max(i * strip, y_min)
            y1 = min((j + 1) * strip, y_max)
            if y1 - y0 >= min_run:
                regions.append((round(y0, 3), round(y1, 3)))
            i = j + 1
        else:
            i += 1
    return regions
