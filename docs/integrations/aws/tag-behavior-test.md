# AWS Tag-Behavior Test

A few days, about a dollar, and three answers AWS's docs don't give you.

## Why this exists

OCB attributes every AWS charge from the FOCUS `Tags` column.  Three things about that column aren't documented for FOCUS exports, and each one decides whether attribution works:

1. **How the cell is written.**  AWS documents `Tags` as `map<string, string>`, not how a map goes into a CSV cell.  OCB parses the cell as JSON.  If it isn't JSON, OCB reads no tags from the row, without an error.
2. **What the keys look like.**  Bare (`pi_email`) or prefixed (`user:pi_email`)?  `tag_mapping` has to name the key exactly.
3. **What a mid-month value change does.**  AWS says the legacy cost allocation report splits a changed resource into before and after lines.  Nobody says what the FOCUS export does.  If history gets rewritten, changing `fund_org` on the 15th moves the 1st–14th too.

`tools/aws/tag-behavior-test.sh` answers all three from your own account.

## What it builds

- An S3 bucket `ocb-tagtest-<account>` with the Data Exports bucket policy, public access blocked.
- A FOCUS 1.2 export `ocb-tagtest`: **hourly**, **create-new** versioning (every refresh is kept, so you can compare the same hours across refreshes), filtered to this account.  It takes one of the two FOCUS 1.2 export slots while it runs.
- A 10 GiB gp3 volume and an idle Elastic IP in us-east-1a, both tagged `ocb_test_direct=before`.  Both bill every hour, which gives steady rows to compare.  The volume is the main evidence.  Whether the EIP's line items carry its `eipalloc-` ID and tags is undocumented, and the test will show you.

**Cost:** about $1 a week.  The idle public IPv4 address is $0.005/hour (about $0.12/day).  The volume is about $0.03/day.  That figure comes from AWS's own pricing example, which names no region, so the us-east-1 rate is unverified.  Data Exports itself costs only the S3 storage.

## Prerequisites

- **The management account**, or a standalone account.  Only it can activate cost allocation tags.  A member account's export also sees only itself.
- **AWS CLI v2**, `python3`, and credentials for us-east-1.
- **Permissions**: the [setup policy from the AWS guide](README.md#iam-who-needs-what), plus `ec2:CreateVolume`, `ec2:DeleteVolume`, `ec2:AllocateAddress`, `ec2:ReleaseAddress`, `ec2:CreateTags`, `s3:PutBucketPublicAccessBlock`, `s3:ListBucket`, `s3:GetObject`, `s3:DeleteObject`, `s3:DeleteBucket`, and `organizations:DescribeOrganization` (for preflight).
- **Timing**: start with at least 8 days left in the month.  Before and after must fall in the same month.

Run everything from one working directory.  The script keeps its state in `./.tagtest-state-aws` and snapshots in `./snapshots/`.

## Timeline

| Day | Command | What happens |
|-----|---------|--------------|
| 0 | `preflight` | Confirms management account, region, export quota, days left |
| 0 | `setup` | Bucket, export, volume and EIP, tagged `before` |
| 1 | `activate` | Activates `ocb_test_direct` as a cost allocation tag.  The key takes up to 24h to become visible; the script tells you if it's too early |
| 4+ | `snapshot pre-flip` | Downloads the newest refresh.  This is the baseline: two or more days of tagged, activated usage |
| 4+ | `flip` | Changes both resources to `after`, records the time |
| 7 | `snapshot day-3` | The newest refresh again, 2–3 days later |
| 7 | `report` | The verdict |
| 7 | `teardown resources` | Stops spending.  The export stays |
| next month, ~15th | `snapshot post-close`, then `report` | AWS "may update the export delivery for the previous billing period within the first two weeks after it ended."  This shows whether the closed month still says what day 7 said |
| after that | `teardown all` | Deletes the export and bucket, deactivates the key |

There's no run-now for Data Exports.  Refreshes happen on AWS's schedule, "at least once a day and up to three times a day."  `snapshot` prints the latest executions so you can see whether a new one has landed since the last snapshot.  The first delivery "might take up to 72 hours."

## The commands

```bash
cd somewhere-scratch
/path/to/openchargeback/tools/aws/tag-behavior-test.sh preflight
/path/to/openchargeback/tools/aws/tag-behavior-test.sh setup
# day 1
/path/to/openchargeback/tools/aws/tag-behavior-test.sh activate
# day 4 or later
/path/to/openchargeback/tools/aws/tag-behavior-test.sh snapshot pre-flip
/path/to/openchargeback/tools/aws/tag-behavior-test.sh flip
# 2-3 days later
/path/to/openchargeback/tools/aws/tag-behavior-test.sh snapshot day-3
/path/to/openchargeback/tools/aws/tag-behavior-test.sh report
/path/to/openchargeback/tools/aws/tag-behavior-test.sh teardown resources
```

`snapshot` downloads only the **newest** refresh, using that refresh's manifest.  In create-new mode every refresh is a full month-to-date copy.  Mixing two of them would make a point-in-time answer look like a rewrite.

## Reading the report

The report runs `tools/azure/focus_tag_report.py` (it handles both clouds) over every snapshot, oldest first.

### First: the raw-cell diagnostic

Each snapshot starts with a line like:

```
   Tags cells: 312 matched rows, 0 empty, 0 not JSON
```

This is the part that matters most for OCB, and it doesn't need the flip at all.

- **`0 not JSON`, and no "Prefixed key" lines:** the cell is a JSON object with bare keys.  OCB's default `tag_mapping` works as-is.
- **`N not JSON`, with a sample:** AWS writes the map in some other form.  The report prints one raw cell.  If it says **EVERY non-empty Tags cell failed to parse**, OCB would read no tags from this export at all.  Don't go live until your delivery step converts the column to a JSON object.
- **`Prefixed key 'user:ocb_test_direct' on N row(s)`** (or any other prefix): keys arrive prefixed.  Put the prefixed form in `tag_mapping`, e.g. `fund_org: "user:fund_org"`.
- **`N empty`** on early days is normal: rows from before activation reached the export carry no tag.

### Then: the verdict

```
== Verdict from the latest export, 6 resource-days before 2027-01-09
   ocb_test_direct  POINT-IN-TIME: pre-flip usage kept the old value
```

- **POINT-IN-TIME**: usage before the flip still says `before`.  Changing a tag changes attribution from that point on.  This is what you want.
- **REWRITTEN**: usage before the flip now says `after`.  AWS re-evaluates history, so a mid-month `fund_org` change moves the whole month.  Make funding changes on the 1st.
- **MIXED**: both values appear before the flip.  Look at the per-day table.  Rows from the day you activated the key can legitimately be split.
- **ABSENT**: the tag never reached the export.  Check activation, check the diagnostic for a prefixed key, and give it another refresh.

Hourly rows are folded into days.  The flip day itself is shown but not judged, because it legitimately has both values.

### Last: the same rows, two snapshots

```
== Same pre-flip rows: snapshots/pre-flip  ->  snapshots/day-3
   6 pre-flip resource-days, unchanged between snapshots: history held.
```

This compares identical days across the two downloads.  It's the strongest evidence, because it doesn't depend on reading values: if a pre-flip day changed between snapshots, the export rewrote it.

## Optional: account tags and backfill

Two more questions this setup can answer, if you want them.  **Run them only in a sandbox account**, for the reasons below.

- **Account-tag key format.**  Tag the account itself in Organizations (e.g. `ocb_test_account=college`) and activate that key.  CUR 2.0 writes account tags as `accountTag/<key>`.  Check the diagnostic for what FOCUS writes: run `focus_tag_report.py` with `--keys ocb_test_account`.  If it's prefixed, an account-level default and a resource-level override arrive as two different keys, which matters for the [fall-through design](README.md#the-fall-through-problem).
- **Backfill rewrite.**  Add a second key that you activate late, then run `aws ce start-cost-allocation-tag-backfill --region us-east-1 --backfill-from <first of the month>T00:00:00Z`.  AWS says a backfill rewrites Data Exports.  The next snapshot shows it.  Backfill applies the current status of **every** key, account-wide, which is why this belongs in a sandbox.

## Teardown

```bash
tools/aws/tag-behavior-test.sh teardown resources   # volume and EIP; spending stops
tools/aws/tag-behavior-test.sh teardown all         # export, bucket, key deactivation (asks you to type the bucket name)
```

`snapshots/` and `.tagtest-state-aws` stay on your disk as the record.  Keep them with whatever you decide about `tag_mapping`.
