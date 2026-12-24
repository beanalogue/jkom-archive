#!/usr/bin/env python3
"""site/ 공개 GitHub Pages 초안 빌더.

입력: data/progress.json, data/articles/*.json, data/audio/*.mp3
출력: site/data/index.json, site/data/articles/*.json, site/data/audio/*.mp3

원칙: 원본 PDF·페이지 스캔 이미지는 site/ 로 복사하지 않는다(jkom.org 원본 링크만 제공).
      기존 시범 JSON(133·230, old-paper-upstage-pilot/out/archive)은 텍스트 전용(text_only)으로 연결한다.
"""
from __future__ import annotations

import json
import shutil
from datetime import datetime
from pathlib import Path
from zoneinfo import ZoneInfo

KST = ZoneInfo("Asia/Seoul")
BASE = Path(__file__).resolve().parents[1]
WORK = BASE.parent
DATA = BASE / "data"
ARTICLES_DIR = DATA / "articles"
AUDIO_DIR = DATA / "audio"
SITE = BASE / "site"
SITE_DATA = SITE / "data"
PILOT_ARCHIVE_DIR = WORK / "old-paper-upstage-pilot" / "out" / "archive"
PROGRESS_PATH = DATA / "progress.json"
QUARANTINE_DIR = DATA / "quarantine"
TEMPLATE_DIR_CANDIDATES = [BASE / "site_template", BASE / "deploy-src" / "site_template"]

REVIEW_NOTICE = "원문 판독·번역·음성은 AI 초안으로 검수 전입니다."


def now_kst() -> str:
    return datetime.now(KST).isoformat(timespec="seconds")


def load_json(p: Path):
    return json.loads(p.read_text(encoding="utf-8"))


def find_template_dir() -> Path | None:
    """정적 템플릿 폴더(site_template/) 탐색 — automation 체크아웃 기준 BASE/site_template,
    미니PC 배치 폴더(~/jkom-archive) 기준 BASE/deploy-src/site_template."""
    for d in TEMPLATE_DIR_CANDIDATES:
        if (d / "index.html").exists():
            return d
    return None


def sync_templates(verbose: bool = False) -> int:
    """site_template/ 의 정적 템플릿(index.html·styles.css·app.js·favicon.svg·assets·fonts)을
    site/ 로 복사한다. 데이터 사본(site/data/)은 건드리지 않으며, 템플릿 폴더가 없으면 건너뛴다.
    → build_site.py 를 다시 돌려도 디자인이 최신 템플릿 그대로 유지된다."""
    src = find_template_dir()
    if not src:
        if verbose:
            print("[build_site] templates: site_template 없음 — 기존 site/ 템플릿 유지")
        return 0
    copied = 0
    for p in sorted(src.rglob("*")):
        if not p.is_file():
            continue
        rel = p.relative_to(src)
        if rel.parts and rel.parts[0] == "data":
            continue
        dst = SITE / rel
        dst.parent.mkdir(parents=True, exist_ok=True)
        shutil.copy2(p, dst)
        copied += 1
    if verbose:
        print(f"[build_site] templates synced ({copied} files) from {src}")
    return copied


def save_json(p: Path, obj) -> None:
    p.parent.mkdir(parents=True, exist_ok=True)
    p.write_text(json.dumps(obj, ensure_ascii=False, indent=1), encoding="utf-8")


def _adapt_pilot(src: dict, aid: str, issue_month: str = "") -> dict:
    """시범 133·230 JSON → 사이트 연결용(텍스트 전용). 스캔 이미지 경로는 제거."""
    out = json.loads(json.dumps(src))
    out["schema_extension"] = "jkom-archive/v1 (텍스트 전용 시범 연결)"
    out["review_notice"] = out.get("review_notice") or REVIEW_NOTICE
    out["status"] = "text_only"
    art = out.setdefault("article", {})
    art.setdefault("id", aid)
    art.setdefault("journal", "대한한의학회지")
    art["article_url"] = f"https://www.jkom.org/journal/view.php?number={art.get('number', '')}"
    art["issue_month"] = art.get("issue_month") or issue_month
    art.pop("snapshot_prefix", None)
    for pg in out.get("pages", []):
        pg.pop("image", None)
    sp = out.setdefault("source_pdf", {})
    sp["public_rehost"] = False
    sp["rights_note"] = "원본 PDF 파일은 공개 저장소/사이트에 포함하지 않는다. jkom.org 원본 링크만 제공."
    out["scripts"] = {"podcast_title": "", "narration": "", "dialogue": [], "dialogue_text": ""}
    out["audio"] = {"narration": None, "dialogue": None}
    out.setdefault("processing", {})["tts"] = None
    return out


def ensure_pilot_articles(progress: dict) -> list[str]:
    """old-paper-upstage-pilot/out/archive/{133,230}.json → data/articles/<id>.json 복사(없을 때만)."""
    imported = []
    month_by_issue = {i["id"]: i.get("month", "") for i in progress.get("issues", [])}
    if not PILOT_ARCHIVE_DIR.exists():
        return imported
    for src_path in sorted(PILOT_ARCHIVE_DIR.glob("*.json")):
        if src_path.name == "index.json":
            continue
        src = load_json(src_path)
        art = src.get("article", {})
        aid = art.get("id")
        if not aid:
            continue
        dst = ARTICLES_DIR / f"{aid}.json"
        month = month_by_issue.get(f"{art.get('year')}_{art.get('volume')}_{art.get('issue')}", "")
        adapted = _adapt_pilot(src, aid, month)
        # 이미 process_one 이 만든 동일 id 가 있으면 건드리지 않는다 (시범은 text_only 전용 id)
        if not dst.exists():
            save_json(dst, adapted)
            imported.append(aid)
    return imported


def collect_quarantined_ids(progress: dict) -> set[str]:
    """공개 목록에서 뺄 논문 id — data/quarantine/{id}.json 이 있거나 progress status 가 needs_check."""
    ids: set[str] = set()
    if QUARANTINE_DIR.exists():
        for p in QUARANTINE_DIR.glob("*.json"):
            ids.add(p.stem)
    for a in progress.get("articles", []):
        if a.get("status") == "needs_check":
            ids.add(a["id"])
    return ids


def sanitize_for_public(arch: dict) -> dict:
    """공개용 사본에서 로컬 내부경로(cache/pdfs, working/…)를 제거한다. 원본 arch는 건드리지 않는다."""
    out = json.loads(json.dumps(arch))
    out.pop("files", None)
    sp = out.get("source_pdf")
    if isinstance(sp, dict):
        sp.pop("file", None)
    return out


def build(verbose: bool = False) -> dict:
    progress = load_json(PROGRESS_PATH)
    ensure_pilot_articles(progress)
    quarantined = collect_quarantined_ids(progress)

    SITE.mkdir(parents=True, exist_ok=True)
    SITE_DATA.mkdir(parents=True, exist_ok=True)
    (SITE_DATA / "articles").mkdir(parents=True, exist_ok=True)
    (SITE_DATA / "audio").mkdir(parents=True, exist_ok=True)
    sync_templates(verbose=verbose)

    # progress article 메타와 archive JSON 매칭
    prog_articles = {a["id"]: a for a in progress.get("articles", [])}
    cards = []
    copied_audio = 0
    skipped_quarantined = []

    for p in sorted(ARTICLES_DIR.glob("*.json")):
        arch = load_json(p)
        aid = arch.get("article", {}).get("id") or p.stem
        art = arch["article"]
        pa = prog_articles.get(aid, {})

        # 품질 게이트 격리(needs_check) — 공개 목록에 넣지 않고, 이전 빌드 잔재도 지운다.
        if aid in quarantined:
            skipped_quarantined.append(aid)
            (SITE_DATA / "articles" / f"{aid}.json").unlink(missing_ok=True)
            for key in ("narration", "dialogue"):
                (SITE_DATA / "audio" / f"{aid}_{key}.mp3").unlink(missing_ok=True)
            continue

        has_audio = bool(arch.get("audio", {}).get("narration")) and bool(arch.get("audio", {}).get("dialogue"))
        if has_audio:
            for key in ("narration", "dialogue"):
                fn = arch["audio"][key]["file"]           # audio/<aid>_narration.mp3 (data 기준)
                src_audio = DATA / fn
                if src_audio.exists():
                    shutil.copy2(src_audio, SITE_DATA / fn)
                    copied_audio += 1
                else:
                    raise RuntimeError(f"audio missing: {src_audio}")

        # 사이트용 아카이브 JSON (원본 PDF·스캔 이미지·로컬 내부경로 제거)
        save_json(SITE_DATA / "articles" / f"{aid}.json", sanitize_for_public(arch))

        cards.append({
            "id": aid,
            "number": str(art.get("number", "")),
            "year": art.get("year"),
            "volume": art.get("volume"),
            "issue": art.get("issue"),
            "issue_month": art.get("issue_month", ""),
            "title": art.get("title", ""),
            "authors": art.get("authors", ""),
            "pages": art.get("pages"),
            "kind": art.get("kind", "article"),
            "journal": art.get("journal", "대한한의학회지"),
            "pdf_url": art.get("pdf_url", ""),
            "article_url": art.get("article_url", ""),
            "status": pa.get("status", arch.get("status", "done")),
            "verdict": (arch.get("quality_gate") or {}).get("verdict"),
            "has_audio": has_audio,
            "audio": {
                "narration_sec": (arch.get("audio", {}).get("narration") or {}).get("duration_sec"),
                "dialogue_sec": (arch.get("audio", {}).get("dialogue") or {}).get("duration_sec"),
            } if has_audio else None,
            "review_candidates_count": len(arch.get("review_candidates", [])),
            "ocr_corrections_count": len(arch.get("ocr_corrections", [])),
            "summary": arch.get("summary", ""),
            "podcast_title": (arch.get("scripts") or {}).get("podcast_title", ""),
            "blog_title": ((arch.get("blog") or {}).get("title") or ""),
            "title_hanja": art.get("title_hanja", ""),
        })

    # 같은 호 안에서는 JKOM 게재번호 내림차순 = 지면(쪽)순. (게재번호는 뒤 페이지일수록 작다)
    cards.sort(key=lambda c: (c["year"] or 0, c["volume"] or 0, c["issue"] or 0,
                              -(int(c["number"]) if str(c["number"]).isdigit() else 0)))

    stats = progress.get("stats", {})
    index = {
        "schema": "jkom-archive-site-index/v1",
        "generated_at_kst": now_kst(),
        "site": {
            "title": "대한한의학회지 구논문 아카이브",
            "subtitle": "제1권 1호부터 순차 전산화 — 원문 복원 · 현대어 번역 · 1인 설명 · 2인 라디오 대담",
            "lab": "S&R Lab",
            "journal": "대한한의학회지 (Journal of Korean Medicine)",
            "review_notice": REVIEW_NOTICE,
            "status_basis": "완료 = 한 호의 전 논문 전산화 · 진행 = 1편 이상 전산화",
        },
        "progress": {
            "total_issues": stats.get("total_issues", len(progress.get("issues", []))),
            "issues_done": stats.get("issues_done", 0),
            "issues_in_progress": stats.get("issues_in_progress", 0),
            "issues_todo": stats.get("issues_todo", 0),
            "articles_done": stats.get("articles_done", 0),
            "articles_text_only": stats.get("articles_text_only", 0),
            "articles_in_progress": stats.get("articles_in_progress", 0),
            "articles_needs_check": stats.get("articles_needs_check", 0),
            "articles_total": stats.get("articles_total", 0),
        },
        "quarantined_count": len(skipped_quarantined),
        "verdict_summary": {
            "pass": sum(1 for c in cards if c.get("verdict") == "PASS"),
            "needs_check": sum(1 for c in cards if c.get("verdict") == "needs_check"),
            "none": sum(1 for c in cards if not c.get("verdict")),
        },
        "articles": cards,
        "issues": [
            {"id": i["id"], "year": i["year"], "volume": i["volume"], "issue": i["issue"],
             "month": i.get("month", ""), "status": i.get("status", "todo"),
             "articles_done": i.get("articles_done", 0), "articles_total": i.get("articles_total")}
            for i in progress.get("issues", [])
        ],
        "years": sorted({i["year"] for i in progress.get("issues", [])}),
    }
    save_json(SITE_DATA / "index.json", index)

    # 옛 오디오·글 파일 정리(참조되지 않는 파일 제거 — 격리된 논문의 잔재 포함)
    referenced = set()
    for c in cards:
        referenced.add(f"{c['id']}.json")
        if c["has_audio"]:
            referenced.add(f"{c['id']}_narration.mp3")
            referenced.add(f"{c['id']}_dialogue.mp3")
    for f in (SITE_DATA / "audio").glob("*.mp3"):
        if f.name not in referenced:
            f.unlink()
    for f in (SITE_DATA / "articles").glob("*.json"):
        if f.name not in referenced:
            f.unlink()

    if verbose:
        print(f"[build_site] articles={len(cards)} quarantined={len(skipped_quarantined)} "
              f"audio_copied={copied_audio} issues={len(index['issues'])} stats={index['progress']}")
    return index


if __name__ == "__main__":
    build(verbose=True)
