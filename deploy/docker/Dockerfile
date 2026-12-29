# Optional Linux/Docker deployment (alternative to the native Windows setup).
FROM python:3.12-slim
ENV PYTHONDONTWRITEBYTECODE=1 PYTHONUNBUFFERED=1 HAMS_ENV=production HAMS_BIND_HOST=0.0.0.0
RUN apt-get update && apt-get install -y --no-install-recommends postgresql-client && rm -rf /var/lib/apt/lists/* \
    && useradd --create-home hams
WORKDIR /app
COPY requirements.txt .
RUN pip install --no-cache-dir -r requirements.txt
COPY app ./app
COPY migrations ./migrations
COPY wsgi.py serve.py ./
USER hams
EXPOSE 8000
CMD ["sh", "-c", "flask --app wsgi db upgrade && python serve.py"]
