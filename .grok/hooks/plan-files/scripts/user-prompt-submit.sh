#!/usr/bin/env bash
set -u
SCRIPTS=$(CDPATH= cd -P -- "$(dirname -- "${BASH_SOURCE[0]}")" && pwd)
exec bash "$SCRIPTS/../../../../skills/plan-files/scripts/python-launcher.sh" "$SCRIPTS/grok_adapter.py" UserPromptSubmit
