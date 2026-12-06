# Media sandbox image (design 2026-12-05 section 2). ffmpeg + stdlib-only supervisor: no backend deps,
# no secrets. Same base digest as backend/Dockerfile so the ffmpeg build matches the in-process one
# (that equivalence is what the PCM-hash compatibility proof relies on).
FROM python:3.12-slim@sha256:a6e34c598f2467ed0e9a8d349809fcd8b5c603269512df273a0bb1784edc11b1
RUN apt-get update \
 && apt-get install -y --no-install-recommends ffmpeg \
 && rm -rf /var/lib/apt/lists/* \
 && useradd --uid 10001 --no-create-home --shell /usr/sbin/nologin sandbox
COPY supervisor.py /opt/supervisor.py
USER 10001:10001
ENTRYPOINT ["python3", "-I", "/opt/supervisor.py"]
