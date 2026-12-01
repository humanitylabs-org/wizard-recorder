# Laughter test clips (issue 34)

Synthetic clips, no private recording. Built by `make_clips.py` (run in a python:3.12-slim container with
`ffmpeg` and `espeak-ng`, the Commons files in `/w/src`, output in `/w/clips`; then converted to FLAC).

- Speech: two espeak-ng voices (`en-us+m3`, `en-gb+f4`), so two people talk.
- Laughter: Wikimedia Commons `File:Laughter(s).ogg`, CC0.
- Coughs: Commons `File:Short coughs.ogg` and `File:Cough 1.ogg`, public domain.
- Background noise: Commons `File:Water over rocks as tide recedes.ogg`, public domain.

| Clip | What is in it (`*.truth.json`, seconds) |
|---|---|
| `two_people_laughing` | a short laugh after a sentence, a laugh mid-sentence, a long laugh, then a cough (no laugh) |
| `laughter_only` | 4.3 s of laughter, no words |
| `no_laughter` | two people talking over water noise with a cough |

`*.transcriber.json` is what the box's Transcriber (speaches 0.9.0-rc.3-cpu, `Systran/faster-whisper-small`) answered
for each clip with word timings, so tests replay the real transcriber.
