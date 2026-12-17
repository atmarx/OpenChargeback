#!/usr/bin/env bash
# AWS tag-behavior test for OpenChargeback.
#
# Two questions, settled with your own account's data:
#   1. When a resource tag's VALUE changes mid-month, does usage from before the
#      change keep the old value in the FOCUS export, or get rewritten?
#   2. How does AWS write the FOCUS Tags column into a CSV cell, and are user
#      tag keys bare (ocb_test_direct) or prefixed (user:ocb_test_direct)?
#      AWS doesn't document either, and OCB reads that cell as JSON with bare keys.
# Full walkthrough: docs/integrations/aws/tag-behavior-test.md
#
# Costs about $1 a week (one idle Elastic IP, one 10 GiB gp3 volume), plus S3.
# Run it with 8+ days left in a month: before and after must be in one month.
#
#   ./tag-behavior-test.sh preflight          # account type, region, FOCUS export quota
#   ./tag-behavior-test.sh setup              # bucket + policy, FOCUS 1.2 export, volume + EIP
#   ./tag-behavior-test.sh activate           # day 1: activate ocb_test_direct (cost allocation tag)
#   ./tag-behavior-test.sh snapshot pre-flip  # day 4+: download the newest export execution
#   ./tag-behavior-test.sh flip               # change the tag to "after", record the time
#   ./tag-behavior-test.sh snapshot day-3     # 2-3 days later
#   ./tag-behavior-test.sh report             # the verdict, plus the raw Tags-cell diagnostic
#   ./tag-behavior-test.sh teardown resources # stop spending; keep the export for the recheck
#   ./tag-behavior-test.sh snapshot post-close  # ~15 days after month end (AWS restates)
#   ./tag-behavior-test.sh teardown all
#
# Must run in the management account (or a standalone account): only it can
# activate cost allocation tags.  Data Exports lives in us-east-1.

set -euo pipefail

HERE="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
STATE="./.tagtest-state-aws"
REGION="us-east-1"
AZ="us-east-1a"
KEY="ocb_test_direct"
PREFIX="tagtest"
EXPORT_NAME="ocb-tagtest"

die() { echo "ERROR: $*" >&2; exit 1; }
say() { echo "== $*"; }
aws_() { aws --region "$REGION" "$@"; }

load_state() {
  # shellcheck disable=SC1090
  [ -f "$STATE" ] && . "$STATE"
  ACCT="${ACCT:-$(aws_ sts get-caller-identity --query Account --output text)}"
  BUCKET="${BUCKET:-ocb-tagtest-$ACCT}"
}

save_state() {
  {
    for v in ACCT BUCKET EXPORT_ARN VOL EIP SETUP_AT FLIP_AT; do
      [ -n "${!v:-}" ] && printf '%s=%q\n' "$v" "${!v}"
    done
  } > "$STATE"
}

cmd_preflight() {
  load_state
  say "Caller: $(aws_ sts get-caller-identity --query Arn --output text)"
  say "Account: $ACCT"
  local mgmt
  if mgmt="$(aws_ organizations describe-organization --query Organization.MasterAccountId --output text 2>/dev/null)"; then
    if [ "$mgmt" = "$ACCT" ]; then
      say "Organization: this is the management account.  Good."
    else
      echo "   WARNING: this is a MEMBER account (management is $mgmt).  Members can't activate"
      echo "   cost allocation tags, and their export sees only their own usage.  Run it in $mgmt."
    fi
  else
    say "Organization: none visible (standalone account, or no organizations:Describe* permission)."
  fi
  say "Region for Data Exports and Cost Explorer: $REGION (Data Exports is us-east-1 only)"
  local n=0 arn
  for arn in $(aws_ bcm-data-exports list-exports --query 'Exports[].ExportArn' --output text 2>/dev/null); do
    if aws_ bcm-data-exports get-export --export-arn "$arn" \
         --query Export.DataQuery.QueryStatement --output text | grep -q FOCUS_1_2_AWS; then
      n=$((n + 1))
    fi
  done
  say "FOCUS 1.2 exports in this account: $n of the 2 allowed"
  [ "$n" -lt 2 ] || echo "   WARNING: no slot left.  The test needs one."
  local today last
  today=$(date -u +%-d); last=$(date -u -d "$(date -u +%Y-%m-01) +1 month -1 day" +%-d)
  say "Days left in this month (UTC): $((last - today))"
  [ $((last - today)) -ge 8 ] || echo "   WARNING: under 8 days left.  Start next month: before and after must share a month."
}

cmd_setup() {
  load_state
  [ -z "${EXPORT_ARN:-}" ] || die "already set up (state in $STATE)"
  # shellcheck disable=SC2034  # read by save_state via ${!v}
  SETUP_AT="$(date -u +%Y-%m-%dT%H:%M:%SZ)"

  say "Bucket s3://$BUCKET with the Data Exports write policy"
  aws_ s3api create-bucket --bucket "$BUCKET" >/dev/null
  aws_ s3api put-public-access-block --bucket "$BUCKET" --public-access-block-configuration \
    BlockPublicAcls=true,IgnorePublicAcls=true,BlockPublicPolicy=true,RestrictPublicBuckets=true
  # The policy AWS documents for every Data Exports bucket (dataexports-s3-bucket.html).
  aws_ s3api put-bucket-policy --bucket "$BUCKET" --policy "$(cat <<JSON
{"Version":"2012-10-17","Statement":[{"Sid":"EnableAWSDataExportsToWriteToS3","Effect":"Allow",
 "Principal":{"Service":["bcm-data-exports.amazonaws.com"]},"Action":["s3:PutObject"],
 "Resource":"arn:aws:s3:::$BUCKET/*",
 "Condition":{"ArnLike":{"aws:SourceArn":"arn:aws:bcm-data-exports:us-east-1:$ACCT:export/*"},
              "StringEquals":{"aws:SourceAccount":"$ACCT"}}}]}
JSON
)"

  say "FOCUS 1.2 export $EXPORT_NAME: HOURLY, create-new (every refresh kept), this account only"
  EXPORT_ARN="$(aws_ bcm-data-exports create-export --query ExportArn --output text --export "$(cat <<JSON
{
  "Name": "$EXPORT_NAME",
  "DataQuery": {
    "QueryStatement": "SELECT ChargePeriodStart, ChargePeriodEnd, ResourceId, ServiceName, SkuMeter, ChargeCategory, BilledCost, EffectiveCost, Tags FROM FOCUS_1_2_AWS WHERE SubAccountId = '$ACCT'",
    "TableConfigurations": {"FOCUS_1_2_AWS": {"TIME_GRANULARITY": "HOURLY"}}
  },
  "DestinationConfigurations": {"S3Destination": {
    "S3Bucket": "$BUCKET", "S3BucketOwner": "$ACCT", "S3Prefix": "$PREFIX", "S3Region": "us-east-1",
    "S3OutputConfigurations": {"OutputType": "CUSTOM", "Format": "TEXT_OR_CSV",
                               "Compression": "GZIP", "Overwrite": "CREATE_NEW_REPORT"}}},
  "RefreshCadence": {"Frequency": "SYNCHRONOUS"}
}
JSON
)")"
  save_state

  say "Steady hourly cost: a 10 GiB gp3 volume and an idle Elastic IP, both $KEY=before"
  VOL="$(aws_ ec2 create-volume --availability-zone "$AZ" --size 10 --volume-type gp3 \
    --tag-specifications "ResourceType=volume,Tags=[{Key=$KEY,Value=before}]" \
    --query VolumeId --output text)"
  save_state
  EIP="$(aws_ ec2 allocate-address --domain vpc \
    --tag-specifications "ResourceType=elastic-ip,Tags=[{Key=$KEY,Value=before}]" \
    --query AllocationId --output text)"
  save_state
  say "Done.  Tomorrow (the key takes up to 24h to appear): ./tag-behavior-test.sh activate"
}

cmd_activate() {
  load_state
  local found
  found="$(aws_ ce list-cost-allocation-tags --tag-keys "$KEY" --type UserDefined \
    --query 'CostAllocationTags[].[TagKey,Status]' --output text)"
  [ -n "$found" ] || die "$KEY isn't visible to Billing yet (up to 24h after tagging).  Try again later."
  say "Before: $found"
  aws_ ce update-cost-allocation-tags-status \
    --cost-allocation-tags-status "TagKey=$KEY,Status=Active" >/dev/null
  say "Activated.  It reaches the export after its next refresh, up to 24h."
  say "Take the baseline after 2+ days of tagged usage: ./tag-behavior-test.sh snapshot pre-flip"
}

cmd_snapshot() {
  load_state
  local name="${1:-}"; [ -n "$name" ] || die "usage: snapshot NAME   (e.g. pre-flip, day-3, post-close)"
  local dest="snapshots/$name"; [ ! -e "$dest" ] || die "$dest already exists"
  say "Recent executions (refreshes run on AWS's schedule, 1-3 times a day; there's no run-now):"
  aws_ bcm-data-exports list-executions --export-arn "$EXPORT_ARN" \
    --query 'Executions[:3].[ExecutionId,ExecutionStatus.StatusCode,ExecutionStatus.LastUpdatedAt]' \
    --output text | sed 's/^/   /'
  # Create-new keeps every refresh, each a full month-to-date copy.  Take only
  # the newest one, by its manifest (written after all its data files land).
  local manifest
  manifest="$(aws_ s3api list-objects-v2 --bucket "$BUCKET" --prefix "$PREFIX/" \
    --query "sort_by(Contents[?ends_with(Key, 'Manifest.json')], &LastModified)[-1].Key" --output text)"
  [ -n "$manifest" ] && [ "$manifest" != "None" ] || die "no Manifest.json yet.  The first delivery can take up to 72h."
  mkdir -p "$dest"
  aws_ s3 cp "s3://$BUCKET/$manifest" "$dest/Manifest.json" >/dev/null
  say "Newest execution: $manifest"
  # dataFiles is AWS's list of what to ingest.  Accept s3:// URIs or bare keys.
  python3 - "$dest/Manifest.json" "$BUCKET" <<'PY' > "$dest/.datafiles"
import json, sys
m = json.load(open(sys.argv[1]))
for f in m.get("dataFiles", []):
    f = f if isinstance(f, str) else f.get("key") or f.get("uri") or ""
    print(f if f.startswith("s3://") else f"s3://{sys.argv[2]}/{f.lstrip('/')}")
PY
  [ -s "$dest/.datafiles" ] || die "the manifest lists no dataFiles; inspect $dest/Manifest.json"
  local uri
  while read -r uri; do
    aws_ s3 cp "$uri" "$dest/" >/dev/null
  done < "$dest/.datafiles"
  date -u +%Y-%m-%dT%H:%M:%SZ > "$dest/.taken_at"
  say "$(wc -l < "$dest/.datafiles") data file(s) saved to $dest."
}

cmd_flip() {
  load_state
  [ -z "${FLIP_AT:-}" ] || die "already flipped at $FLIP_AT"
  ls -d snapshots/* >/dev/null 2>&1 || echo "   NOTE: no snapshot yet.  Take 'snapshot pre-flip' first; it's the baseline."
  aws_ ec2 create-tags --resources "$VOL" "$EIP" --tags "Key=$KEY,Value=after"
  FLIP_AT="$(date -u +%Y-%m-%dT%H:%M:%SZ)"
  save_state
  say "Flipped $VOL and $EIP to $KEY=after at $FLIP_AT."
  say "Wait 2-3 days, then: ./tag-behavior-test.sh snapshot day-3"
}

cmd_report() {
  load_state
  [ -n "${FLIP_AT:-}" ] || die "no flip recorded in $STATE"
  # Oldest snapshot first: that's the before/after comparison the reader makes.
  mapfile -t snaps < <(for d in snapshots/*/; do echo "$(cat "$d/.taken_at") ${d%/}"; done | sort | cut -d' ' -f2)
  [ "${#snaps[@]}" -ge 1 ] || die "no snapshots"
  python3 "$HERE/../azure/focus_tag_report.py" --resource-id "$VOL" --resource-id "$EIP" \
    --keys "$KEY" --flip "$FLIP_AT" "${snaps[@]}"
}

cmd_teardown() {
  load_state
  local what="${1:-}"
  case "$what" in
    resources|all) ;;
    *) die "usage: teardown resources   (stop spending, keep the export for the month-close recheck)
       teardown all         (also the export, the bucket and the tag activation)" ;;
  esac
  say "Deleting volume $VOL and releasing $EIP"
  [ -z "${VOL:-}" ] || aws_ ec2 delete-volume --volume-id "$VOL" || true
  [ -z "${EIP:-}" ] || aws_ ec2 release-address --allocation-id "$EIP" || true
  [ "$what" = all ] || { say "Export kept.  Snapshot again ~15 days after month end, then 'teardown all'."; return; }
  read -r -p "Delete export, deactivate $KEY, and empty + delete s3://$BUCKET?  Type the bucket name: " ok
  [ "$ok" = "$BUCKET" ] || die "not confirmed"
  [ -z "${EXPORT_ARN:-}" ] || aws_ bcm-data-exports delete-export --export-arn "$EXPORT_ARN" >/dev/null || true
  aws_ ce update-cost-allocation-tags-status \
    --cost-allocation-tags-status "TagKey=$KEY,Status=Inactive" >/dev/null || true
  aws_ s3 rm "s3://$BUCKET" --recursive >/dev/null
  aws_ s3api delete-bucket --bucket "$BUCKET"
  say "Done.  snapshots/ and $STATE stay here as the record."
}

case "${1:-}" in
  preflight) cmd_preflight ;;
  setup) cmd_setup ;;
  activate) cmd_activate ;;
  snapshot) shift; cmd_snapshot "$@" ;;
  flip) cmd_flip ;;
  report) cmd_report ;;
  teardown) shift; cmd_teardown "$@" ;;
  *) sed -n '2,29p' "$0"; exit 2 ;;
esac
