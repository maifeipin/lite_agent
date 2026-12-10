# syntax=docker/dockerfile:1
FROM python:3.12-slim

ARG BUILD_SHA=docker
ARG REQUIREMENTS_FILE=dev/requirements/tier1.txt
ARG MAIL_PARSER_REPO=https://github.com/maifeipin/mail-statement-parser.git
ARG MAIL_PARSER_SHA=67e7640a17c77bb6b93e257927152bfc637c4064
ARG APP_UID=1000
ARG APP_GID=1000

ENV PYTHONDONTWRITEBYTECODE=1 \
    PYTHONUNBUFFERED=1 \
    TZ=Asia/Shanghai \
    LITE_AGENT_DATA_DIR=/app/data \
    LITE_AGENT_WEB_DIST_DIR=/app/web_dashboard_dist \
    MAIL_STATEMENT_PARSER_DIR=/app/vendor/mail-statement-parser

RUN apt-get update && apt-get install -y --no-install-recommends \
        ca-certificates \
        curl \
        git \
        sqlite3 \
        tzdata \
    && rm -rf /var/lib/apt/lists/* \
    && groupadd -g ${APP_GID} liteagent \
    && useradd -u ${APP_UID} -g ${APP_GID} -m -s /bin/bash liteagent

WORKDIR /app

COPY dev/requirements/ /app/dev/requirements/
RUN pip install --no-cache-dir -r "/app/${REQUIREMENTS_FILE}"

# 固定版本拉取 mail-statement-parser 并随主镜像交付，避免宿主机目录耦合
RUN mkdir -p /app/vendor \
    && git clone "${MAIL_PARSER_REPO}" /app/vendor/mail-statement-parser \
    && git -C /app/vendor/mail-statement-parser checkout --detach "${MAIL_PARSER_SHA}" \
    && test "$(git -C /app/vendor/mail-statement-parser rev-parse HEAD)" = "${MAIL_PARSER_SHA}" \
    && echo "${MAIL_PARSER_SHA}" > /app/vendor/mail-statement-parser/.pinned_sha \
    && rm -rf /app/vendor/mail-statement-parser/.git \
    && if [ -f /app/vendor/mail-statement-parser/requirements.txt ]; then \
         pip install --no-cache-dir -r /app/vendor/mail-statement-parser/requirements.txt; \
       fi

COPY main.py /app/main.py
COPY lite_agent/ /app/lite_agent/
COPY web_dashboard/ /app/web_dashboard/
COPY scripts/build_web_assets.py /app/scripts/build_web_assets.py

RUN mkdir -p /app/data/logs /app/conf.d /app/skills /app/vendor /app/web_dashboard_dist \
    && python /app/scripts/build_web_assets.py /app/web_dashboard_dist "${BUILD_SHA}" --src /app/web_dashboard \
    && chown -R ${APP_UID}:${APP_GID} /app

USER ${APP_UID}:${APP_GID}

EXPOSE 8887 8889

HEALTHCHECK --interval=30s --timeout=5s --start-period=20s --retries=3 \
    CMD curl -fsS http://127.0.0.1:8887/api/v1/health || curl -fsS http://127.0.0.1:8887/ || exit 1

ENTRYPOINT ["python", "/app/main.py"]
CMD ["--mode", "full"]
