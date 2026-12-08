FROM --platform=linux/amd64 ubuntu:24.04 AS verifier_inputs
COPY . /input/
RUN set -eu; \
    if [ -f /input/test.sh ]; then src=/input; else src=/input/tests; fi; \
    mkdir -p /selected/tests /selected/data; \
    install -m 0755 "$src/test.sh" /selected/tests/test.sh; \
    install -m 0644 "$src/test_outputs.py" /selected/tests/test_outputs.py; \
    install -m 0644 "$src/verifier_ref.py" /selected/tests/verifier_ref.py; \
    tar -xzf "$src/street-manager-fixtures.tar.gz" -C /selected/data

FROM --platform=linux/amd64 ubuntu:24.04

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

# ARG defaults to /tests for standard builds; override to relocate the
# verifier install directory for platform compatibility.
ARG VERIFIER_DIR=/tests

# Inputs extracted in a separate stage so the final image
# receives only test scripts and fixture data.
COPY --from=verifier_inputs /selected/tests/ "${VERIFIER_DIR}/"
COPY --from=verifier_inputs /selected/data/ /app/environment/data/
