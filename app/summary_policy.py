"""Summaries of finished recordings under the WizardOS summarization policy (wizard-os docs/SUMMARIZATION_POLICY.md,
humanitylabs-org/wizard-os#1389), behind the app switch `summary-policy` (off by default).

Rules this module follows, by number in the policy:
1. Default pin GLM 5.3 (install setting MEETINGS_SUMMARY_MODEL; Kimi K3.1 Pro and DeepSeek V4.1 Flash are selectable).
2. One call under 30K tokens: thinking on (no effort override), output budget 8K tokens, temperature 0.
3. The plain ask, purpose in one sentence, length as a word cap from the recording's length: 200 / 300 / 400 words.
4. Decisions, ideas and action items with owners are a second call over the finished summary plus the transcript.
5. Above 30K tokens: a frame pass on the first chunk, per-chunk ledgers (ideas apart from decisions), a merge, one write.
6. Empty answer: one retry (thinking off where Tinfoil honours it), then the fallback pin, then a visible error.

The caller passes `post(body) -> response json` so the transport (MEETINGS_LLM_URL and its key) stays in server.py.
"""
from __future__ import annotations

import logging
import os
import re
from typing import Any, Awaitable, Callable

log = logging.getLogger("meetings.summary")

SWITCH = "summary-policy"
PROMPT = ("Summarize this meeting for someone who missed it, in at most {n} words. Say plainly whether anything was "
          "actually decided, and list any commitments with who made them.")
DEFAULT_MODEL = "glm-5-3"
# Rule 1: DeepSeek V4.1 Flash when GLM fails twice; Kimi falls back the same way; DeepSeek falls back to GLM.
FALLBACK = {"glm-5-3": "deepseek-v4-1-flash", "kimi-k3-1-pro": "deepseek-v4-1-flash", "deepseek-v4-1-flash": "glm-5-3"}
# Rule 6: the retry turns thinking off where the Tinfoil proxy honours it (DeepSeek); GLM 5.3 has no toggle.
THINKING_OFF = {"deepseek-v4-1-flash": {"chat_template_kwargs": {"thinking": False}}}
MAX_TOKENS = 8192
CHUNK_ABOVE_TOKENS = 30_000
CHUNK_TOKENS = 24_000
LABEL = {"me": "Me", "them": "Them", "mixed": "Speaker"}

FRAME_PROMPT = ("This is the first part of a long meeting transcript. In one short paragraph, say who is in the meeting, "
                "what it is about, and whether anything has actually been decided so far.")
LEDGER_PROMPT = ("Meeting frame: {frame}\n\nThis is part {i} of {n} of the meeting transcript. List what this part adds, "
                 "one short line each, starting every line with one of: 'Fact:', 'Idea:' (proposed, not agreed), "
                 "'Decision:' (actually agreed) or 'Commitment:' (who will do what).")
SHORTEN_PROMPT = ("Shorten this meeting summary to at most {n} words. Keep whether anything was decided and every "
                  "commitment with who made it.")
EXTRACT_PROMPT = ("Below are a meeting summary and the meeting itself. Write Markdown: first a one-line '# ' title that "
                  "names what the meeting was about; then '## Meeting' with one short paragraph (who met, about what, "
                  "and whether anything was actually decided); '## Decisions' with only what was actually agreed (write "
                  "'Nothing was decided.' when nothing was); '## Ideas (not decided)' with proposals nobody agreed to; "
                  "'## Action items' as '- [ ] Owner: task (due date if one was said)'. Leave out Ideas or Action items "
                  "when there are none.")

Post = Callable[[dict[str, Any]], Awaitable[dict[str, Any]]]


def pin() -> str:
    return (os.environ.get("MEETINGS_SUMMARY_MODEL") or "").strip() or DEFAULT_MODEL


def word_cap(duration_ms: int) -> int:
    minutes = (duration_ms or 0) / 60_000
    return 200 if minutes < 30 else 300 if minutes <= 60 else 400


def tokens(text: str) -> int:
    """About 4 characters per token for English speech; the 30K line has room either side (policy rule 2)."""
    return (len(text) + 3) // 4


def words(text: str) -> int:
    return len(re.findall(r"\S+", text or ""))


def stamp(ms: int) -> str:
    s = (ms or 0) // 1000
    return f"{s // 3600:02d}:{s % 3600 // 60:02d}:{s % 60:02d}"


def transcript_lines(segs: list[dict[str, Any]], me: str = "") -> list[str]:
    """Plain timed lines, consecutive same-source segments joined (no evidence numbers: no schema in the ask)."""
    out: list[str] = []
    group: list[dict[str, Any]] = []

    def flush() -> None:
        text = " ".join(g["text"].strip() for g in group if (g.get("text") or "").strip())
        if text:
            label = group[0].get("speaker")  # speaker labels (wizard-recorder#59), when the owner labelled it
            if label and (group[0].get("speaker_key") != "me" or label != "Me"):
                who = label
            else:
                who = me if (me and group[0]["source"] == "me") else LABEL.get(group[0]["source"], "Speaker")
            out.append(f"[{stamp(group[0]['start_ms'])}] {who}: {text}")
        group.clear()

    for s in segs:
        if group and ((s["source"], s.get("speaker")) != (group[0]["source"], group[0].get("speaker"))
                      or len(group) >= 6):
            flush()
        group.append(s)
    flush()
    return out


def chunks(lines: list[str], limit: int = CHUNK_TOKENS) -> list[str]:
    parts: list[list[str]] = [[]]
    size = 0
    for line in lines:
        t = tokens(line) + 1
        if parts[-1] and size + t > limit:
            parts.append([])
            size = 0
        parts[-1].append(line)
        size += t
    return ["\n".join(p) for p in parts if p]


def _text(data: dict[str, Any]) -> str:
    try:
        content = data["choices"][0]["message"].get("content") or ""
    except (KeyError, IndexError, TypeError, AttributeError):
        return ""
    return re.sub(r"<think>.*?</think>", "", content, flags=re.S).strip()


class SummaryFailed(RuntimeError):
    pass


async def complete(post: Post, prompt: str, material: str, model: str, trail: list[dict[str, Any]]) -> tuple[str, str]:
    """One plain user turn: the ask, a blank line, the material. Retry once, then the fallback pin, then raise."""
    messages = [{"role": "user", "content": f"{prompt}\n\n{material}"}]
    tries = [(model, {}), (model, THINKING_OFF.get(model, {}))]
    if FALLBACK.get(model) and FALLBACK[model] != model:
        tries.append((FALLBACK[model], {}))
    last = "the model returned an empty answer"
    for m, extra in tries:
        body = {"model": m, "messages": messages, "max_tokens": MAX_TOKENS, "temperature": 0, **extra}
        try:
            data = await post(body)
        except Exception as exc:  # noqa: BLE001 - a failed call counts as a failed try (rule 1: "fails twice")
            last = f"{m}: {str(exc)[:160]}"
            trail.append({"model": m, "ok": False, "error": last})
            log.warning("summary call failed on %s: %s", m, last)
            continue
        text = _text(data)
        if text:
            trail.append({"model": m, "ok": True})
            return text, m
        ch = (data.get("choices") or [{}])[0] if isinstance(data, dict) else {}
        last = f"{m} returned an empty answer (finish={ch.get('finish_reason')})"
        trail.append({"model": m, "ok": False, "error": last})
        log.warning("summary call: %s; usage=%s", last, data.get("usage") if isinstance(data, dict) else None)
    raise SummaryFailed(f"The summary model gave no answer after a retry and the fallback model ({last}). "
                        "Tap Try again.")


def trim_to(text: str, cap: int) -> str:
    """Last resort for an answer still over the cap after the shorten pass: cut at the last sentence end."""
    kept = re.findall(r"\S+\s*", text)[:cap]
    cut = "".join(kept).rstrip()
    end = max(cut.rfind(". "), cut.rfind(".\n"), cut.rfind("! "), cut.rfind("? "))
    if cut.endswith((".", "!", "?")):
        return cut
    return cut[: end + 1] if end > len(cut) // 2 else cut + "…"


async def summarize(post: Post, *, title: str, started_at: str, duration_ms: int, segments: list[dict[str, Any]],
                    notes: str = "", me: str = "", attendees: list[str] | None = None) -> dict[str, Any]:
    """The policy summary plus its second-pass extraction. Raises SummaryFailed when the summary itself fails."""
    lines = transcript_lines(segments, me)
    if not lines and not notes.strip():
        raise SummaryFailed("nothing to summarize yet: no transcript and no notes")
    end_ms = max([duration_ms or 0] + [int(s.get("end_ms") or 0) for s in segments])
    cap = word_cap(end_ms)
    model = pin()
    head = (f"Meeting title: {title}\nDate: {started_at}\n"
            + (f"Calendar attendees: {', '.join(attendees)}\n" if attendees else "")
            + (f"\nThe owner's own notes:\n{notes.strip()}\n" if notes.strip() else ""))
    transcript = "\n".join(lines)
    material = head + "\nTranscript:\n" + (transcript or "(no transcript)")
    trail: list[dict[str, Any]] = []
    n_tokens = tokens(material)
    ledger = ""
    if n_tokens <= CHUNK_ABOVE_TOKENS:
        parts = 1
        summary, used = await complete(post, PROMPT.format(n=cap), material, model, trail)
    else:
        pieces = chunks(lines)
        parts = len(pieces)
        frame, _ = await complete(post, FRAME_PROMPT, head + "\nTranscript, part 1:\n" + pieces[0], model, trail)
        ledgers = []
        for i, piece in enumerate(pieces, 1):
            led, _ = await complete(post, LEDGER_PROMPT.format(frame=frame, i=i, n=parts), piece, model, trail)
            ledgers.append(f"Part {i} of {parts}:\n{led}")
        ledger = "\n\n".join(ledgers)
        summary, used = await complete(post, PROMPT.format(n=cap),
                                       head + f"\nMeeting frame:\n{frame}\n\nLedger of the whole meeting:\n{ledger}",
                                       model, trail)
    if words(summary) > cap:
        try:
            shorter, _ = await complete(post, SHORTEN_PROMPT.format(n=cap), summary, model, trail)
            if words(shorter) < words(summary):
                summary = shorter
        except SummaryFailed:
            pass
        if words(summary) > cap:
            summary = trim_to(summary, cap)
    extraction: dict[str, Any]
    basis = ("Summary:\n" + summary + "\n\n"
             + (material if not ledger else head + "\nLedger of the whole meeting:\n" + ledger))
    try:
        ext, ext_model = await complete(post, EXTRACT_PROMPT, basis, model, trail)
        title_m = re.match(r"^\s*# (.+)$", ext, re.M)
        body = re.sub(r"^\s*# .+\n?", "", ext, count=1).strip() if title_m else ext.strip()
        extraction = {"markdown": body, "model": ext_model, "title": title_m.group(1).strip() if title_m else ""}
    except SummaryFailed as exc:
        extraction = {"error": str(exc)}
    return {"summary": summary.strip(), "model": used, "extraction": extraction,
            "policy": {"cap": cap, "words": words(summary), "tokens": n_tokens, "chunks": parts, "pin": model,
                       "calls": trail}}
