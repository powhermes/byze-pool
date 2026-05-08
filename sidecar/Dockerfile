FROM python:3.12-slim

WORKDIR /app

COPY requirements.txt /app/requirements.txt
RUN pip install --no-cache-dir -r /app/requirements.txt

COPY app.py /app/app.py

EXPOSE 8085

CMD ["sh", "-c", "uvicorn app:app --host 0.0.0.0 --port 8085 --workers ${SIDECAR_WORKERS:-1} --limit-concurrency ${SIDECAR_LIMIT_CONCURRENCY:-64} --limit-max-requests ${SIDECAR_LIMIT_MAX_REQUESTS:-2000}"]
