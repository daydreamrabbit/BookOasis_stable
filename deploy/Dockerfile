ARG KIWIKI_BASE_IMAGE=kiwiki-base
FROM ${KIWIKI_BASE_IMAGE}

WORKDIR /app
RUN --mount=type=bind,target=/tmp/app-source \
    cp -a --no-preserve=ownership /tmp/app-source/. /app/ \
    && rm -rf /app/repositories/mariadb /app/docker-entrypoint-initdb.d \
    && rm -f /app/tools/migrator_sqlite_to_mariadb.py /app/tools/repair_mariadb_admin.py \
        /app/tools/scanner/db_writer_mariadb.py \
    && mkdir -p /app/db /app/covers /app/cache /app/plugins /app/rclone

COPY deploy/requirements.txt /tmp/kiwiki-requirements.txt
RUN python -m pip install --no-cache-dir --only-binary=:all: -r /tmp/kiwiki-requirements.txt \
    && python -m pip check \
    && rm -f /tmp/kiwiki-requirements.txt

COPY --chmod=0755 deploy/app-entrypoint.sh /usr/local/bin/kiwiki-entrypoint
ARG KIWIKI_RELEASE_SHA=postgresql
ARG KIWIKI_RELEASE_SOURCE
ENV KIWIKI_RELEASE_SHA=$KIWIKI_RELEASE_SHA
LABEL org.opencontainers.image.title="Kiwiki PostgreSQL" \
    org.opencontainers.image.revision=$KIWIKI_RELEASE_SHA \
    org.opencontainers.image.source=$KIWIKI_RELEASE_SOURCE
EXPOSE 5930
STOPSIGNAL SIGTERM
ENTRYPOINT ["/usr/local/bin/kiwiki-entrypoint"]
CMD ["gunicorn", "--workers", "1", "--threads", "12", "--bind", "0.0.0.0:5930", "--timeout", "300", "--graceful-timeout", "15", "web_server:app"]
