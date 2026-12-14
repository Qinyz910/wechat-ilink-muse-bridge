# wechat-ilink-muse-bridge — production standalone daemon in a container.
# The session (login credential!) lives in the /data volume; never bake
# it into the image. First run: do the QR login once (see README),
# then start the daemon.
FROM python:3.12-slim

WORKDIR /app

COPY requirements.txt ./
RUN pip install --no-cache-dir -r requirements.txt

COPY ilink_core/ ./ilink_core/
COPY ilink.py daemon.py ./
RUN python3 -m compileall -q ilink_core ilink.py daemon.py

ENV PYTHONUNBUFFERED=1
ENV ILINK_DATA_DIR=/data
ENV ILINK_HOOK_STATE_DIR=/data/state
VOLUME ["/data"]

# Offline self-check: exit 0 (OK) or 1 (WARNINGS) stays healthy; exit 2 (BAD / no token) flags unhealthy.
HEALTHCHECK --interval=60s --timeout=10s --start-period=20s --retries=3 \
  CMD python3 -c "import subprocess, sys; rc = subprocess.run(['python3', 'ilink.py', 'health', '--offline'], stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL).returncode; sys.exit(0 if rc in (0, 1) else 1)"

# Default: echo demo. Override `command:` in compose (or `docker run ...
# python3 daemon.py --llm`) for the LLM handler.
CMD ["python3", "daemon.py", "--echo"]
