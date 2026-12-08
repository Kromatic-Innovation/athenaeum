#!/usr/bin/env bash
# deploy-extras.sh — the ONE default for the pip extras athenaeum's deploy
# installs (athenaeum#3748).
#
# Sourced by scripts/deploy-guard.sh (venv refresh and rebuild) and
# scripts/deploy-sync.sh (reinstall step), so the two cannot drift apart.
# Each script still lets ATHENAEUM_DEPLOY_EXTRAS replace this default
# exactly; this file only says what an unset ATHENAEUM_DEPLOY_EXTRAS means.
#
#   mcp      the MCP server (`athenaeum serve`)
#   vector   the librarian's vector search
#   witness  the `athenaeum-witness` command (the separate athenaeum-witness
#            distribution, with its `anchor` extra). Installing it does NOT
#            turn the witness ledger on: that stays off by default
#            (ATHENAEUM_WITNESS_LEDGER_ENABLED / its config key are unchanged).
#
# This is the deploy's default only. `witness` stays an opt-in extra for
# anyone installing the package (see pyproject.toml).

# Echo the default extras list, comma-separated, no brackets.
athenaeum_default_deploy_extras() { printf '%s' 'mcp,vector,witness'; }
