#!/bin/bash
# Only for a machine set up with install-native.sh (elsewhere: docs/development.md). Run the server tests against the
# swint_test database. sudo scripts/test-server.sh
set -euo pipefail
set -a; . /etc/swint/env; set +a
cd /opt/swint/server
# passed through the environment, not argv, so the passwords never show in the process list
export SWINT_OWNER_DSN="$SWINT_TEST_OWNER_DSN" SWINT_APP_DSN="$SWINT_TEST_APP_DSN"
exec sudo -u swint --preserve-env=SWINT_OWNER_DSN,SWINT_APP_DSN,SWINT_APP_PASSWORD \
  /opt/swint/venv/bin/python -m pytest -q -p no:cacheprovider tests "$@"
