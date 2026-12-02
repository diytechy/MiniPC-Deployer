#!/usr/bin/env bash
# Preserve the dev-box entry point for the stack's shared literal .env reader.
# shellcheck source=../../stack/provision/envfile.sh
. "$(dirname "${BASH_SOURCE[0]}")/../../stack/provision/envfile.sh"
