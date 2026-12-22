#!/bin/bash
# Private CA and server certificate for the swint API.
#   scripts/make-cert.sh <ip> <dir>
# Idempotent: keeps the CA, and reissues the server certificate only if it is missing, for another IP,
# or within 30 days of expiry. Clients need ca.crt (public); ca.key and server.key never leave the machine.
set -euo pipefail
IP=${1:?usage: make-cert.sh <ip> <dir>}
DIR=${2:?usage: make-cert.sh <ip> <dir>}
umask 077
mkdir -p "$DIR"
cd "$DIR"
EC="-newkey ec -pkeyopt ec_paramgen_curve:prime256v1 -nodes"

if [ ! -f ca.crt ]; then
  openssl req -x509 $EC -days 3650 -keyout ca.key -out ca.crt.new -config <(cat <<'CNF'
[req]
prompt = no
distinguished_name = dn
x509_extensions = ext
[dn]
CN = swint private CA
[ext]
basicConstraints = critical, CA:TRUE, pathlen:0
keyUsage = critical, keyCertSign, cRLSign
subjectKeyIdentifier = hash
CNF
) 2>/dev/null
  mv ca.crt.new ca.crt
fi

if [ -f server.key ] && [ -f server.crt ] \
  && openssl x509 -in server.crt -noout -checkend 2592000 >/dev/null \
  && openssl x509 -in server.crt -noout -checkip "$IP" | grep -q "does match" \
  && openssl verify -CAfile ca.crt server.crt >/dev/null 2>&1; then
  exit 0
fi
openssl req -new $EC -subj "/CN=$IP" -keyout server.key.new -out server.csr 2>/dev/null
openssl x509 -req -in server.csr -CA ca.crt -CAkey ca.key -set_serial "0x$(openssl rand -hex 16)" -days 397 \
  -out server.crt.new -extfile <(cat <<CNF
basicConstraints = critical, CA:FALSE
keyUsage = critical, digitalSignature
extendedKeyUsage = serverAuth
subjectAltName = IP:$IP
subjectKeyIdentifier = hash
authorityKeyIdentifier = keyid
CNF
) 2>/dev/null
rm server.csr
mv server.key.new server.key
mv server.crt.new server.crt
