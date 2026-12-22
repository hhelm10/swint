# The key service (docs/stored-keys.md). Build it from the root of the repository, as it uses the client's
# checks of signatures:
#   docker build -f keyservice/Dockerfile .
# It must have no public address. Needs a volume at /data, and as variables:
#   SWINT_KEYS_SECRET_A  64 hex digits, sealed. Without it no stored key can be opened, by anybody
#   SWINT_KEYS_SECRET_B  the place for the next one, and SWINT_KEYS_SECRET_USE says which counts: A (unless set) or B
#   SWINT_KEYS_TOKEN   shared with the API only
#   SWINT_KEYS_PINS    the pin of the console's control key, as for a runner
#   SWINT_KEYS_PEOPLE  the accounts that may store keys
FROM python:3.12-slim
ENV PYTHONUNBUFFERED=1 PYTHONDONTWRITEBYTECODE=1 PYTHONPATH=/app
WORKDIR /app
COPY keyservice/requirements.txt ./
RUN pip install --no-cache-dir -r requirements.txt
COPY client/swint ./swint
COPY keyservice/swint_keys ./swint_keys
ENV PORT=8080
# an empty --host listens on IPv4 and IPv6, which a private network may need.
# No access log: there is nothing to see in it
CMD ["sh", "-c", "exec uvicorn --factory swint_keys.app:app --host '' --port \"$PORT\" --no-server-header --no-access-log"]
