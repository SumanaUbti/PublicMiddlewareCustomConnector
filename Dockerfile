FROM mcr.microsoft.com/playwright/python:v1.57.0-noble
WORKDIR /app
COPY middleware/requirements.txt .
RUN pip install --no-cache-dir -r requirements.txt
COPY middleware/ .
ENV PORT=10000 MAX_BROWSERS=1 DEFAULT_TIMEOUT_SEC=90
CMD ["sh", "-c", "uvicorn app:app --host 0.0.0.0 --port ${PORT}"]
