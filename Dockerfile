# The live screen (live/, issue #1) is a small Node service; only the Node binary and its two dependencies ship.
FROM mirror.gcr.io/library/node:22-bookworm-slim AS live
WORKDIR /live
COPY live/package.json live/package-lock.json ./
RUN npm ci --omit=dev --ignore-scripts --no-audit --no-fund

# Speaker labels (issue #59): NVIDIA's native NeMo-Speech.cpp runtime (CPU build, ~25 MB), checked against its
# published SHA-256. The diarization model is NOT in the image: it is downloaded once, when the owner first labels.
FROM mirror.gcr.io/library/python:3.12-slim AS nemo
ARG TARGETARCH
ARG NEMO_SPEECH_VERSION=0.3.1
RUN python - <<'PY'
import hashlib, os, tarfile, urllib.request
arch = {"amd64": "x86_64", "arm64": "aarch64"}[os.environ.get("TARGETARCH") or "amd64"]
sha = {"x86_64": "3613e32436ed8a760b6faafdb70121c53fe2a39341df33182fd946685d712e68",
       "aarch64": "8d419001d733b0bda8611b38be3f4db13df2efe01d7f56c9be75f140877afdb5"}[arch]
v = os.environ["NEMO_SPEECH_VERSION"]
name = f"nemo-speech-{v}-linux-{arch}-cpu"
data = urllib.request.urlopen(f"https://github.com/NVIDIA/NeMo-Speech.cpp/releases/download/v{v}/{name}.tar.gz").read()
assert hashlib.sha256(data).hexdigest() == sha, "nemo-speech download does not match its SHA-256"
open("/tmp/ns.tgz", "wb").write(data)
with tarfile.open("/tmp/ns.tgz") as t:
    t.extractall("/opt", filter="data")
os.rename(f"/opt/{name}", "/opt/nemo-speech")
PY

FROM mirror.gcr.io/library/python:3.12-slim
LABEL org.opencontainers.image.source="https://github.com/humanitylabs-org/wizard-recorder"
LABEL org.opencontainers.image.licenses="MIT"
ENV PYTHONDONTWRITEBYTECODE=1 PYTHONUNBUFFERED=1 MEETINGS_DATA=/data MIZEL_LIVE_DIR=/live
RUN apt-get update && apt-get install -y --no-install-recommends ffmpeg && rm -rf /var/lib/apt/lists/* \
 && useradd --uid 1000 --create-home recorder && mkdir -p /data && chown 1000:1000 /data
COPY app/requirements.txt /app/requirements.txt
RUN pip install --no-cache-dir -r /app/requirements.txt
COPY start.py /app/start.py
COPY app/server.py app/package_routes.py app/wizard_switches.py app/summary_policy.py app/live_screen.py app/audio_playback.py app/agent_delivery.py app/ready_extension.py app/laughter.py app/speaker_labels.py openapi.json /app/
COPY --from=nemo /opt/nemo-speech /opt/nemo-speech
COPY app/models /app/models
COPY ready /app/ready
COPY --from=live /usr/local/bin/node /usr/local/bin/node
COPY --from=live /live/node_modules /live/node_modules
COPY live/package.json live/server.mjs live/provider.js live/agent-router.mjs live/orb-authority.mjs live/orb-events.mjs live/owner-identity.mjs live/due-notify.mjs live/agent-auth.mjs /live/
COPY live/web /live/web
RUN chmod -R a+rX,go-w /app /live
USER 1000:1000
WORKDIR /app
EXPOSE 8080
HEALTHCHECK --interval=30s --timeout=3s --start-period=10s CMD ["python", "-c", "import urllib.request; urllib.request.urlopen('http://127.0.0.1:8080/healthz',timeout=2)"]
# Runtipi starts it as root with only CHOWN, SETUID and SETGID so start.py can fix /data, then drops to 1000.
CMD ["python", "/app/start.py"]
