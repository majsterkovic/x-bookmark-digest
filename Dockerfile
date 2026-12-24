FROM python:3.12-slim

ENV PYTHONDONTWRITEBYTECODE=1 \
    PYTHONUNBUFFERED=1 \
    XBD_DATA_DIR=/data \
    XBD_READER_ENABLED=false

RUN groupadd --gid 10001 xbd \
    && useradd --uid 10001 --gid 10001 --create-home --shell /usr/sbin/nologin xbd \
    && mkdir -p /data \
    && chown 10001:10001 /data

WORKDIR /app
COPY pyproject.toml README.md LICENSE ./
COPY src ./src

RUN pip install --no-cache-dir .

USER 10001:10001
VOLUME ["/data"]

ENTRYPOINT ["xbd"]
CMD ["status", "--json"]
