#!/bin/sh
# Generate .env with random database passwords. Prints nothing secret.
set -eu
cd "$(dirname "$0")/.."
[ -f .env ] && { echo ".env exists; leaving it alone"; exit 0; }
umask 077
{
  echo "POSTGRES_PASSWORD=$(openssl rand -hex 24)"
  echo "SWINT_APP_PASSWORD=$(openssl rand -hex 24)"
} > .env
echo "wrote .env (mode 600)"
