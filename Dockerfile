# One image for all Python services. docker-compose.yml picks which program
# each container runs, so the shared code (providers, db, config) is built once.
FROM python:3.13-slim AS app

WORKDIR /app
ENV PYTHONDONTWRITEBYTECODE=1 PYTHONUNBUFFERED=1

# Install libraries first, in their own layer. Docker caches layers, so a code
# change doesn't re-download every library.
COPY requirements.txt .
RUN pip install --no-cache-dir -r requirements.txt

COPY tomato ./tomato
COPY db ./db

# Don't run as root inside the container: if someone broke into the app, they
# would only get a powerless user.
RUN useradd --create-home appuser
USER appuser


# ---------- Everything in one container, for one small server (see deploy/onebox.sh) ----------
# The same image plus Postgres and Redis. It stands last on purpose: a host like Railway builds the
# last part of this file if nobody tells it otherwise. docker-compose.yml asks for the part "app".
FROM app AS onebox
USER root
ARG POSTGRES=17
RUN apt-get update \
    && apt-get install -y --no-install-recommends "postgresql-$POSTGRES-pgvector" redis-server \
    && rm -rf /var/lib/apt/lists/* /var/lib/postgresql/*
COPY deploy/onebox.sh ./
# What visitors and the hackathon's tests need. Secrets (AI keys, ADMIN_TOKEN) come from the host's settings.
# EXAMPLES_PER_HOUR: four example teams ask a few real questions, about a rupee a day (workers/examples.py).
ENV EVAL_HOOKS_ENABLED=true GUEST_LOGIN=true EXAMPLES_PER_HOUR=8
EXPOSE 8080
# Starts as root, because only root can prepare the disk. The programs themselves run as powerless users.
CMD ["bash", "onebox.sh"]
