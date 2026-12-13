#!/usr/bin/env bash
# Download the certificate chain and CRL for bambu-signer's plugin key, as
# described in the Bootstrapping section of https://github.com/Aptimex/bambu-signer
# Writes chain.pem and crl.pem to the current directory. Requires curl and jq.
set -euo pipefail

URL="https://api.bambulab.com/v1/iot-service/api/user/applications/GLOF3813734089-c0cf542a0000/status"

response="$(curl -fsS "$URL")"

# "cert" is the full chain (leaf + intermediate + root); "crl" is a list of CRLs.
jq -er '.cert' <<<"$response" > chain.pem
jq -er '.crl | join("\n")' <<<"$response" > crl.pem

echo "success"
