# Egress gateway image. Build context must contain gateway.py AND a copy of
# backend/services/egress_policy.py (copied, not forked: the drill script stages
# it). Stdlib only, so no pip step and nothing to supply-chain.
FROM python:3.12-slim
WORKDIR /app
COPY egress_policy.py gateway.py /app/
# Non-root, no write access needed: pair with read_only + cap_drop ALL in compose.
USER 10002:10002
ENV PYTHONUNBUFFERED=1 PYTHONDONTWRITEBYTECODE=1
EXPOSE 3128
CMD ["python", "/app/gateway.py"]
