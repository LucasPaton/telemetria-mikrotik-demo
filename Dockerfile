# Uma imagem para os três serviços (simulador, coletor e API); o compose escolhe o comando.
FROM python:3.12-slim

ENV PYTHONDONTWRITEBYTECODE=1 PYTHONUNBUFFERED=1
WORKDIR /app

COPY pyproject.toml ./
COPY telemetria ./telemetria
RUN pip install --no-cache-dir ".[postgres]"

RUN useradd --create-home app
USER app

EXPOSE 8000
CMD ["uvicorn", "telemetria.api:create_app", "--factory", "--host", "0.0.0.0", "--port", "8000"]
