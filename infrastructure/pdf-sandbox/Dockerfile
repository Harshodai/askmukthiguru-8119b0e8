# PDF parser sandbox (design 2026-12-05 section 5). Same base digest as the media sandbox and backend.
# Build context is the repo root (compose sets it): the parser is the backend's own module, copied
# in unchanged, so the sandbox and the in-process child parse can never drift apart.
FROM python:3.12-slim@sha256:a6e34c598f2467ed0e9a8d349809fcd8b5c603269512df273a0bb1784edc11b1
RUN pip install --no-cache-dir "pypdf==6.16.1" \
 && useradd --uid 10001 --no-create-home --shell /usr/sbin/nologin sandbox
COPY backend/ingest/canonical_pdf_intake.py /opt/canonical_pdf_intake.py
COPY infrastructure/pdf-sandbox/supervisor.py /opt/supervisor.py
USER 10001:10001
ENTRYPOINT ["python3", "-I", "/opt/supervisor.py"]
