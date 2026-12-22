#!/bin/bash
# Install the swint service directly on Ubuntu 22.04: Postgres, a venv, and a systemd unit. For our own development
# machine, and tried only there: to run the server elsewhere, see docs/development.md and server/Dockerfile.
#   sudo scripts/install-native.sh <bind-ip>
# It can be run again. Secrets are generated into /etc/swint/env (root, mode 600) and never printed.
# Two databases: swint (the service) and swint_test (for the server tests).
set -euo pipefail
BIND=${1:?usage: install-native.sh <bind-ip>}
SRC=$(cd "$(dirname "$0")/.." && pwd)
cd /  # the postgres user cannot read the checkout
export DEBIAN_FRONTEND=noninteractive

apt-get -o DPkg::Lock::Timeout=900 install -y -q postgresql python3-venv openssl >/dev/null

id swint >/dev/null 2>&1 || useradd --system --home /opt/swint --shell /usr/sbin/nologin swint
install -d -o root -g root -m 755 /opt/swint
install -d -o root -g root -m 700 /etc/swint

if [ ! -f /etc/swint/env ]; then
  umask 077
  OWNER_PW=$(openssl rand -hex 24); APP_PW=$(openssl rand -hex 24)
  cat > /etc/swint/env <<EOF
SWINT_OWNER_PASSWORD=$OWNER_PW
SWINT_APP_PASSWORD=$APP_PW
SWINT_OWNER_DSN=postgresql://swint:$OWNER_PW@127.0.0.1:5432/swint
SWINT_APP_DSN=postgresql://swint_app:$APP_PW@127.0.0.1:5432/swint
SWINT_TEST_OWNER_DSN=postgresql://swint:$OWNER_PW@127.0.0.1:5432/swint_test
SWINT_TEST_APP_DSN=postgresql://swint_app:$APP_PW@127.0.0.1:5432/swint_test
SWINT_BIND=$BIND
EOF
  umask 022
fi
set -a; . /etc/swint/env; set +a

# HTTPS only: a private CA signs the server certificate; clients are given ca.crt (public)
"$SRC/scripts/make-cert.sh" "$SWINT_BIND" /etc/swint/tls

# owner role: owns the schema, creates swint_app, bypasses row-level security (for key lookup and admin)
# (the password goes in on stdin, not argv, so it never shows in the process list)
{ printf "\\set pw '%s'\n" "$SWINT_OWNER_PASSWORD"; cat <<'SQL'
select format('create role swint login createrole bypassrls password %L', :'pw') where not exists (select 1 from pg_roles where rolname = 'swint') \gexec
select format('alter role swint login createrole bypassrls password %L', :'pw') \gexec
select 'create database swint owner swint' where not exists (select 1 from pg_database where datname = 'swint') \gexec
select 'create database swint_test owner swint' where not exists (select 1 from pg_database where datname = 'swint_test') \gexec
SQL
} | sudo -u postgres psql -qv ON_ERROR_STOP=1
for d in swint swint_test; do sudo -u postgres psql -q -d $d -c "create extension if not exists pgcrypto" ; done

# code + venv
rsync -a --delete --exclude __pycache__ "$SRC/server/" /opt/swint/server/
[ -d /opt/swint/venv ] || python3 -m venv /opt/swint/venv
/opt/swint/venv/bin/pip install -q --upgrade pip
/opt/swint/venv/bin/pip install -q -r /opt/swint/server/requirements-dev.txt
chown -R root:root /opt/swint
install -m 644 /etc/swint/tls/ca.crt /opt/swint/ca.crt

cat > /etc/systemd/system/swint-api.service <<EOF
[Unit]
Description=swint API
After=postgresql.service
Requires=postgresql.service

[Service]
User=swint
Group=swint
EnvironmentFile=/etc/swint/env
LoadCredential=tls.crt:/etc/swint/tls/server.crt
LoadCredential=tls.key:/etc/swint/tls/server.key
WorkingDirectory=/opt/swint/server
ExecStart=/opt/swint/venv/bin/uvicorn swint_server.app:app --host \${SWINT_BIND} --port 8443 --ssl-certfile \${CREDENTIALS_DIRECTORY}/tls.crt --ssl-keyfile \${CREDENTIALS_DIRECTORY}/tls.key
Restart=on-failure
NoNewPrivileges=yes
ProtectSystem=strict
ProtectHome=yes
PrivateTmp=yes
PrivateDevices=yes
ProtectKernelTunables=yes
ProtectControlGroups=yes
RestrictSUIDSGID=yes

[Install]
WantedBy=multi-user.target
EOF
systemctl daemon-reload
systemctl enable -q swint-api
systemctl restart swint-api
curl -sS -o /dev/null --fail --cacert /opt/swint/ca.crt --retry 30 --retry-delay 1 --retry-connrefused --max-time 60 \
  "https://$SWINT_BIND:8443/healthz" 2>/dev/null || { echo "swint-api did not come up; see journalctl -u swint-api" >&2; exit 1; }
echo "swint-api healthy at https://$SWINT_BIND:8443 (clients need /opt/swint/ca.crt)"
