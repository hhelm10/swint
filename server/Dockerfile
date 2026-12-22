# The swint API. Serves plain HTTP on $PORT: put it behind something that does HTTPS.
# Needs, as variables:
#   SWINT_APP_DSN        postgresql://swint_app:...  the only one the API itself gets to see
#   SWINT_APP_PASSWORD   the same password; migrations set it on swint_app
#   SWINT_POSITIONS_PASSWORD  only with the positions worker (workers/positions): migrations set it on swint_positions
#   SWINT_OWNER_DSN      postgresql://swint:...      for migrations and the admin CLI
#   SWINT_PROXY          the private range that the edge calls from, such as 10.0.0.0/8. Without it everybody shares
#                        one limit of logins
#   SWINT_IP_HEADER      the header in which the edge says who is calling (X-Real-IP)
#   GOOGLE_CLIENT_ID     the console's Google client, not secret. Without it nobody can sign in to a console
#   SWINT_SUPERUSER_DSN  first start on a new database server only, to create the two above; then remove it
FROM python:3.12-slim
ENV PYTHONUNBUFFERED=1 PYTHONDONTWRITEBYTECODE=1
RUN useradd --create-home --uid 10001 swint
WORKDIR /app
ARG REQUIREMENTS=requirements.txt
COPY requirements*.txt ./
RUN pip install --no-cache-dir -r $REQUIREMENTS
COPY swint_server ./swint_server
USER swint
ENV PORT=8080
EXPOSE 8080
# live streams stay open for minutes, so stopping doesn't wait for them. An empty --host listens on IPv4 and IPv6;
# exec so that the server gets the stop signal
CMD ["sh", "-c", "exec python -m swint_server.bootstrap uvicorn swint_server.app:app --host '' --port \"$PORT\" --no-server-header --timeout-graceful-shutdown 5"]
