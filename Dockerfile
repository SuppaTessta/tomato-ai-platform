# One image for all Python services. docker-compose.yml picks which program
# each container runs, so the shared code (providers, db, config) is built once.
FROM python:3.13-slim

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
