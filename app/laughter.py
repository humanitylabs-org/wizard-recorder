"""Laughter markers for transcripts (issue 34, on for everyone).

Whisper drops laughter (and invents words such as "Yeah." over a laugh), so a joke reads as a flat statement. A small
sound classifier runs next to the speech model and finds the laughs; the transcript then gets "haha" (short laugh) or
"hahaha" (longer laugh) between the words where it happened.

Detector: Google's YAMNet AudioSet classifier (MediaPipe float32 TFLite, Apache-2.0, 4 MB, app/models/yamnet.tflite)
on the LiteRT runtime. It scores 0.975 s frames every 0.25 s; a frame counts as laughter when the best of the six
AudioSet laughter classes (Laughter, Baby laughter, Giggle, Snicker, Belly laugh, Chuckle) reaches THRESHOLD. About
0.3 s of CPU per 30 s of audio. Measured accuracy is in tests/test_laughter.py and the issue 34 PR.
"""
from __future__ import annotations

import re
import threading
from pathlib import Path

RATE = 16000
WIN = 15600            # YAMNet's fixed input: 0.975 s at 16 kHz
HOP = 4000             # 0.25 s between frames
LAUGH_CLASSES = (13, 14, 15, 16, 17, 18)   # yamnet_class_map.csv: Laughter, Baby laughter, Giggle, Snicker, Belly laugh, Chuckle
THRESHOLD = 0.12       # no cough, applause, water or speech frame in the measured set scored above 0.08
MIN_PEAK = 0.25        # one laugh needs at least one frame this sure...
MIN_FRAMES = 3         # ...and laughter in 3 frames (0.75 s): a cough can score one frame, never three
MERGE_GAP_MS = 1600    # breaths between bursts of one laugh are shorter than this
LONG_MS = 2500         # a laugh this long or longer is "hahaha", shorter is "haha"
MODEL = Path(__file__).with_name("models") / "yamnet.tflite"

_lock = threading.Lock()
_model = {}


def _interpreter():
    if "it" not in _model:
        from ai_edge_litert.interpreter import Interpreter   # imported on first use
        it = Interpreter(model_path=str(MODEL), num_threads=1)
        it.allocate_tensors()
        _model["it"] = it
        _model["in"] = it.get_input_details()[0]["index"]
        _model["out"] = it.get_output_details()[0]["index"]
    return _model["it"], _model["in"], _model["out"]


def frame_scores(pcm: bytes, rate: int = RATE) -> list[tuple[int, float]]:
    """(frame start ms, laughter score) every HOP samples of 16-bit mono PCM."""
    import numpy as np
    if rate != RATE:
        raise ValueError("laughter detection needs 16 kHz audio")
    x = np.frombuffer(pcm[: len(pcm) - len(pcm) % 2], dtype="<i2").astype(np.float32) / 32768.0
    if not len(x):
        return []
    out = []
    with _lock:
        it, i_in, i_out = _interpreter()
        last = max(0, len(x) - WIN)
        starts = list(range(0, last + 1, HOP))
        if starts[-1] != last:
            starts.append(last)
        for s in starts:
            w = x[s:s + WIN]
            if len(w) < WIN:
                w = np.pad(w, (0, WIN - len(w)))
            it.set_tensor(i_in, np.ascontiguousarray(w, dtype=np.float32))
            it.invoke()
            sc = it.get_tensor(i_out)[0]
            out.append((s * 1000 // RATE, float(max(sc[c] for c in LAUGH_CLASSES))))
    return out


def detect(pcm: bytes, rate: int = RATE) -> list[dict]:
    """Laughs in the audio: [{start_ms, end_ms, marker}], times relative to the start of pcm."""
    frames = frame_scores(pcm, rate)
    total_ms = len(pcm) // 2 * 1000 // rate
    win_ms = WIN * 1000 // RATE
    # A positive frame stands for the middle of its window (the classifier sees 0.975 s; the laugh is mostly inside).
    core = (win_ms - HOP * 1000 // RATE) // 2
    runs = []
    for start, score in frames:
        if score < THRESHOLD:
            continue
        a, b = start + core, start + win_ms - core
        if runs and a - runs[-1]["end_ms"] <= MERGE_GAP_MS:
            runs[-1]["end_ms"] = b
            runs[-1]["peak"] = max(runs[-1]["peak"], score)
            runs[-1]["frames"] += 1
        else:
            runs.append({"start_ms": a, "end_ms": b, "peak": score, "frames": 1})
    laughs = []
    for r in runs:
        if r["peak"] < MIN_PEAK or r["frames"] < MIN_FRAMES:
            continue
        a, b = max(0, r["start_ms"]), min(total_ms, r["end_ms"])
        laughs.append({"start_ms": a, "end_ms": b, "marker": "hahaha" if b - a >= LONG_MS else "haha"})
    return laughs


# Words Whisper sometimes writes for a laugh; inside a detected laugh they become the marker instead.
_LAUGHY = re.compile(r"^[\W_]*(?:(?:ha|he|hah|heh|hee|hi)+h?|laughs?|laughing|laughter|chuckles?|giggles?)[\W_]*$", re.I)


LAUGH_WORD_SLACK_MS = 1000   # Whisper times its own laugh word up to ~0.5 s off the detected laugh


def _inside(w: dict, laugh: dict, rel: int) -> bool:
    a, b = w["start_ms"] - rel, w["end_ms"] - rel
    return a >= laugh["start_ms"] - 150 and b <= laugh["end_ms"] + 150


def _laugh_word(w: dict, laughs: list[dict]) -> bool:
    """Whisper's own word for a laugh ("Hahaha.") touching a detected laugh: the marker replaces it, so the laugh is
    never written twice. Whisper times these loosely, so they only need to overlap the laugh give or take a second."""
    if not _LAUGHY.match(w["word"].strip()):
        return False
    return any(w["start_ms"] < l["end_ms"] + LAUGH_WORD_SLACK_MS and w["end_ms"] > l["start_ms"] - LAUGH_WORD_SLACK_MS
               for l in laughs)


def mark(words: list[dict], laughs: list[dict], offset_ms: int = 0) -> tuple[str, list[dict]]:
    """Put each laugh's marker between the words where it happened.

    words: [{"word", "start_ms", "end_ms"}] in absolute ms; laughs: from detect() relative to offset_ms.
    Returns (text, marks) where marks are [{"text", "start_ms", "end_ms"}] in absolute ms. Whisper's own laugh words near
    a laugh, and Whisper's guesses in a stretch with no speech outside laughter, are replaced by the marker.
    """
    if not laughs:
        return "".join(w["word"] for w in words).strip(), []
    abs_laughs = [dict(l, start_ms=l["start_ms"] + offset_ms, end_ms=l["end_ms"] + offset_ms) for l in laughs]
    # A stretch where every word sits inside a laugh has no speech: those words are Whisper guessing at the laugh.
    only_laughs = bool(words) and all(_laugh_word(w, abs_laughs) or any(_inside(w, l, 0) for l in abs_laughs)
                                      for w in words)
    keep = []
    for w in words:
        if _laugh_word(w, abs_laughs) or (only_laughs and any(_inside(w, l, 0) for l in abs_laughs)):
            continue
        keep.append(w)
    items = [(w["start_ms"], w["end_ms"], 1, w["word"].strip()) for w in keep]
    marks = []
    for l in abs_laughs:
        mid = (l["start_ms"] + l["end_ms"]) // 2
        items.append((mid, mid, 0, l["marker"]))
        marks.append({"text": l["marker"], "start_ms": l["start_ms"], "end_ms": l["end_ms"]})
    # Words keep their order; a marker goes before the first word whose middle comes after the laugh's middle.
    words_sorted = [(s, e, k, t) for s, e, k, t in items if k == 1]
    out = []
    pending = sorted((x for x in items if x[2] == 0), key=lambda x: x[0])
    for s, e, _, t in words_sorted:
        while pending and pending[0][0] <= (s + e) // 2:
            out.append(pending.pop(0)[3])
        out.append(t)
    out += [p[3] for p in pending]
    return " ".join(t for t in out if t).strip(), marks


def words_ms(verbose: dict, offset_ms: int = 0) -> list[dict]:
    """OpenAI verbose_json words (seconds) -> [{word, start_ms, end_ms}] in absolute ms."""
    out = []
    for w in verbose.get("words") or []:
        try:
            out.append({"word": str(w.get("word") or ""), "start_ms": offset_ms + int(float(w["start"]) * 1000),
                        "end_ms": offset_ms + int(float(w["end"]) * 1000)})
        except (KeyError, TypeError, ValueError):
            continue
    return out


def timed_pieces(verbose: dict, offset_ms: int, total_ms: int) -> list[dict]:
    """What mark() places the laughs between, in the words_ms() shape (issue 62).

    The transcriber's word timings when it sent them; else its segments (one piece per sentence); else its text cut
    into sentences, timed by their share of the stretch's length, so a marker only ever lands between sentences. A
    transcriber without word timings (the Voice service answers text only) must never cost the spoken words."""
    words = words_ms(verbose, offset_ms)
    if words:
        return words
    segs = []
    for s in verbose.get("segments") or []:
        try:
            text = str(s.get("text") or "").strip()
            if text:
                segs.append({"word": " " + text, "start_ms": offset_ms + int(float(s["start"]) * 1000),
                             "end_ms": offset_ms + int(float(s["end"]) * 1000)})
        except (AttributeError, KeyError, TypeError, ValueError):
            continue
    if segs:
        return segs
    sentences = [t for t in _SENTENCE_END.split((verbose.get("text") or "").strip()) if t]
    chars, pos, out = sum(len(t) for t in sentences) or 1, 0, []
    for t in sentences:
        a, pos = pos, pos + len(t)
        out.append({"word": " " + t, "start_ms": offset_ms + max(0, total_ms) * a // chars,
                    "end_ms": offset_ms + max(0, total_ms) * pos // chars})
    return out


_SENTENCE_END = re.compile(r"(?<=[.!?\u2026])\s+")
