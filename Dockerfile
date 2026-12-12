FROM python:3.11-slim

ENV PYTHONDONTWRITEBYTECODE=1 \
    PYTHONUNBUFFERED=1 \
    PYTHONPATH=/app/src

WORKDIR /app

COPY pyproject.toml requirements.txt README.md ./
COPY src ./src
COPY tests ./tests
COPY docs ./docs

EXPOSE 18606

CMD ["python3", "-m", "gypsum_kettle.cli", "serve", "--host", "0.0.0.0", "--port", "18606"]
