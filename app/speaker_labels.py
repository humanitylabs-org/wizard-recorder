"""Speaker labels (wizard-recorder#59, switch `speaker-labels`, off by default): who spoke, worked out on the box.

NVIDIA's Nemotron 3 Diarization model runs in NVIDIA's native NeMo-Speech.cpp runtime (`nemo-speech diarize`, shipped
in the image under /opt/nemo-speech). The model itself (a 107 MB GGUF) is NOT in the image: the first labelling job
downloads it once, at a pinned revision, and checks its size and SHA-256. With the switch off nothing here runs, no
model is downloaded and the transcript is exactly as before.

The original segments are never touched. A finished job stores, per recording, which speaker each segment (or each
piece of a segment, when word timings show a speaker change inside it) belongs to; the meeting view applies that on
read, so "Show original labels" only stops applying it. Without word timings (the Voice Service sends none) a stretch
is cut where the diarizer hears the speaker change, at the nearest sentence end (wizard-recorder#70). After
diarizing, clips of every speaker found are diarized once more side by side, and speakers heard as one voice merge.
Speaker names are stored per recording. Calls with `me` and
`them` tracks also get a self-check: the mixed-down call is diarized too and compared with the tracks (numbers only).
Nothing here logs transcript text, and nothing but the one model download leaves the box.
"""
from __future__ import annotations

import asyncio
import hashlib
import json
import logging
import os
import re
import shutil
import sqlite3
import time
from contextlib import closing
from pathlib import Path
from typing import Any, Callable

SWITCH = "speaker-labels"
ISSUE = "humanitylabs-org/wizard-recorder#59"
RUNTIME = os.environ.get("NEMO_SPEECH_BIN", "/opt/nemo-speech/bin/nemo-speech")
MODEL_REVISION = "f667ed73aee57d40cc39428eb768b4fd87a0a29e"  # the revision NeMo-Speech.cpp 0.3.1 pins
MODEL_FILE = "Nemotron-3-Diarization.q8_0.gguf"
MODEL_SHA256 = "08456d9e22cd9a323c0364d98375f3746d6e68507ebb705cd46438c534c7a3a1"
MODEL_SIZE = 107012128
MODEL_URL = os.environ.get(
    "SPEAKER_MODEL_URL",
    f"https://huggingface.co/nvidia/Nemotron-3-Diarization/resolve/{MODEL_REVISION}/{MODEL_FILE}")
# The issue's offline-style 30.4 s configuration (frames of 80 ms): (340 + 40) x 80 ms.
DIAR_CONFIG = {"chunk": 340, "right_context": 40, "fifo": 40, "update_period": 300}
FRAME_MS = 100
# The runtime keeps the whole input in memory (90 min of audio peaked at 1.7 GB here), and the app runs in 768 MB.
# Long recordings are diarized in windows; each window starts with a few seconds of every speaker heard so far
# (an enrollment prefix), so the model's speaker cache sees them first and they keep their number across windows.
WINDOW_S = max(60, int(os.environ.get("SPEAKER_WINDOW_S", "600") or 600))
REF_S = 8.0
GAP_S = 1.0
MAX_SPEAKERS = 8  # Nemotron 3 Diarization tells up to 8 speakers apart
NO_AUDIO = "This recording's audio wasn't kept"
log = logging.getLogger("meetings.speakers")

SCHEMA = """
CREATE TABLE IF NOT EXISTS speaker_labels (
  meeting_id TEXT PRIMARY KEY, state TEXT NOT NULL DEFAULT 'idle', stage TEXT, progress REAL NOT NULL DEFAULT 0,
  error TEXT, queued_at REAL, updated_at REAL, result_json TEXT, names_json TEXT, show_original INTEGER NOT NULL DEFAULT 0,
  check_json TEXT
);
"""


def ensure_schema(c: sqlite3.Connection) -> None:
    c.executescript(SCHEMA)
    if "words" not in {r[1] for r in c.execute("PRAGMA table_info(segments)")}:
        c.execute("ALTER TABLE segments ADD COLUMN words TEXT")


# ---------------------------------------------------------------- pure helpers (tested in tests/test_speaker_labels.py)

def overlap(a0: float, a1: float, b0: float, b1: float) -> float:
    return max(0.0, min(a1, b1) - max(a0, b0))


def ordered_turns(turns: list[dict], prefix: str) -> tuple[list[dict], list[str]]:
    """Diarizer turns [{start,end,speaker}] (seconds) -> [{start_ms,end_ms,key}] with keys `<prefix>1..n` given in the
    order in which each speaker first spoke."""
    order: dict[Any, str] = {}
    out = []
    for t in sorted(turns, key=lambda t: (float(t["start"]), float(t["end"]))):
        if t["speaker"] not in order:
            order[t["speaker"]] = f"{prefix}{len(order) + 1}"
        out.append({"start_ms": int(float(t["start"]) * 1000), "end_ms": int(float(t["end"]) * 1000),
                    "key": order[t["speaker"]]})
    return out, list(order.values())


def speaker_at(turns: list[dict], a: int, b: int, reach_ms: int = 1500) -> str | None:
    """The speaker who overlaps [a, b] most; when none overlaps, the nearest one within reach_ms."""
    best: dict[str, int] = {}
    for t in turns:
        o = overlap(a, b, t["start_ms"], t["end_ms"])
        if o > 0:
            best[t["key"]] = best.get(t["key"], 0) + o
    if best:
        return max(best.items(), key=lambda kv: kv[1])[0]
    near = None
    for t in turns:
        d = min(abs(t["start_ms"] - b), abs(t["end_ms"] - a), abs(t["start_ms"] - a), abs(t["end_ms"] - b))
        if d <= reach_ms and (near is None or d < near[0]):
            near = (d, t["key"])
    return near[1] if near else None


def _word_offsets(text: str, words: list[dict]) -> list[int] | None:
    """Character offset of each word in text, found in order; None when the words don't line up with the text."""
    offs, pos = [], 0
    low = text.lower()
    for w in words:
        token = re.sub(r"^[^\w']+|[^\w']+$", "", str(w.get("word") or "").strip().lower())
        if not token:
            offs.append(None)
            continue
        i = low.find(token, pos)
        if i < 0 or i - pos > 40:
            return None
        offs.append(i)
        pos = i + len(token)
    return offs


def split_segment(seg: dict, words: list[dict] | None, turns: list[dict]) -> list[dict]:
    """[{key, start_ms, end_ms, text}] pieces of one segment. A segment is cut only where its own word timings show a
    clear speaker change (a run of at least 2 words and 0.6 s); the pieces' text joined back is the segment's text."""
    whole = [{"key": speaker_at(turns, seg["start_ms"], seg["end_ms"]), "start_ms": seg["start_ms"],
              "end_ms": seg["end_ms"], "text": seg["text"]}]
    if not words or len(words) < 4:
        return whole
    keys = [speaker_at(turns, w["start_ms"], max(w["end_ms"], w["start_ms"] + 1), reach_ms=800) for w in words]
    runs: list[list] = []  # [first word, last word + 1, speaker]; a run keeps its own speaker when others fold in
    for i, k in enumerate(keys):
        if runs and (runs[-1][2] == k or k is None):
            runs[-1][1] = i + 1
        else:
            runs.append([i, i + 1, k])
    # Fold short runs (a word, a blip under 0.6 s, or words with no speaker) into the run before them, or the run
    # after them for the first one; the run they fold into keeps its speaker (wizard-recorder#59 tester: a piece
    # starting with the previous speaker's last word must not hand the whole next line to that speaker).
    while len(runs) > 1:
        j = next((j for j, (a, b, k) in enumerate(runs)
                  if (b - a) < 2 or words[b - 1]["end_ms"] - words[a]["start_ms"] < 600 or k is None), None)
        if j is None:
            break
        a, b, _k = runs.pop(j)
        if j > 0:
            runs[j - 1][1] = b
        else:
            runs[0][0] = a
        merged: list[list] = []
        for r in runs:
            if merged and merged[-1][2] == r[2]:
                merged[-1][1] = r[1]
            else:
                merged.append(r)
        runs = merged
    if len(runs) == 1 and runs[0][2]:
        return [dict(whole[0], key=runs[0][2])]
    if len(runs) < 2:
        return whole
    offs = _word_offsets(seg["text"], words)
    if offs is None:
        return whole
    cuts = []
    for s, _e, _k in runs[1:]:
        o = next((offs[i] for i in range(s, len(words)) if offs[i] is not None), None)
        if o is None:
            return whole
        cuts.append(o)
    bounds = [0, *cuts, len(seg["text"])]
    pieces = []
    for j, (s, e, k) in enumerate(runs):
        text = seg["text"][bounds[j]:bounds[j + 1]].strip()
        if not text:
            continue
        pieces.append({"key": k, "start_ms": words[s]["start_ms"] if j else seg["start_ms"],
                       "end_ms": words[e - 1]["end_ms"] if j < len(runs) - 1 else seg["end_ms"], "text": text})
    return pieces if len(pieces) > 1 else whole


MIN_RUN_MS = 600  # a speaker change shorter than this inside a stretch is a blip, not a turn
SNAP_WORDS = 8  # how far (in words) a cut may move to land on the end of a sentence


def voice_meter(wav: Path, frame_ms: int = 20) -> Callable[[int, int], float]:
    """(a_ms, b_ms) -> how many ms between a and b hold voice, from the track's loudness: frames more than 15 dB over
    the track's quiet floor. The diarizer's turns also span the pauses inside a turn; this counts only the talking."""
    import wave
    import numpy as np
    n = 16 * frame_ms
    energy = []
    with wave.open(str(wav)) as w:
        while True:
            block = np.frombuffer(w.readframes(n * 3000), dtype=np.int16)
            if not len(block):
                break
            block = block[: len(block) // n * n].astype(np.float32).reshape(-1, n)
            energy.append(10 * np.log10((block ** 2).mean(axis=1) + 1.0))
    e = np.concatenate(energy) if energy else np.zeros(0)
    if not len(e):
        return lambda a, b: float(b - a)
    on = e > np.percentile(e, 10) + 15
    prefix = np.concatenate([[0], np.cumsum(on)])

    def meter(a: int, b: int) -> float:
        i, j = min(len(on), max(0, a // frame_ms)), min(len(on), max(0, b // frame_ms))
        return float(prefix[j] - prefix[i]) * frame_ms if j > i else 0.0
    return meter


def speech_runs(turns: list[dict], a: int, b: int, meter: Callable[[int, int], float] | None = None) -> list[list]:
    """[[key, start_ms, end_ms, speech_ms]] of who talks inside [a, b], in order: overlapping talk goes to whoever
    started last (the interruption), and runs shorter than MIN_RUN_MS fold into the run before them. speech_ms is
    the voiced time when a meter (voice_meter) is given, else the turns' length."""
    cuts = sorted({a, b, *(t[x] for t in turns for x in ("start_ms", "end_ms") if a < t[x] < b)})
    runs: list[list] = []
    for p, q in zip(cuts, cuts[1:]):
        live = [t for t in turns if t["start_ms"] < q and t["end_ms"] > p]
        if not live:
            continue
        k = max(live, key=lambda t: t["start_ms"])["key"]
        talk = meter(p, q) if meter else q - p
        if runs and runs[-1][0] == k:
            runs[-1][2], runs[-1][3], runs[-1][4] = q, runs[-1][3] + talk, runs[-1][4] + (q - p)
        else:
            runs.append([k, p, q, talk, q - p])
    while len(runs) > 1:
        j = next((j for j, r in enumerate(runs) if r[4] < MIN_RUN_MS), None)
        if j is None:
            break
        r = runs.pop(j)
        n = runs[j - 1] if j else runs[0]
        n[1], n[2], n[3], n[4] = min(n[1], r[1]), max(n[2], r[2]), n[3] + r[3], n[4] + r[4]
        merged: list[list] = []
        for x in runs:
            if merged and merged[-1][0] == x[0]:
                merged[-1][2], merged[-1][3], merged[-1][4] = x[2], merged[-1][3] + x[3], merged[-1][4] + x[4]
            else:
                merged.append(x)
        runs = merged
    return [r[:4] for r in runs]


def repeats(tokens: list[str], longest: int = 12) -> list[bool]:
    """Which words only repeat the words right before them ("he said to the universe, he said to the universe, ..."):
    a transcriber stuck in a loop writes far more words than were said, and those must not push the cuts along."""
    norm = [re.sub(r"[^\w']", "", t.lower()) for t in tokens]
    out = [False] * len(norm)
    for n in range(1, longest + 1):
        i = 0
        while i + 2 * n <= len(norm):
            if norm[i:i + n] == norm[i + n:i + 2 * n] and any(norm[i:i + n]):
                for j in range(i + n, i + 2 * n):
                    out[j] = True
                i += n
            else:
                i += 1
    return out


def split_by_speech(seg: dict, turns: list[dict], meter: Callable[[int, int], float] | None = None) -> list[dict]:
    """Pieces of a segment that has no word timings (wizard-recorder#70: the Voice Service sends none, and its ~24 s
    stretches hold both people of a conversation). The words are spread over the speech the diarizer heard in the
    stretch, so each speaker change lands at the matching place in the text; each cut then moves to the nearest
    sentence end within a few words, since people mostly hand over at the end of a sentence. The pieces' text joined
    back is the segment's text."""
    whole = [{"key": speaker_at(turns, seg["start_ms"], seg["end_ms"]), "start_ms": seg["start_ms"],
              "end_ms": seg["end_ms"], "text": seg["text"]}]
    runs = speech_runs(turns, seg["start_ms"], seg["end_ms"], meter)
    if len(runs) == 1:
        return [dict(whole[0], key=runs[0][0])]
    toks = [m for m in re.finditer(r"\S+", seg["text"])]
    if len(runs) < 2 or len(toks) < 4:
        return whole
    total = sum(r[3] for r in runs)
    if total <= 0:
        return whole
    weight = [0 if echo else len(m.group()) + 1 for m, echo in zip(toks, repeats([m.group() for m in toks]))]
    if not any(weight):
        return whole
    cum = [0]
    for w in weight:
        cum.append(cum[-1] + w)
    bounds, done = [0], 0
    for r in runs[:-1]:
        done += r[3]
        goal = cum[-1] * done / total
        i = min(range(bounds[-1] + 1, len(toks)), key=lambda i: abs(cum[i] - goal), default=None)
        if i is None:
            break
        reach = min(SNAP_WORDS, max(1, (i - bounds[-1]) // 2))
        ends = [j for j in range(max(bounds[-1] + 1, i - reach), min(len(toks) - 1, i + reach) + 1)
                if re.search(r"[.?!…][\"')\]]*$", toks[j - 1].group())]
        bounds.append(min(ends, key=lambda j: abs(j - i)) if ends else i)
    bounds.append(len(toks))
    spans: list[list] = []  # [key, first char, last char, start_ms, end_ms]
    for n, (s, e) in enumerate(zip(bounds, bounds[1:])):
        if e <= s:
            continue
        a = 0 if s == 0 else toks[s].start()
        z = len(seg["text"]) if e == len(toks) else toks[e - 1].end()
        if spans and spans[-1][0] == runs[n][0]:
            spans[-1][2], spans[-1][4] = z, runs[n][2]
        else:
            spans.append([runs[n][0], a, z, runs[n][1], runs[n][2]])
    if len(spans) < 2:
        return [dict(whole[0], key=spans[0][0])] if spans else whole
    pieces = [{"key": k, "start_ms": t0, "end_ms": t1, "text": seg["text"][a:z].strip()} for k, a, z, t0, t1 in spans]
    pieces[0]["start_ms"], pieces[-1]["end_ms"] = seg["start_ms"], seg["end_ms"]
    return pieces


def assign(segments: list[dict], words: dict[str, list], turns_by_source: dict[str, list[dict]],
           meters: dict[str, Callable[[int, int], float]] | None = None) -> dict[str, list]:
    """seg id -> pieces [{key,start_ms,end_ms,text}] for every segment whose source was diarized."""
    out: dict[str, list] = {}
    for s in segments:
        turns = turns_by_source.get(s["source"])
        if turns is None:
            continue
        w = words.get(s["id"])
        pieces = split_segment(s, w, turns) if w else split_by_speech(s, turns, (meters or {}).get(s["source"]))
        if pieces and pieces[0]["key"]:
            out[s["id"]] = pieces
    return out


def frames(turns: list[dict], total_ms: int) -> list[set]:
    n = total_ms // FRAME_MS + 1
    f: list[set] = [set() for _ in range(n)]
    for t in turns:
        for i in range(max(0, t["start_ms"] // FRAME_MS), min(n, -(-t["end_ms"] // FRAME_MS))):
            f[i].add(t["key"])
    return f


def self_check(mix_turns: list[dict], me_turns: list[dict], them_turns: list[dict]) -> dict:
    """Numbers only: how often the mixed-down call's speakers agree with the tracks (which show for certain when the
    owner spoke). Each speaker found in the mix is matched to Me or Them by where it mostly talks; frames where exactly
    one track speaks and the mix has a speaker are scored."""
    total = max([t["end_ms"] for t in mix_turns + me_turns + them_turns] or [0])
    hyp, me, them = frames(mix_turns, total), frames(me_turns, total), frames(them_turns, total)
    ref = ["me" if me[i] and not them[i] else "them" if them[i] and not me[i] else None for i in range(len(hyp))]
    votes: dict[str, dict[str, int]] = {}
    for i, r in enumerate(ref):
        if r:
            for k in hyp[i]:
                votes.setdefault(k, {"me": 0, "them": 0})[r] += 1
    side = {k: ("me" if v["me"] >= v["them"] else "them") for k, v in votes.items()}
    scored = agree = run = longest = 0
    for i, r in enumerate(ref):
        if not r or not hyp[i]:
            run = 0
            continue
        scored += 1
        ok = any(side.get(k) == r for k in hyp[i])
        agree += ok
        run = 0 if ok else run + 1
        longest = max(longest, run)
    speakers = len({t["key"] for t in mix_turns})
    return {"agreement_pct": round(100.0 * agree / scored, 1) if scored else None, "speakers": speakers,
            "longest_mixup_s": round(longest * FRAME_MS / 1000, 1), "scored_s": round(scored * FRAME_MS / 1000, 1)}


def default_label(key: str, keys: list[str]) -> str:
    if key == "me":
        return "Me"
    if key.startswith("T"):
        return "Them" if sum(k.startswith("T") for k in keys) == 1 else f"Them {key[1:]}"
    return f"Speaker {key[1:]}"


# ---------------------------------------------------------------- reading (the meeting view)

def _row(c: sqlite3.Connection, mid: str) -> sqlite3.Row | None:
    return c.execute("SELECT * FROM speaker_labels WHERE meeting_id=?", (mid,)).fetchone()


def labels(row: sqlite3.Row | None) -> dict[str, str]:
    """key -> shown name (the owner's name, else the default label)."""
    if not row or not row["result_json"]:
        return {}
    keys = json.loads(row["result_json"]).get("speakers") or []
    names = json.loads(row["names_json"] or "{}")
    return {k: (names.get(k) or default_label(k, keys)) for k in keys}


def apply(c: sqlite3.Connection, mid: str, segs: list[dict]) -> list[dict]:
    """The labelled view of a recording's segments; the segments unchanged when it has no labels or the owner chose
    "Show original labels"."""
    row = _row(c, mid)
    if not row or not row["result_json"] or row["show_original"]:
        return segs
    result = json.loads(row["result_json"])
    names = labels(row)
    pieces = result.get("segments") or {}
    out = []
    for s in segs:
        ps = pieces.get(s["id"])
        if not ps:
            out.append(s)
            continue
        for i, p in enumerate(ps):
            d = dict(s)
            if len(ps) > 1:
                d.update(id=s["id"] if i == 0 else f"{s['id']}~{i}", start_ms=p["start_ms"], end_ms=p["end_ms"],
                         text=p["text"])
                if s.get("marks"):
                    marks = [m for m in s["marks"] if p["start_ms"] - 500 <= m.get("start_ms", 0) < p["end_ms"] + 500]
                    if marks:
                        d["marks"] = marks
                    else:
                        d.pop("marks", None)
            d["speaker"] = names.get(p["key"], default_label(p["key"], list(names)))
            d["speaker_key"] = p["key"]
            out.append(d)
    return out


def state(c: sqlite3.Connection, mid: str, has_audio: bool) -> dict:
    """What the recording's view needs: job state and progress, the speakers and names, the self-check line."""
    row = _row(c, mid)
    d: dict[str, Any] = {"available": has_audio, "reason": None if has_audio else NO_AUDIO, "state": "idle",
                         "progress": 0, "stage": None, "error": None, "labelled": False, "show_original": False,
                         "speakers": [], "check": None}
    if not row:
        return d
    names = json.loads(row["names_json"] or "{}")
    d.update(state=row["state"], progress=round(row["progress"] or 0, 2), stage=row["stage"], error=row["error"],
             labelled=bool(row["result_json"]), show_original=bool(row["show_original"]),
             speakers=[{"key": k, "label": v, "renamed": bool(names.get(k))} for k, v in labels(row).items()],
             check=json.loads(row["check_json"]) if row["check_json"] else None)
    if d["state"] == "queued":
        d["queue_position"] = c.execute("SELECT COUNT(*) FROM speaker_labels WHERE state IN ('queued','running')"
                                        " AND queued_at<=?", (row["queued_at"] or 0,)).fetchone()[0]
    return d


# ---------------------------------------------------------------- writing (owner actions)

def queue(c: sqlite3.Connection, mid: str) -> None:
    now = time.time()
    c.execute("INSERT INTO speaker_labels(meeting_id,state,stage,progress,error,queued_at,updated_at) VALUES (?,?,?,?,?,?,?)"
              " ON CONFLICT(meeting_id) DO UPDATE SET state='queued', stage='Waiting', progress=0, error=NULL,"
              " queued_at=excluded.queued_at, updated_at=excluded.updated_at"
              " WHERE speaker_labels.state NOT IN ('queued','running')",
              (mid, "queued", "Waiting", 0, None, now, now))


def cancel(c: sqlite3.Connection, mid: str) -> None:
    c.execute("UPDATE speaker_labels SET state='cancelled', stage=NULL, progress=0, updated_at=? WHERE meeting_id=?"
              " AND state IN ('queued','running')", (time.time(), mid))


def set_view(c: sqlite3.Connection, mid: str, original: bool) -> None:
    c.execute("UPDATE speaker_labels SET show_original=? WHERE meeting_id=?", (1 if original else 0, mid))


def rename(c: sqlite3.Connection, mid: str, key: str, name: str) -> None:
    row = _row(c, mid)
    if not row or not row["result_json"] or key not in (json.loads(row["result_json"]).get("speakers") or []):
        raise KeyError(key)
    names = json.loads(row["names_json"] or "{}")
    name = re.sub(r"\s+", " ", name or "").strip()[:60]
    if name:
        names[key] = name
    else:
        names.pop(key, None)
    c.execute("UPDATE speaker_labels SET names_json=? WHERE meeting_id=?", (json.dumps(names), mid))


def check_numbers(c: sqlite3.Connection, mid: str) -> dict | None:
    row = _row(c, mid)
    return json.loads(row["check_json"]) if row and row["check_json"] else None


# ---------------------------------------------------------------- the worker

class Cancelled(Exception):
    pass


def model_path(data: Path) -> Path:
    return data / "speaker-labels" / "model" / MODEL_REVISION / MODEL_FILE


async def ensure_model(data: Path, progress: Callable[[float], None]) -> Path:
    """The pinned model, downloaded once (the only network use of speaker labels) and checked before it is used."""
    import httpx
    path = model_path(data)
    if path.is_file() and path.stat().st_size == MODEL_SIZE:
        return path
    path.parent.mkdir(parents=True, exist_ok=True)
    part = path.with_suffix(".part")
    h = hashlib.sha256()
    got = 0
    async with httpx.AsyncClient(timeout=httpx.Timeout(60, read=120), follow_redirects=True) as client:
        async with client.stream("GET", MODEL_URL) as r:
            r.raise_for_status()
            with part.open("wb") as f:
                async for chunk in r.aiter_bytes(1 << 20):
                    f.write(chunk)
                    h.update(chunk)
                    got += len(chunk)
                    progress(min(1.0, got / MODEL_SIZE))
    if got != MODEL_SIZE or h.hexdigest() != MODEL_SHA256:
        part.unlink(missing_ok=True)
        raise RuntimeError("the speaker model download did not match its checksum")
    os.replace(part, path)
    return path


def threads() -> int:
    return max(1, (os.cpu_count() or 2) // 2)


async def diarize(wav: Path, model: Path, work: Path, cancelled: Callable[[], bool]) -> list[dict]:
    """Run `nemo-speech diarize` on one WAV at the lowest CPU priority, with half the cores, offline."""
    cfg = work / "diar.yaml"
    cfg.write_text("diar:\n  model_path: " + json.dumps(str(model)) + "\n"
                   + "".join(f"  {k}: {v}\n" for k, v in DIAR_CONFIG.items()))
    out = work / (wav.stem + ".json")
    env = {"PATH": os.environ.get("PATH", "/usr/bin:/bin"), "HOME": str(work), "XDG_CACHE_HOME": str(work / "cache"),
           "OMP_NUM_THREADS": str(threads()), "HF_HUB_OFFLINE": "1"}
    proc = await asyncio.create_subprocess_exec(
        RUNTIME, "--quiet", "diarize", str(wav), "--config", str(cfg), "--device", "cpu", "--format", "json",
        "--output", str(out), "--force", stdout=asyncio.subprocess.DEVNULL, stderr=asyncio.subprocess.PIPE, env=env,
        preexec_fn=lambda: os.nice(19))
    try:
        while True:
            try:
                await asyncio.wait_for(proc.wait(), 1.0)
                break
            except asyncio.TimeoutError:
                if cancelled():
                    raise Cancelled()
    except BaseException:
        if proc.returncode is None:
            proc.kill()
            await proc.wait()
        raise
    err = (await proc.stderr.read()).decode(errors="replace") if proc.stderr else ""
    if proc.returncode:
        raise RuntimeError(f"the speaker model failed (exit {proc.returncode}): {err.strip().splitlines()[-1:] or ''}")
    return json.loads(out.read_text()).get("segments") or []


def _speech_ref(turns: list[dict], key: Any) -> tuple[float, float] | None:
    """[start, end] seconds of up to REF_S of one speaker talking alone (the middle of its longest solo turn)."""
    spans = _solo_spans(turns, key)
    if not spans:
        return None
    a, b = spans[0]
    mid, half = (a + b) / 2, min(REF_S, b - a) / 2
    return mid - half, mid + half


def _solo_spans(turns: list[dict], key: Any) -> list[tuple[float, float]]:
    """(start, end) seconds of at least 2 s where one speaker talks with nobody over them, longest first."""
    spans = []
    for t in turns:
        if t["speaker"] != key:
            continue
        a, b = float(t["start"]), float(t["end"])
        for o in turns:
            if o["speaker"] != key and overlap(a, b, float(o["start"]), float(o["end"])) > 0:
                a, b = (a, min(b, float(o["start"]))) if float(o["start"]) > a else (max(a, float(o["end"])), b)
        if b - a >= 2.0:
            spans.append((a, b))
    return sorted(spans, key=lambda s: s[0] - s[1])


def link_window(raw: list[dict], refs: list[tuple[str, float, float]], offset: float, w0: float,
                known: list[str]) -> tuple[list[dict], dict[Any, str]]:
    """One window's turns on the recording's time line, with speakers named across windows: a window speaker who
    talks over an enrollment clip is that earlier speaker; anyone else is new (named g<n>, in order of first word)."""
    local: dict[Any, str] = {}
    for g, a, b in refs:
        votes: dict[Any, float] = {}
        for t in raw:
            votes[t["speaker"]] = votes.get(t["speaker"], 0) + overlap(a, b, float(t["start"]), float(t["end"]))
        if votes:
            who, got = max(votes.items(), key=lambda kv: kv[1])
            if got >= 0.3 * (b - a) and who not in local:
                local[who] = g
    out = []
    for t in sorted(raw, key=lambda t: float(t["start"])):
        start, end = float(t["start"]) - offset, float(t["end"]) - offset
        if end <= 0.05:
            continue  # inside the enrollment prefix
        if t["speaker"] not in local:
            local[t["speaker"]] = f"g{len(known) + 1}"
            known.append(local[t["speaker"]])
        out.append({"start": w0 + max(0.0, start), "end": w0 + end, "speaker": local[t["speaker"]]})
    return out, local


async def diarize_long(wav: Path, model: Path, work: Path, cancelled: Callable[[], bool],
                       progress: Callable[[float], None]) -> list[dict]:
    """Diarize a track of any length within the app's memory: windows of WINDOW_S with an enrollment prefix."""
    import wave
    with wave.open(str(wav)) as w:
        total = w.getnframes() / 16000
    if total <= WINDOW_S + 60:
        return await diarize(wav, model, work, cancelled)
    known: list[str] = []
    clips: dict[str, bytes] = {}
    turns: list[dict] = []
    silence = b"\0\0" * int(16000 * GAP_S)
    starts = list(range(0, int(total), WINDOW_S))
    if total - starts[-1] < 60 and len(starts) > 1:
        starts.pop()  # a short tail goes with the window before it
    for n, w0 in enumerate(starts):
        w1 = total if n == len(starts) - 1 else starts[n + 1]
        with wave.open(str(wav)) as w:
            w.setpos(int(w0 * 16000))
            pcm = w.readframes(int((w1 - w0) * 16000))
        prefix, refs = b"", []
        for g in [g for g in known if g in clips][:MAX_SPEAKERS - 1]:
            refs.append((g, len(prefix) / 32000, (len(prefix) + len(clips[g])) / 32000))
            prefix += clips[g] + silence
        if prefix:
            prefix += silence
        piece = work / f"window-{n}.wav"
        with wave.open(str(piece), "wb") as out:
            out.setnchannels(1); out.setsampwidth(2); out.setframerate(16000); out.writeframes(prefix + pcm)
        raw = await diarize(piece, model, work, cancelled)
        piece.unlink(missing_ok=True)
        offset = len(prefix) / 32000
        window_turns, local = link_window(raw, refs, offset, float(w0), known)
        turns += window_turns
        for who, g in local.items():
            if g in clips:
                continue
            span = _speech_ref([t for t in raw if float(t["start"]) >= offset], who)
            if span:
                a, b = (int((x - offset) * 16000) * 2 for x in span)
                clips[g] = pcm[max(0, a):b]
        progress((n + 1) / len(starts))
    return turns


CLIP_S = 6.0
CLIPS = 3


def same_voices(raw: list[dict], refs: list[tuple[Any, float, float]]) -> dict[Any, Any]:
    """speaker -> the speaker it really is, from one diarization of clips of every speaker side by side: speakers
    whose clips the model hears as one voice are one person (the one who talks most keeps the key; refs come in
    that order). A speaker merges only when every clip of it that the model heard lands on that one voice, so a
    real two-person talk never collapses into one speaker on a single doubtful clip."""
    voice: dict[Any, dict[Any, float]] = {}
    for who, a, b in refs:
        votes: dict[Any, float] = {}
        for t in raw:
            votes[t["speaker"]] = votes.get(t["speaker"], 0) + overlap(a, b, float(t["start"]), float(t["end"]))
        if votes:
            v, got = max(votes.items(), key=lambda kv: kv[1])
            if got >= 0.5 * (b - a):
                voice.setdefault(who, {})
                voice[who][v] = voice[who].get(v, 0) + got
    first: dict[Any, Any] = {}
    out: dict[Any, Any] = {}
    for who, _a, _b in refs:
        if who in out or who not in voice:
            continue
        if len(voice[who]) > 1:  # its clips sound like different voices: leave it as it is
            out[who] = who
            continue
        v = next(iter(voice[who]))
        out[who] = first.setdefault(v, who)
    return out


async def merge_same_voices(wav: Path, turns: list[dict], model: Path, work: Path,
                            cancelled: Callable[[], bool]) -> list[dict]:
    """The diarizer now and then hears one person as two speakers (wizard-recorder#70: the other person of a 33 min
    chat came out as Speakers 2, 3, 5, 6, 7 and 9). Clips of every speaker are diarized again side by side in one
    short file, and speakers it hears as the same voice become one."""
    import wave
    talk: dict[Any, float] = {}
    for t in turns:
        talk[t["speaker"]] = talk.get(t["speaker"], 0) + float(t["end"]) - float(t["start"])
    who = sorted(talk, key=lambda k: -talk[k])[:MAX_SPEAKERS]
    clips = {k: [(a + (b - a - min(CLIP_S, b - a)) / 2, (a + (b - a + min(CLIP_S, b - a)) / 2))
                 for a, b in _solo_spans(turns, k)[:CLIPS]] for k in who}
    if sum(1 for k in who if clips[k]) < 2:
        return turns
    silence = b"\0\0" * int(16000 * GAP_S)
    pcm, refs = b"", []
    with wave.open(str(wav)) as w:
        end = w.getnframes() / 16000
        for n in range(CLIPS):  # round robin, so no speaker's clips sit together
            for k in who:
                if n < len(clips[k]) and clips[k][n][1] <= end:
                    a, b = clips[k][n]
                    w.setpos(int(a * 16000))
                    piece = w.readframes(int((b - a) * 16000))
                    refs.append((k, len(pcm) / 32000, (len(pcm) + len(piece)) / 32000))
                    pcm += piece + silence
    if len({r[0] for r in refs}) < 2:
        return turns
    vdir = work / "voices"
    vdir.mkdir(parents=True, exist_ok=True)
    path = vdir / "voices.wav"
    with wave.open(str(path), "wb") as out:
        out.setnchannels(1); out.setsampwidth(2); out.setframerate(16000); out.writeframes(pcm)
    try:
        raw = await diarize(path, model, vdir, cancelled)
    finally:
        shutil.rmtree(vdir, ignore_errors=True)
    same = same_voices(raw, refs)
    merged = {k: v for k, v in same.items() if k != v}
    if merged:
        log.info("speaker labels: %d of %d speakers were the same voice as another", len(merged), len(talk))
    return [dict(t, speaker=merged.get(t["speaker"], t["speaker"])) for t in turns]


class Worker:
    """One labelling job at a time, oldest first; a job left running by a restart starts again."""

    def __init__(self, db: Callable[[], sqlite3.Connection], data: Path, is_on: Callable[[], bool],
                 track_rows: Callable[[sqlite3.Connection, str], dict[str, list]], render: Callable):
        self.db, self.data, self.is_on, self.track_rows, self.render = db, data, is_on, track_rows, render

    def _set(self, mid: str, **kw: Any) -> None:
        kw["updated_at"] = time.time()
        with closing(self.db()) as c:
            c.execute("UPDATE speaker_labels SET " + ", ".join(f"{k}=?" for k in kw) + " WHERE meeting_id=?",
                      (*kw.values(), mid))

    def _cancelled(self, mid: str) -> bool:
        with closing(self.db()) as c:
            r = c.execute("SELECT state FROM speaker_labels WHERE meeting_id=?", (mid,)).fetchone()
        return not r or r[0] != "running"

    def resume(self) -> None:
        with closing(self.db()) as c:
            ensure_schema(c)
            c.execute("UPDATE speaker_labels SET state='queued' WHERE state='running'")

    async def job_once(self) -> str | None:
        """Run the oldest queued job, if the switch is on; its meeting id, or None when there was none."""
        mid = None
        try:
            if self.is_on():
                with closing(self.db()) as c:
                    r = c.execute("SELECT meeting_id FROM speaker_labels WHERE state='queued'"
                                  " ORDER BY queued_at LIMIT 1").fetchone()
                    if r:
                        mid = r[0]
                        c.execute("UPDATE speaker_labels SET state='running', stage='Starting', progress=0.01,"
                                  " updated_at=? WHERE meeting_id=?", (time.time(), mid))
            if mid:
                await self.job(mid)
        except Exception as exc:  # noqa: BLE001 - one bad job never stops the queue
            log.warning("speaker labelling %s failed: %s", mid, exc)
            if mid:
                self._set(mid, state="failed", stage=None, error=str(exc)[:200])
        return mid

    async def run(self, stop: asyncio.Event) -> None:
        while not stop.is_set():
            mid = await self.job_once()
            if not mid:
                try:
                    await asyncio.wait_for(stop.wait(), 2.0)
                except asyncio.TimeoutError:
                    pass

    async def job(self, mid: str) -> None:
        started = time.time()
        cancelled = lambda: self._cancelled(mid)  # noqa: E731
        with closing(self.db()) as c:
            tracks = self.track_rows(c, mid)
        if not tracks:
            raise RuntimeError(NO_AUDIO)
        call = "me" in tracks and "them" in tracks
        plan = (["them", "me", "mix"] if call else [next(iter(tracks))])
        steps = 1 + len(plan)
        if not model_path(self.data).is_file():
            self._set(mid, stage="Getting the speaker model (once)")
        model = await ensure_model(self.data, lambda f: self._set(mid, progress=0.02 + 0.9 * f / steps))
        if cancelled():
            return
        work = self.data / "speaker-labels" / "work" / mid
        shutil.rmtree(work, ignore_errors=True)
        work.mkdir(parents=True, exist_ok=True)
        turns: dict[str, list[dict]] = {}
        keys: dict[str, list[str]] = {}
        meters: dict[str, Callable[[int, int], float]] = {}
        src = "them" if call else plan[0]
        try:
            for i, what in enumerate(plan):
                self._set(mid, stage=("Listening to the other side" if what == "them" else
                                      "Checking against your call tracks" if call else "Listening for speakers"),
                          progress=(1 + i) / steps)
                rows = [r for s, rs in tracks.items() for r in rs] if what == "mix" else tracks[what]
                wav = await asyncio.to_thread(self.render, rows, work / what)
                raw = await diarize_long(Path(wav), model, work, cancelled,
                                         lambda f, i=i: self._set(mid, progress=(1 + i + 0.9 * f) / steps))
                raw = await merge_same_voices(Path(wav), raw, model, work, cancelled)
                if what == src:
                    meters[src] = await asyncio.to_thread(voice_meter, Path(wav))
                turns[what], keys[what] = ordered_turns(raw, "T" if (call and what == "them") else
                                                        "M" if what in ("me", "mix") and call else "S")
        except Cancelled:
            return
        finally:
            shutil.rmtree(work, ignore_errors=True)
        with closing(self.db()) as c:
            segs = [dict(r) for r in c.execute("SELECT id, source, start_ms, end_ms, text FROM segments"
                                               " WHERE meeting_id=? ORDER BY start_ms, ord", (mid,))]
            words = {}
            for sid, w in c.execute("SELECT id, words FROM segments WHERE meeting_id=? AND words IS NOT NULL", (mid,)):
                try:
                    words[sid] = json.loads(w)
                except ValueError:
                    pass
            pieces = assign([s for s in segs if s["source"] == src], words, {src: turns[src]}, meters)
            if call:  # the owner's own track stays Me (and can be renamed like any speaker)
                pieces.update({s["id"]: [{"key": "me", "start_ms": s["start_ms"], "end_ms": s["end_ms"], "text": s["text"]}]
                               for s in segs if s["source"] == "me"})
            used = [k for k in keys[src] if any(p["key"] == k for ps in pieces.values() for p in ps)]
            speakers = (["me"] if call else []) + used
            check = None
            if call:
                check = dict(self_check(turns["mix"], turns["me"], turns["them"]), checked_at=int(time.time()))
            result = {"speakers": speakers, "segments": pieces, "source": src, "model": MODEL_FILE,
                      "seconds": round(time.time() - started, 1)}
            c.execute("UPDATE speaker_labels SET state='done', stage=NULL, progress=1, error=NULL, result_json=?,"
                      " check_json=?, show_original=0, updated_at=? WHERE meeting_id=? AND state='running'",
                      (json.dumps(result), json.dumps(check) if check else None, time.time(), mid))
        log.info("speaker labels %s: %d speakers, %d segments, %.1f s", mid, len(speakers), len(pieces),
                 time.time() - started)
