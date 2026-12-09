# Recorder

Official Wizard OS app (id `mizel`; formerly Mizel.ai). A recorder backend that starts empty: meetings, notes, audio upload, searchable transcripts, an HTTP API and MCP tools. No recordings, transcripts, calendars or credentials are included; speech recognition comes from the shared transcription provider. The only model weights are a 4 MB sound classifier (YAMNet, Apache-2.0) for laughter markers.

`privacy: private` in `wizard.md` is a runtime promise: this app's recordings and transcripts are not readable by public agents.

## Install

Install **Recorder** from the Wizard Store, or with the App Manager:

    wam install humanitylabs-org/wizard-recorder

Every install setting is optional. Defaults point at the shared Transcriber app (`http://transcriber:8000/v1/audio/transcriptions`, model `Systran/faster-whisper-small`) and the owner-authenticated Wizard ingress. Add trusted hosts or origins only if your ingress needs them.

## Use

Recording starts from the Wizard recorder on your device; write notes during or after recording. Upload audio files through `POST /api/uploads`. The server accepts raw uploads up to 100 MiB and six hours, then decodes them into 30-second WAV chunks before using the same shared-transcription queue. Transcripts are searchable and exportable as Markdown; audio remains playable.

Plain notes and transcripts work without a notes model. Summaries and Ask use the Tinfoil key the install form already asks for (Live words key): the calls go through the live screen's Tinfoil SDK client, which checks the enclave before anything is sent, on a loopback route only the Recorder can open (wizard-recorder#46). An owner-set MEETINGS_LLM_URL (with MEETINGS_LLM_MODEL and MEETINGS_LLM_KEY) still wins; blank values count as unset. With neither, the summary says plainly that no summary model is set up and Ask returns 503 rather than pretending that a model ran. With the app switch `summary-policy` on (off by default; wizard-os#1389), the summary of a finished recording follows wizard-os `docs/SUMMARIZATION_POLICY.md` (`app/summary_policy.py`): one plain ask capped at 200 / 300 / 400 words by recording length, pinned to `MEETINGS_SUMMARY_MODEL` (default `glm-5-3`; `kimi-k3-1-pro` or `deepseek-v4-1-flash`), thinking on, 8K output budget, temperature 0, one retry then the fallback pin then a visible error, chunking only above 30K tokens, and decisions, ideas and action items as a second pass shown under the summary. With the app switch `speaker-labels` on (off by default; wizard-recorder#59), a recording whose audio was kept gets "Label speakers" in its ⋯ menu: NVIDIA's Nemotron 3 Diarization model runs on the box in NVIDIA's NeMo-Speech.cpp runtime (shipped in the image; the 107 MB model is downloaded once on first use, pinned and checked) and labels the transcript Speaker 1, Speaker 2… (Them 1, Them 2… on calls, Me unchanged), one job at a time at the lowest CPU priority, long recordings in 10-minute windows so it stays inside the app's 768 MB. Labels can be renamed per recording and switched back to the original; calls also get a numbers-only self-check (`app/speaker_labels.py`, API.md). Calendar, legacy Mizel.ai imports and Anarlog imports are intentionally empty in this portable package; the original host service stays unchanged.

## Interfaces and storage

- `GET /healthz`, `GET /openapi.json`.
- HTTP API documented in `openapi.json` and `API.md`.
- Stateless Streamable HTTP MCP at `/mcp`; six tools documented in `SKILL.md`.
- SQLite, notes, transcript segments and audio chunks under `/data`, mapped to this app's persistent app-data volume. No owner/home or secret mounts.
- Native bridge: existing `wizardNative.meetings` start/stop/on callback contract remains; start also receives the installed view's `apiBaseUrl`. The existing bridge is selected only when it declares `capabilities.apiBaseUrl=true`; older bridges use browser capture to keep this installed app separate from the host recorder. Device-native routing remains a separate capability check.
- Host and Origin fences: same-host browser origins are accepted, extra origins and an optional host allowlist can be configured; app requests cannot select arbitrary filesystem input or remote audio URLs.
- App Back is exposed as the shell's canonical `__wizardCloseOverlay` hook and the native `__wosNativeBack` hook; nested Back returns to the list and root Back is consumed.

## Build and test

    python3 scripts/check_release.py
    python3 -m pip install -r app/requirements.txt pytest
    python3 -m pytest tests -q
    docker build -t ghcr.io/humanitylabs-org/wizard-recorder-app:0.2.0 .
    python3 tests/smoke_container.py --image ghcr.io/humanitylabs-org/wizard-recorder-app:0.2.0 --context default

Release images (linux/amd64 and linux/arm64) are built by the `Build, test and publish image` workflow. Private data never belongs in git or an image.

## License

MIT. See `LICENSE`.

## Live screen

The full Recorder screen (live words while recording, Ask cards, live summary, playback, transcript and outline) is in
`live/` and is served by this app at `/live/`; opening the app's address goes there. It needs a live words key (`TINFOIL_API_KEY`) in the app settings; Ask cards also need the agent
endpoint and key. See `live/README.md`.

## Laughter in transcripts

Whisper drops laughter, so a joke reads as a flat statement. A small sound classifier runs next to
the speech model in Recorder's transcription step and writes "haha" (short laugh) or "hahaha" (longer) into the
transcript where people laughed (`app/laughter.py`). Model: Google's YAMNet AudioSet classifier, MediaPipe float32
TFLite (`app/models/yamnet.tflite`, Apache-2.0, sha256 `4d8b4a53…4c584faf`), run with LiteRT. A stretch with no laugh
sends the Transcriber exactly today's request. Test clips and how they were made: `tests/fixtures/laughter/`.
