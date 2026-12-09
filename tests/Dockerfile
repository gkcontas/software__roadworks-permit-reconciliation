FROM --platform=linux/amd64 ubuntu:24.04@sha256:c279a739b31ead4ebc3e9ce04937eb8b612799b52c26133eb3b4a056d08c31a6 AS verifier_inputs

COPY . /input/
RUN set -eu; \
    if [ -f /input/test.sh ]; then src=/input; else src=/input/tests; fi; \
    mkdir -p /selected/tests /selected/data; \
    install -m 0755 "$src/test.sh" /selected/tests/test.sh; \
    install -m 0644 "$src/test_outputs.py" /selected/tests/test_outputs.py; \
    install -m 0644 "$src/verifier_ref.py" /selected/tests/verifier_ref.py; \
    tar -xzf "$src/street-manager-fixtures.tar.gz" -C /selected/data

FROM FROM --platform=linux/amd64 ubuntu:24.04@sha256:c279a739b31ead4ebc3e9ce04937eb8b612799b52c26133eb3b4a056d08c31a6

ENV DEBIAN_FRONTEND=noninteractive \
    LC_ALL=C.UTF-8 \
    LANG=C.UTF-8 \
    PYTHONDONTWRITEBYTECODE=1 \
    PYTHONUNBUFFERED=1

RUN apt-get update \
 && apt-get install -y --no-install-recommends \
        python3 python3-pytest \
 && rm -rf /var/lib/apt/lists/*

RUN useradd --create-home --shell /bin/bash analyst \
 && mkdir -p /app/output /logs/verifier

ARG VERIFIER_DIR=/tests

COPY --from=verifier_inputs /selected/tests/ "${VERIFIER_DIR}/"
COPY --from=verifier_inputs /selected/data/ /app/environment/data/
