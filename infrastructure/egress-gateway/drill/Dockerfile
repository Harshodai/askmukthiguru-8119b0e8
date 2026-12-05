# Drill-only tools image: fixture servers, test DNS, and the client module.
# Never deployed; built by backend/tests/integration/run_egress_drill_disposable.sh.
FROM python:3.12-slim
WORKDIR /drill
COPY fixtures.py dnsd.py egress_gateway_client.py /drill/
ENV PYTHONUNBUFFERED=1 PYTHONDONTWRITEBYTECODE=1 PYTHONPATH=/drill
