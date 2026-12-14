FROM python:3.12-slim

ENV PYTHONUNBUFFERED=1 PYTHONDONTWRITEBYTECODE=1
WORKDIR /app
COPY requirements.txt .
RUN pip install --no-cache-dir -r requirements.txt
COPY confluxia/ confluxia/
COPY deployments/ deployments/
USER 10001:10001
CMD ["uvicorn", "confluxia.api:create_app", "--factory", "--host", "0.0.0.0", "--port", "8000"]
