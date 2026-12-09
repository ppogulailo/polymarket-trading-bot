FROM python:3.12-slim

ENV PYTHONDONTWRITEBYTECODE=1 PYTHONUNBUFFERED=1
WORKDIR /app

RUN useradd --create-home --uid 1000 bot
COPY pyproject.toml README.md ./
COPY src ./src
RUN pip install --no-cache-dir .

COPY config ./config
COPY tests ./tests
RUN pip install --no-cache-dir pytest && mkdir -p logs reports && chown -R bot:bot /app

USER bot
ENTRYPOINT ["pmbot"]
CMD ["simulate", "--seed", "42"]
