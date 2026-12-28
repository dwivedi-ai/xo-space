#!/usr/bin/env bash
# Moved to app/agents/openclaw/setup.sh. Images and scripts made before the move still call this address.
exec bash "$(cd "$(dirname "${BASH_SOURCE[0]}")/../../.." && pwd)/app/agents/openclaw/setup.sh" "$@"
