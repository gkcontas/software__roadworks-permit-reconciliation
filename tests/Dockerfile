FROM --platform=linux/amd64 ubuntu:24.04@sha256:c279a739b31ead4ebc3e9ce04937eb8b612799b52c26133eb3b4a056d08c31a6 AS inputs
COPY . /input/
RUN set -eu; \
    if [ -f /input/test.sh ]; then src=/input; else src=/input/tests; fi; \
    mkdir /selected; \
    cp "$src/test.sh" "$src/test_outputs.py" "$src/verifier_ref.py" "$src/packages.lock" /selected/; \
    tar -xzf "$src/street-manager-fixtures.tar.gz" -C /selected

FROM postgres:16-alpine@sha256:f2f98726820d0342055351c6e9d36e705f5bfffb3dd53ff556325114b08afb6d AS roots
FROM --platform=linux/amd64 ubuntu:24.04@sha256:c279a739b31ead4ebc3e9ce04937eb8b612799b52c26133eb3b4a056d08c31a6
COPY --from=roots /etc/ssl/certs/ca-certificates.crt /etc/ssl/certs/ca-certificates.crt
ENV DEBIAN_FRONTEND=noninteractive LANG=C.UTF-8 LC_ALL=C.UTF-8 PYTHONDONTWRITEBYTECODE=1
RUN rm -f /etc/apt/sources.list.d/* /etc/apt/sources.list \
 && echo 'deb [check-valid-until=no] https://snapshot.ubuntu.com/ubuntu/20261201T000000Z/ noble main universe' > /etc/apt/sources.list \
 && echo 'deb [check-valid-until=no] https://snapshot.ubuntu.com/ubuntu/20261201T000000Z/ noble-updates main universe' >> /etc/apt/sources.list \
 && apt-get -o Acquire::Retries=4 update \
 && apt-get -o Acquire::Retries=4 install -y --no-install-recommends python3 python3-pytest python3-psycopg2 postgresql-16 postgresql-client-16 \
 && rm -rf /var/lib/apt/lists/*

COPY --from=inputs /selected/packages.lock /opt/packages.lock
RUN dpkg-query -W > /tmp/installed && diff -u /opt/packages.lock /tmp/installed \
 && rm /tmp/installed && mkdir -p /app/output /logs/verifier
ARG VERIFIER_DIR=/tests
COPY --from=inputs /selected/ "${VERIFIER_DIR}/"
