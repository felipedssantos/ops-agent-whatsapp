# Build context: ./services (precisa de api/app/domain/state_machine.py).
FROM python:3.12-slim

WORKDIR /app

COPY worker/requirements.txt .
RUN pip install --no-cache-dir -r requirements.txt

COPY api/app/domain ./app/domain
COPY worker/worker ./worker
COPY worker/tests ./tests
COPY worker/pytest.ini ./pytest.ini

ENV PYTHONPATH=/app

CMD ["python", "-m", "worker.consumer"]
