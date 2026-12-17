#!/usr/bin/env bash
# Azure tag-behavior test for OpenChargeback.
#
# Question: when a tag value changes mid-month, does usage from BEFORE the
# change keep the old value in the FOCUS export, or get rewritten?  Asked
# separately for an inherited RG tag, a plain resource tag, and a key set in
# both places.  Full walkthrough: docs/integrations/azure/tag-behavior-test.md
#
# Costs about $0.12/day (one Standard static public IP) plus pennies of storage.
# Run it early in a month: the before and after days must fall in the same month.
#
#   ./tag-behavior-test.sh preflight          # who am I, what can this subscription do
#   ./tag-behavior-test.sh setup              # scratch RG + tagged IP, storage, FOCUS export
#   ./tag-behavior-test.sh snapshot pre-flip  # after 2+ days of usage: run export, download
#   ./tag-behavior-test.sh flip               # change all three tags, record the time
#   ./tag-behavior-test.sh snapshot day-3     # 2-3 days later
#   ./tag-behavior-test.sh report             # the verdict
#   ./tag-behavior-test.sh teardown
#
# Settings (env vars; setup records them in ./.tagtest-state for later steps):
#   SUB       subscription id               (default: az account show)
#   LOCATION  region                        (default: eastus)
#   RG        test resource group           (default: rg-ocb-tagtest)
#   EXPORT_RG resource group for storage    (default: rg-ocb-tagtest-export)
#   SA        storage account name          (default: ocbtagtest + random suffix)
#   EXPORT    Cost Management export name   (default: ocb-tagtest-focus)
#   FOCUS_VERSION  dataset version          (default: 1.0r2)

set -euo pipefail

HERE="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
STATE="./.tagtest-state"
API="2026-06-01"   # Cost Management exports + settings.  FocusCost needs 2025-03-01 or later.
CONTAINER="focus"
ROOT="tagtest"

die() { echo "ERROR: $*" >&2; exit 1; }
say() { echo "== $*"; }

load_state() {
  # shellcheck disable=SC1090
  [ -f "$STATE" ] && . "$STATE"
  SUB="${SUB:-$(az account show --query id -o tsv)}"
  LOCATION="${LOCATION:-eastus}"
  RG="${RG:-rg-ocb-tagtest}"
  EXPORT_RG="${EXPORT_RG:-rg-ocb-tagtest-export}"
  SA="${SA:-ocbtagtest$(tr -dc 'a-z0-9' </dev/urandom | head -c 8)}"
  EXPORT="${EXPORT:-ocb-tagtest-focus}"
  FOCUS_VERSION="${FOCUS_VERSION:-1.0r2}"
  SCOPE="/subscriptions/$SUB"
}

save_state() {
  {
    for v in SUB LOCATION RG EXPORT_RG SA EXPORT FOCUS_VERSION SETUP_AT FLIP_AT; do
      [ -n "${!v:-}" ] && printf '%s=%q\n' "$v" "${!v}"
    done
  } > "$STATE"
}

inheritance_state() {
  az rest --method get \
    --url "https://management.azure.com$SCOPE/providers/Microsoft.CostManagement/settings/taginheritance?api-version=$API" \
    --query "properties.preferContainerTags" -o tsv 2>/dev/null && return 0
  echo "unknown (not set, or no permission to read it)"
}

cmd_preflight() {
  load_state
  say "Signed in as: $(az account show --query user.name -o tsv)"
  say "Subscription: $SUB ($(az account show --query name -o tsv))"
  local quota
  quota="$(az rest --method get --url "https://management.azure.com$SCOPE?api-version=2022-12-01" \
           --query subscriptionPolicies.quotaId -o tsv 2>/dev/null || echo unknown)"
  say "Offer (quotaId): $quota"
  case "$quota" in
    PayAsYouGo*|MSDN*|Sponsored*|AzureForStudents*|FreeTrial*)
      echo "   WARNING: FOCUS exports aren't available on pay-as-you-go (MOSP) and similar"
      echo "   individual offers.  Run this in an EA or MCA subscription." ;;
  esac
  say "Tag inheritance preferContainerTags: $(inheritance_state)"
  echo "   An empty or unknown value usually means inheritance is OFF.  Turning it on is a"
  echo "   separate step: ./tag-behavior-test.sh enable-inheritance  (read the doc first)."
  local today last
  today=$(date -u +%-d); last=$(date -u -d "$(date -u +%Y-%m-01) +1 month -1 day" +%-d)
  say "Days left in this month (UTC): $((last - today))"
  [ $((last - today)) -ge 8 ] || echo "   WARNING: under 8 days left.  Wait for the 6th: the test needs before and after in one month."
  [ "$today" -gt 5 ] || echo "   WARNING: days 1-5 carry a second daily run that refreshes LAST month.  Start on the 6th or later."
  say "Roles you hold on the subscription:"
  az role assignment list --assignee "$(az ad signed-in-user show --query id -o tsv 2>/dev/null || echo none)" \
    --scope "$SCOPE" --include-inherited --query "[].roleDefinitionName" -o tsv 2>/dev/null | sort -u | sed 's/^/   /' \
    || echo "   (couldn't list them)"
}

cmd_enable_inheritance() {
  load_state
  cat <<EOF
This turns on Cost Management tag inheritance for the WHOLE subscription $SUB:
every RG and subscription tag gets applied to every child resource's usage
records for the current month, within 8-24 hours.  Precedence stays at the
default (the resource's own tag wins).  If OCB already bills this subscription,
the current month's attribution may change.
EOF
  read -r -p "Type the subscription id to confirm: " ok
  [ "$ok" = "$SUB" ] || die "not confirmed"
  az rest --method put \
    --url "https://management.azure.com$SCOPE/providers/Microsoft.CostManagement/settings/taginheritance?api-version=$API" \
    --body '{"kind":"taginheritance","properties":{"preferContainerTags":false}}' >/dev/null
  say "Requested.  Check it with: ./tag-behavior-test.sh preflight"
}

cmd_setup() {
  load_state
  # shellcheck disable=SC2034  # read by save_state via ${!v}
  SETUP_AT="$(date -u +%Y-%m-%dT%H:%M:%SZ)"
  save_state
  say "Resource provider for exports"
  az provider register --namespace Microsoft.CostManagementExports --wait >/dev/null

  say "Test RG $RG: ocb_test_inherit=before, ocb_test_both=rg-before"
  az group create -n "$RG" -l "$LOCATION" \
    --tags ocb_test_inherit=before ocb_test_both=rg-before ocb_test_purpose=tag-behavior-test >/dev/null

  say "Public IP (bills hourly): ocb_test_direct=before, ocb_test_both=res-before"
  az network public-ip create -g "$RG" -n pip-ocb-tagtest -l "$LOCATION" \
    --sku Standard --allocation-method Static \
    --tags ocb_test_direct=before ocb_test_both=res-before >/dev/null

  say "Storage for the export, in its own RG so it stays out of the test's rows"
  az group create -n "$EXPORT_RG" -l "$LOCATION" --tags ocb_test_purpose=tag-behavior-test-export >/dev/null
  az storage account create -g "$EXPORT_RG" -n "$SA" -l "$LOCATION" \
    --sku Standard_LRS --kind StorageV2 --min-tls-version TLS1_2 --allow-blob-public-access false >/dev/null
  local sa_id me
  sa_id="$(az storage account show -g "$EXPORT_RG" -n "$SA" --query id -o tsv)"
  me="$(az ad signed-in-user show --query id -o tsv)"
  # Owner/Contributor don't include blob DATA access.  'snapshot' downloads with
  # --auth-mode login, so the caller needs a data role on the account.
  az role assignment create --assignee "$me" --role "Storage Blob Data Reader" --scope "$sa_id" >/dev/null \
    || echo "   Couldn't grant Storage Blob Data Reader; ask an Owner (see the doc)."

  say "FOCUS export $EXPORT (daily, month-to-date, dataset $FOCUS_VERSION)"
  local from to
  from="$(date -u -d '+10 minutes' +%Y-%m-%dT%H:%M:%SZ)"
  to="$(date -u -d '+60 days' +%Y-%m-%dT%H:%M:%SZ)"
  az rest --method put \
    --url "https://management.azure.com$SCOPE/providers/Microsoft.CostManagement/exports/$EXPORT?api-version=$API" \
    --body "$(cat <<JSON
{
  "identity": {"type": "SystemAssigned"},
  "location": "global",
  "properties": {
    "definition": {
      "type": "FocusCost",
      "timeframe": "MonthToDate",
      "dataSet": {"granularity": "Daily", "configuration": {"dataVersion": "$FOCUS_VERSION"}}
    },
    "deliveryInfo": {"destination": {
      "type": "AzureBlob", "resourceId": "$sa_id",
      "container": "$CONTAINER", "rootFolderPath": "$ROOT"
    }},
    "format": "Csv",
    "compressionMode": "gzip",
    "dataOverwriteBehavior": "CreateNewReport",
    "partitionData": true,
    "schedule": {"recurrence": "Daily", "status": "Active",
                 "recurrencePeriod": {"from": "$from", "to": "$to"}}
  }
}
JSON
)" >/dev/null

  # Over REST nobody grants the export's managed identity write access (the
  # portal does it for you).  Without this, runs fail to write.
  local principal
  principal="$(az rest --method get \
    --url "https://management.azure.com$SCOPE/providers/Microsoft.CostManagement/exports/$EXPORT?api-version=$API" \
    --query identity.principalId -o tsv)"
  # Scoped to the (scratch) account: the export creates the container on its
  # first run, and a role can't be scoped to a container that doesn't exist yet.
  az role assignment create --assignee-object-id "$principal" --assignee-principal-type ServicePrincipal \
    --role "Storage Blob Data Contributor" --scope "$sa_id" >/dev/null \
    || echo "   Couldn't grant the export's identity Storage Blob Data Contributor; ask an Owner (see the doc)."
  say "Done.  Usage needs ~2 days to show up.  Then: ./tag-behavior-test.sh snapshot pre-flip"
  say "State saved to $STATE (keep it; later steps read it)."
}

cmd_snapshot() {
  load_state
  local name="${1:-}"; [ -n "$name" ] || die "usage: snapshot NAME   (e.g. pre-flip, day-3)"
  local dest="snapshots/$name"; [ ! -e "$dest" ] || die "$dest already exists"
  if [ "${SKIP_RUN:-0}" != 1 ]; then
    say "Running the export now (Azure says data lands within about 4 hours)"
    az rest --method post \
      --url "https://management.azure.com$SCOPE/providers/Microsoft.CostManagement/exports/$EXPORT/run?api-version=$API" >/dev/null
    echo "   Re-run with SKIP_RUN=1 once the new run shows up, to download without triggering another."
    echo "   Waiting for a run newer than now..."
  fi
  local since newest
  since="$(date -u -d '-5 minutes' +%Y-%m-%dT%H:%M:%SZ)"
  [ "${SKIP_RUN:-0}" = 1 ] && since="1970-01-01T00:00:00Z"
  for _ in $(seq 1 48); do
    # JMESPath can't order strings, so the "newer than" test happens here: ISO
    # timestamps compare correctly as text down to the second.
    newest="$(az storage blob list --auth-mode login --account-name "$SA" -c "$CONTAINER" \
      --prefix "$ROOT/$EXPORT/" \
      --query "[?ends_with(name, 'manifest.json')].[properties.lastModified, name]" -o tsv 2>/dev/null \
      | awk -v since="${since%Z}" 'substr($1,1,19) > substr(since,1,19)' | sort | tail -n1 | cut -f2 || true)"
    [ -n "$newest" ] && break
    sleep 300
  done
  [ -n "$newest" ] || die "no new export run after 4 hours.  Check the export's run history in the portal."
  local run_dir="${newest%/*}"
  say "Downloading $run_dir -> $dest"
  mkdir -p "$dest"
  az storage blob download-batch --auth-mode login --account-name "$SA" -s "$CONTAINER" \
    --pattern "$run_dir/*" -d "$dest" >/dev/null
  date -u +%Y-%m-%dT%H:%M:%SZ > "$dest/.taken_at"
  say "$(find "$dest" -name '*.csv*' | wc -l) data file(s) saved."
}

cmd_flip() {
  load_state
  [ -z "${FLIP_AT:-}" ] || die "already flipped at $FLIP_AT"
  ls -d snapshots/* >/dev/null 2>&1 || echo "   NOTE: no snapshot yet.  Take 'snapshot pre-flip' first; it's the baseline."
  say "RG: ocb_test_inherit=after, ocb_test_both=rg-after"
  az group update -n "$RG" --set tags.ocb_test_inherit=after tags.ocb_test_both=rg-after >/dev/null
  say "IP: ocb_test_direct=after, ocb_test_both=res-after"
  az network public-ip update -g "$RG" -n pip-ocb-tagtest \
    --set tags.ocb_test_direct=after tags.ocb_test_both=res-after >/dev/null
  FLIP_AT="$(date -u +%Y-%m-%dT%H:%M:%SZ)"
  save_state
  say "Flipped at $FLIP_AT.  Wait 2-3 days, then: ./tag-behavior-test.sh snapshot day-3"
}

cmd_report() {
  load_state
  [ -n "${FLIP_AT:-}" ] || die "no flip recorded in $STATE"
  # Oldest snapshot first: that's the before/after comparison the reader makes.
  mapfile -t snaps < <(for d in snapshots/*/; do echo "$(cat "$d/.taken_at") ${d%/}"; done | sort | cut -d' ' -f2)
  [ "${#snaps[@]}" -ge 1 ] || die "no snapshots"
  python3 "$HERE/focus_tag_report.py" --rg "$RG" --flip "$FLIP_AT" "${snaps[@]}"
}

cmd_teardown() {
  load_state
  say "Deleting export $EXPORT"
  az rest --method delete \
    --url "https://management.azure.com$SCOPE/providers/Microsoft.CostManagement/exports/$EXPORT?api-version=$API" >/dev/null || true
  say "Deleting $RG and $EXPORT_RG (keep snapshots/ locally)"
  az group delete -n "$RG" --yes --no-wait
  az group delete -n "$EXPORT_RG" --yes --no-wait
  echo "   Tag inheritance was left as it is.  Turn it off yourself if you only enabled it for this test."
}

case "${1:-}" in
  preflight) cmd_preflight ;;
  enable-inheritance) cmd_enable_inheritance ;;
  setup) cmd_setup ;;
  snapshot) shift; cmd_snapshot "$@" ;;
  flip) cmd_flip ;;
  report) cmd_report ;;
  teardown) cmd_teardown ;;
  *) sed -n '2,30p' "$0"; exit 2 ;;
esac
