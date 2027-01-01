---
name: mizel
description: Use when recording meetings or searching their notes and transcripts.
---

# Recorder

Call the installed app through Wizard's MCP gateway; discover its prefix with tools/list.

- list_meetings: newest saved recordings; optional limit 1–200.
- search_meetings: query titles, notes and transcripts; optional limit 1–200.
- get_meeting: pass the exact meeting id from list/search. Returns every segment without clipping.
- Every recording comes with a `link` that opens exactly that one in Recorder. When you mention one, give it as a Markdown link with its title, copied exactly.
- get_transcript: pass id, offset (default 0), limit (default 100, max 200). Follow next_offset until has_more=false. total_segments is the authoritative count. Concatenate segments in order; no text is shortened.
- Laughter: "haha" (short) or "hahaha" (longer) in segment text marks where people laughed; a segment with them also has `marks` (each marker's start_ms/end_ms). Read a line next to a laugh as possibly a joke, not a firm position.
- start_recording: create a session with an optional title. It returns capture=awaiting_device: the owner starts the microphone in the app. Never report that this tool activated a microphone.
- stop_recording: requests the connected device to stop and flush audio. `capture=awaiting_device_ack` means capture has not yet confirmed stopping; poll get_meeting until processing/ready and inspect pending/failed counts. A session with no active device finalizes immediately.

Recording starts on the owner's Wizard device (the native recorder bridge); audio files can also be uploaded. API: GET/POST /api/meetings, GET /api/meetings/{id}, POST /api/meetings/{id}/chunks (WAV, source, seq, start_ms), POST /api/meetings/{id}/stop, POST /api/uploads (raw audio), GET /api/meetings/{id}/export.md. Repeated sequence numbers are idempotent, matching the live native recorder contract. Notes use PUT with base_rev to avoid overwrites.

Transcription uses the box's selected transcription slot. Resolve it from apps.json and configure TRANSCRIPTION_URL and TRANSCRIPTION_MODEL at install; the owner chooses the shared provider explicitly. Up to three stretches are transcribed at once (`MEETINGS_STT_CONCURRENCY`, 1-8) so the transcript keeps up while recording, and the transcriber's 422 "No speech detected" counts as silence, done at once with no text (issue 52). No speech model or credentials are embedded (only a 4 MB sound classifier for laughter markers). Recordings persist only in app-data. A fresh install imports nothing, and uninstall preserves data. Summaries and Ask use the install's Tinfoil key (through the live screen's attested Tinfoil client) unless the owner set MEETINGS_LLM_URL, MODEL and KEY; with neither they say no summary model is set up. Plain notes and transcripts work without it.
