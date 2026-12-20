FROM python:3.13-slim
WORKDIR /app
ENV PYTHONDONTWRITEBYTECODE=1 PYTHONUNBUFFERED=1
COPY . .
RUN python -m pip install --no-cache-dir --upgrade pip \
    && python -m pip install --no-cache-dir . --group dev
CMD ["python", "-m", "uvicorn", "verdict.api.app:create_default_app", "--factory", "--host", "0.0.0.0", "--port", "8080", "--no-access-log"]
