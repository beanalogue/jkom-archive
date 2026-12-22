"""음성 합성 — edge-tts (한국어 신경망 보이스) + ffmpeg(무음 간격·이어붙이기·검증).

- 1인 설명 나레이션: ko-KR-HyunsuMultilingualNeural (남성, 차분한 설명)
- 2인 라디오 대담: 진행자 A = ko-KR-SunHiNeural(여) / 전문가 B = ko-KR-InJoonNeural(남)
- 긴 글은 문장 경계로 잘라(≤220자) 합성한 뒤 0.25초 무음으로 이어붙인다(서비스 길이/일시 오류 대비).
- 대담은 발화별로 합성한 뒤 0.35초 무음을 사이에 넣어 이어붙인다.
- 결과 검증: ffprobe 재생 길이·파일 크기·코덱, ffmpeg 디코드 오류 0, 2초 이상 긴 무음 없음.
"""
from __future__ import annotations

import asyncio
import json
import random
import re
import subprocess
import tempfile
import time
from pathlib import Path

import edge_tts

NARRATION_VOICE = "ko-KR-HyunsuMultilingualNeural"
DIALOGUE_VOICES = {"진행자": "ko-KR-SunHiNeural", "전문가": "ko-KR-InJoonNeural"}
TURN_GAP_SEC = 0.35
NARRATION_CHUNK_GAP_SEC = 0.25
NARRATION_CHUNK_MAX_CHARS = 220

_HANJA_RE = re.compile(r"[\u3400-\u4dbf\u4e00-\u9fff\uf900-\ufaff]")
_MD_RE = re.compile(r"[*_#`>~|]+")


def has_hanja(text: str) -> bool:
    return bool(_HANJA_RE.search(text or ""))


def sanitize_tts_text(text: str) -> str:
    t = (text or "").strip()
    t = _MD_RE.sub(" ", t)
    t = re.sub(r"\s+", " ", t).strip()
    return t


async def _synth_async(text: str, voice: str, out_path: Path, retries: int = 6) -> None:
    """edge-tts 합성. 서비스 일시 오류(NoAudioReceived 등)는 백오프 후 재시도."""
    last_err = None
    for attempt in range(retries):
        try:
            comm = edge_tts.Communicate(text, voice)
            await comm.save(str(out_path))
            if out_path.exists() and out_path.stat().st_size > 1000:
                return
            last_err = RuntimeError("empty audio file")
        except Exception as exc:  # noqa: BLE001
            last_err = exc
        await asyncio.sleep(2.0 * (attempt + 1) + random.uniform(0, 0.8))
    raise RuntimeError(f"edge-tts failed ({voice}): {last_err}")


def synth_to_file(text: str, voice: str, out_path: Path) -> None:
    out_path.parent.mkdir(parents=True, exist_ok=True)
    asyncio.run(_synth_async(sanitize_tts_text(text), voice, out_path))


def _run(cmd: list[str]) -> subprocess.CompletedProcess:
    return subprocess.run(cmd, capture_output=True, text=True)


def _make_silence(path: Path, seconds: float) -> None:
    r = _run([
        "ffmpeg", "-y", "-v", "error", "-f", "lavfi", "-i", "anullsrc=r=24000:cl=mono",
        "-t", f"{seconds}", "-ar", "24000", "-ac", "1", "-c:a", "libmp3lame", "-b:a", "48k",
        str(path),
    ])
    if r.returncode != 0:
        raise RuntimeError(f"silence generation failed: {r.stderr[:300]}")


def _concat_mp3(parts: list[Path], out_path: Path) -> None:
    with tempfile.TemporaryDirectory(prefix="jkom_concat_") as td:
        list_file = Path(td) / "concat.txt"
        list_file.write_text("\n".join(f"file '{p.as_posix()}'" for p in parts), encoding="utf-8")
        r = _run(["ffmpeg", "-y", "-v", "error", "-f", "concat", "-safe", "0",
                  "-i", str(list_file), "-c", "copy", str(out_path)])
        if r.returncode != 0:
            # 재인코딩 폴백
            r = _run(["ffmpeg", "-y", "-v", "error", "-f", "concat", "-safe", "0",
                      "-i", str(list_file), "-c:a", "libmp3lame", "-b:a", "48k", "-ar", "24000",
                      "-ac", "1", str(out_path)])
            if r.returncode != 0:
                raise RuntimeError(f"mp3 concat failed: {r.stderr[:400]}")


def probe_audio(path: Path) -> dict:
    r = _run([
        "ffprobe", "-v", "error", "-show_entries",
        "format=duration,size,bit_rate:stream=codec_name,sample_rate,channels",
        "-of", "json", str(path),
    ])
    if r.returncode != 0:
        raise RuntimeError(f"ffprobe failed: {r.stderr[:300]}")
    d = json.loads(r.stdout)
    fmt = d["format"]
    st = (d.get("streams") or [{}])[0]
    return {
        "duration_sec": round(float(fmt.get("duration", 0)), 2),
        "bytes": int(fmt.get("size", path.stat().st_size)),
        "bit_rate": int(fmt.get("bit_rate", 0) or 0),
        "codec": st.get("codec_name"),
        "sample_rate": int(st.get("sample_rate", 0) or 0),
        "channels": st.get("channels"),
    }


def verify_audio(path: Path, min_sec: float, max_sec: float) -> dict:
    """재생 길이·크기·디코드 오류 0·2초 이상 긴 무음 없음 검사."""
    info = probe_audio(path)
    dec = _run(["ffmpeg", "-v", "error", "-i", str(path), "-f", "null", "-"])
    decode_errors = [ln for ln in (dec.stderr or "").splitlines() if ln.strip()]
    sd = _run(["ffmpeg", "-hide_banner", "-i", str(path), "-af", "silencedetect=n=-45dB:d=2.0",
               "-f", "null", "-"])
    sil_starts = [float(x) for x in re.findall(r"silence_start: ([\d.]+)", sd.stderr or "")]
    sil_ends = [float(x) for x in re.findall(r"silence_end: ([\d.]+)", sd.stderr or "")]
    long_silences = [
        {"start": round(a, 2), "end": round(b, 2) if i < len(sil_ends) else None}
        for i, a in enumerate(sil_starts)
    ]
    ok = (
        path.stat().st_size > 10_000
        and min_sec <= info["duration_sec"] <= max_sec
        and len(decode_errors) == 0
        and len(long_silences) == 0
    )
    return {
        **info,
        "decode_errors": len(decode_errors),
        "decode_error_sample": decode_errors[:3],
        "long_silences_ge_2s": long_silences,
        "expected_duration_range_sec": [min_sec, max_sec],
        "checks_passed": ok,
    }


def chunk_text(text: str, max_chars: int = NARRATION_CHUNK_MAX_CHARS) -> list[str]:
    """문장 경계로 ≤max_chars 덩어리 생성. 마침표 등이 없으면 쉼표/길이 기준으로 자른다."""
    t = sanitize_tts_text(text)
    if len(t) <= max_chars:
        return [t] if t else []
    sentences = [s.strip() for s in re.split(r"(?<=[.!?。])\s+", t) if s.strip()]
    chunks, cur = [], ""
    for s in sentences:
        if len(s) > max_chars:
            # 긴 문장: 쉼표 경계로 한 번 더 자른다
            pieces = [p.strip() for p in re.split(r"(?<=[,;])\s+", s) if p.strip()]
            for p in pieces:
                if len(cur) + len(p) + 1 > max_chars and cur:
                    chunks.append(cur); cur = p
                else:
                    cur = (cur + " " + p).strip()
            continue
        if len(cur) + len(s) + 1 > max_chars and cur:
            chunks.append(cur); cur = s
        else:
            cur = (cur + " " + s).strip()
    if cur:
        chunks.append(cur)
    return chunks


def synthesize_narration(text: str, out_path: Path, voice: str = NARRATION_VOICE) -> dict:
    """1인 나레이션: 문장 단위 덩어리로 합성 후 이어붙이기."""
    out_path.parent.mkdir(parents=True, exist_ok=True)
    t0 = time.time()
    chunks = chunk_text(text)
    if not chunks:
        raise RuntimeError("narration text is empty")
    with tempfile.TemporaryDirectory(prefix="jkom_narr_") as td:
        td_path = Path(td)
        gap = td_path / "gap.mp3"
        _make_silence(gap, NARRATION_CHUNK_GAP_SEC)
        parts: list[Path] = []
        chunk_meta = []
        for i, ch in enumerate(chunks):
            p = td_path / f"chunk_{i:03d}.mp3"
            synth_to_file(ch, voice, p)
            if parts:
                parts.append(gap)
            parts.append(p)
            chunk_meta.append({"i": i, "chars": len(ch), **probe_audio(p)})
            if i < len(chunks) - 1:
                time.sleep(0.25)
        _concat_mp3(parts, out_path)
    return {
        "voice": voice,
        "elapsed_sec": round(time.time() - t0, 2),
        "text_chars": len(sanitize_tts_text(text)),
        "chunk_count": len(chunks),
        "chunk_gap_sec": NARRATION_CHUNK_GAP_SEC,
        "chunks": chunk_meta,
        **verify_audio(out_path, min_sec=60.0, max_sec=240.0),
    }


def synthesize_dialogue(turns: list[dict], out_path: Path, voices: dict | None = None) -> dict:
    """turns: [{"speaker":"진행자"|"전문가","text":"..."}] → 교차 합성 + 무음 간격 이어붙이기."""
    voices = voices or DIALOGUE_VOICES
    out_path.parent.mkdir(parents=True, exist_ok=True)
    t0 = time.time()
    with tempfile.TemporaryDirectory(prefix="jkom_tts_") as td:
        td_path = Path(td)
        gap = td_path / "gap.mp3"
        _make_silence(gap, TURN_GAP_SEC)
        parts: list[Path] = []
        per_turn = []
        for i, turn in enumerate(turns):
            speaker = turn["speaker"]
            voice = voices.get(speaker)
            if not voice:
                raise RuntimeError(f"unknown speaker: {speaker}")
            text = sanitize_tts_text(turn["text"])
            if not text:
                continue
            p = td_path / f"turn_{i:03d}.mp3"
            synth_to_file(text, voice, p)
            if parts:
                parts.append(gap)
            parts.append(p)
            per_turn.append({"i": i, "speaker": speaker, "voice": voice,
                             "chars": len(text), **probe_audio(p)})
            if i < len(turns) - 1:
                time.sleep(0.3)
        if not parts:
            raise RuntimeError("dialogue has no turns")
        _concat_mp3(parts, out_path)

    return {
        "voices": voices,
        "turn_count": len(per_turn),
        "gap_sec": TURN_GAP_SEC,
        "elapsed_sec": round(time.time() - t0, 2),
        "turn_total_mp3_sec": round(sum(t["duration_sec"] for t in per_turn), 2),
        **verify_audio(out_path, min_sec=120.0, max_sec=330.0),
    }
