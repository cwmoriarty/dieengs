#!/bin/sh
# External signing command for FreeBSD `pkg repo ... signing_command:`
# Reads the SHA-256 hex digest from stdin and prints SIGNATURE / CERT / END.
set -eu

if [ -z "${REPO_SIGN_KEY:-}" ] || [ -z "${REPO_SIGN_PUB:-}" ]; then
    echo "REPO_SIGN_KEY and REPO_SIGN_PUB must be set" >&2
    exit 1
fi

IFS= read -r sum
if [ -z "${sum}" ]; then
    exit 1
fi

printf 'SIGNATURE\n'
printf '%s' "${sum}" | /usr/bin/openssl dgst -sign "${REPO_SIGN_KEY}" -sha256 -binary
printf '\nCERT\n'
cat "${REPO_SIGN_PUB}"
printf 'END\n'
