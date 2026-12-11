# === BEGIN realm base (do not edit) ===
FROM --platform=linux/amd64 ubuntu:24.04

ENV DEBIAN_FRONTEND=noninteractive \
    LC_ALL=C.UTF-8 \
    LANG=C.UTF-8 \
    PYTHONDONTWRITEBYTECODE=1 \
    PYTHONUNBUFFERED=1

WORKDIR /app

RUN apt-get update \
 && apt-get install -y --no-install-recommends \
        ca-certificates curl git patch ripgrep fd-find jq \
        python3 python3-pytest \
 && rm -rf /var/lib/apt/lists/* \
 && ln -sf /usr/bin/fdfind /usr/local/bin/fd

RUN mkdir -p /app /logs/verifier
# === END realm base ===

RUN apt-get update \
 && apt-get install -y --no-install-recommends postgresql-16 postgresql-client-16 \
 && rm -rf /var/lib/apt/lists/* \
 && useradd --create-home --shell /bin/bash analyst \
 && mkdir -p /app/output \
 && chown analyst:analyst /app /app/output
ENV PATH="/usr/lib/postgresql/16/bin:${PATH}"
COPY roadworks /usr/local/bin/roadworks
COPY schema.sql incident.sql prepare.sh data/*.jsonl /seed/
RUN chmod 755 /usr/local/bin/roadworks \
 && runuser -u analyst -- env PATH="$PATH" bash /seed/prepare.sh \
 && rm -rf /seed
COPY --chmod=0755 entrypoint.sh /usr/local/bin/roadworks-entrypoint
ENTRYPOINT ["/usr/local/bin/roadworks-entrypoint"]
CMD ["sleep", "infinity"]
