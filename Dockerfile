FROM python:3.12-slim
WORKDIR /app
COPY requirements.txt .
RUN pip install --no-cache-dir -r requirements.txt
COPY src ./src
ENV PYTHONPATH=/app/src
RUN useradd --create-home app
USER app
# Worker processes come from WEB_CONCURRENCY (read by uvicorn; set in docker-compose.yml)
CMD ["uvicorn", "seatbooking.api:app", "--host", "0.0.0.0", "--port", "8000"]
