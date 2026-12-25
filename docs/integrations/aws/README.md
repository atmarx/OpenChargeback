# AWS FOCUS Export Guide

This guide shows the billing manager how to get AWS cost data into OpenChargeback (OCB).  AWS emits FOCUS natively, so there's no converter to write: you turn on a Data Export, make sure your resources carry the right tags, and arrange for the file to land where OCB can read it.

> **One thing to check before go-live.**  AWS documents the FOCUS `Tags` column only as `map<string, string>`.  It does not document how that map is written into a CSV cell, or whether your tag keys arrive bare (`pi_email`) or prefixed (`user:pi_email`).  OCB reads the cell as a JSON object with bare keys, and it **refuses** a row whose cell it can't read or whose `pi_email` it can't find.  Those rows are import errors, not review-queue items, and their cost isn't billed.  Run the **[tag-behavior test](tag-behavior-test.md)**, or [inspect one raw Tags cell](#check-one-raw-tags-cell), before you trust a month.

### Must-Read Sections

1. **[Setting the Required Tags](#setting-the-required-tags)**: the tags OCB needs, activation, backfill, and the college-default / group-override problem
2. **[Exporting the FOCUS Report](#exporting-the-focus-report)**: the Data Export, with the CLI path, bucket policy and IAM
3. **[Automating Delivery to OCB](#automating-delivery-to-ocb)**: getting one month's file from S3 into OCB
4. **[Using AI Assistance](#using-ai-assistance-for-implementation)**: generating the delivery glue

Everything else is reference.

---

## Overview

**Goal**: deliver a monthly FOCUS-format cost file from AWS into OpenChargeback, with every charge attributed to the correct PI and fund/org.

**Data source**: AWS Billing and Cost Management → **Data Exports**, FOCUS 1.2 with AWS columns (`FOCUS_1_2_AWS`).  AWS produces the standard `ListCost`, `ContractedCost`, `BilledCost` and `EffectiveCost` columns.

**Billing model**: AWS calculates the costs, and OCB reads the cost columns directly.  `ListCost` is the public on-demand price, and `BilledCost`/`EffectiveCost` reflect your discounts and Savings Plans.  Credits arrive as their own rows (`ChargeCategory` = Credit, per the FOCUS 1.0 definition; not checked against the 1.2 column definition), not folded into the usage rows.

**Where it has to run**:

- **The management account** (or a standalone account).  "If you're using a management account, your FOCUS 1.2 with AWS columns table includes cost and usage data for the management account and all member accounts in your organization.  If you're using a member account, your FOCUS 1.2 with AWS columns table only includes cost and usage data for that member account."  Activating tags, backfilling them and defining Cost Categories are management-account only as well.
- **us-east-1.**  Data Exports is available only there.  Use `--region us-east-1` for `bcm-data-exports` and `ce` calls.

**What you actually do**:

1. Tag resources (and accounts) so `pi_email` and `fund_org` reach the FOCUS `Tags` column.
2. Activate those keys as cost allocation tags in the management account.
3. Create the FOCUS Data Export.
4. Check how the `Tags` cell arrives (above), and set `tag_mapping` to match.
5. Move each closed month's file to where OCB ingests it.

---

## Setting the Required Tags

OCB attributes each charge from the FOCUS `Tags` column.  The canonical tag list lives in **[TAG-SPECIFICATION.md](../TAG-SPECIFICATION.md)**.  The short version:

| Tag | Status | Example |
|-----|--------|---------|
| `pi_email` | **Required** | `martinez.sofia@example.edu` |
| `fund_org` | **Required** | `BIOLOGY-GRANTS-2025` |
| `project_id` | Recommended | `climate-modeling` |
| `cost_center` | Recommended | `CC-12345` |
| `account_code` | Optional | `54100` |
| `end_date` | Optional | `2026-06-30` |
| `reconciliation_end` | Optional | `2026-09-30` |

**The tag key names are your institution's choice.**  OCB maps whatever you use to its internal fields in `config.yaml` (`tag_mapping:`).  If your AWS admins standardized on `PIEmail` and `FundOrg`, map those.  Don't rename everything in AWS.

### Step 1: Put the tags on resources

```bash
# Conceptual example: tag an EC2 instance
aws ec2 create-tags \
  --resources i-0a1b2c3d4e5f67890 \
  --tags \
    Key=pi_email,Value=martinez.sofia@example.edu \
    Key=fund_org,Value=BIOLOGY-GRANTS-2025 \
    Key=project_id,Value=climate-modeling
```

In practice, push tags through Infrastructure as Code (CloudFormation or Terraform) so every resource is born tagged.  Tagging by hand after the fact is how charges end up in OCB's review queue.

`aws:createdBy` (an AWS-generated tag) has to be activated by the management account, and it's applied only "to resources that are created after the AWS-generated tag is activated."

### Step 2: Activate the keys as cost allocation tags

**A tag doesn't appear in your cost data just because it's on a resource.**  The management account (or a standalone account) has to activate it as a *user-defined cost allocation tag*:

1. Billing and Cost Management console → **Cost allocation tags**.
2. Select the keys (`pi_email`, `fund_org`, `project_id`, …).
3. Choose **Activate**.

Or by CLI, at most 20 keys per call:

```bash
aws ce update-cost-allocation-tags-status --region us-east-1 \
  --cost-allocation-tags-status TagKey=pi_email,Status=Active TagKey=fund_org,Status=Active
```

**Timing, from AWS's docs:** "it can take up to 24 hours for the tag keys to appear" on the page after you first tag a resource.  "After you activate a tag key, its status changes immediately.  AWS Cost Explorer, Data Exports, and the AWS Cost and Usage Report show the change after their next data refresh, which can take up to 24 hours."  The default quota is 500 active keys, and keys are case-sensitive in AWS.  (OCB matches a key in another case only when the variants agree; see `parse_tags`.)

### Backfill: activation can reach back 12 months

Activating late used to mean losing the earlier part of the month.  It doesn't any more.  A **backfill** starts "from the first day of the current month or of any of the previous 12 months," and "Backfill will update your Cost Explorer, Data Exports, and AWS Cost and Usage Report automatically."  So it **rewrites past FOCUS files**.

What it does and doesn't do:

- "A backfill changes only whether each tag key is active in past months.  It doesn't add tags to past usage."  A resource you tag today still has no tag on last month's usage.
- One request per 24 hours, management or standalone account only.
- It applies the **current status of every key**, so it can also *deactivate* keys historically.  Check the whole key list before you run one.

```bash
aws ce start-cost-allocation-tag-backfill --region us-east-1 --backfill-from 2026-11-01T00:00:00Z
aws ce list-cost-allocation-tag-backfill-history --region us-east-1
```

> **For OCB:** a backfill changes files for months you may already have closed.  If you backfill after importing a month, re-import that month, or knowingly leave it as it was billed.

### When a tag value changes mid-month

The operator question is "if I change `fund_org` on the 15th, what do the 1st–14th say?"  AWS states an answer only for the **legacy cost allocation report**: "If you add or change the tags on a resource partway through a billing period, costs are split into two separate lines … The first line shows costs before the update, and the second line shows costs after the update."  **For FOCUS exports it isn't documented.**  The [tag-behavior test](tag-behavior-test.md) settles it for your account in a few days.

Also note: a "Cost data delivery" preference is rolling out in December 2026.  Under *Prioritize timeliness*, tags, account names and Cost Categories update "within 24 hours.  For example, a change to a tag value … appears within 24 hours."  That means month-to-date rows can arrive before their tags.  Older payers default to *Prioritize consistency*.  Either way, import a month only after it closes and settles (see [timing](#when-a-month-is-final)).

### The fall-through problem

The real-world situation: a **college owns an outer scope** (a member account, or an OU of them).  Inside it, a **research group has its own `fund_org`** and wants to override the college default.  When the group forgets to tag a resource, you want the charge to **fall through** to the college default rather than land unattributed.

AWS doesn't copy account or OU tags onto the resources inside them.  But since December 2025 it doesn't need to for billing:

#### Tool 1: Account tags as cost allocation tags (the outer default)

Since 2025-12-19, tags on an **AWS account** can be activated as cost allocation tags, and they "automatically apply to all metered usage within tagged accounts," including in Cost and Usage Reports (CUR 2.0 and FOCUS).  This is the natural place for the college default: tag the college's account with `fund_org=COLLEGE-OF-SCIENCE-GENERAL`.  It also covers charges that can't carry a resource tag, such as credits, refunds and untaggable services.

Two things aren't documented:

- **The key format in FOCUS.**  CUR 2.0 writes account tags as `accountTag/<key>`.  FOCUS may use the same prefix or something else.  If it's prefixed, the account tag and the resource tag are *different keys* in `Tags`, and OCB maps only one key per field.  Run the test with an account tag (see the [test's optional extension](tag-behavior-test.md#optional-account-tags-and-backfill)) before relying on this.
- **Whether OU tags are inherited.**  Unverified.  Tag the accounts.

#### Tool 2: Cost Categories (explicit fall-through rules)

**Cost Categories** evaluate rules in order: "the first rule to match is used."  An *inherited value* rule can take its value from a `TAG` or from `LINKED_ACCOUNT_NAME`, and you can set a default for anything that matches nothing.  Define a Cost Category, say `effective_fund_org`:

```
Rule 1 (inherited value, TAG):                 tag key "fund_org"
    → a resource with its own fund_org keeps it (the group's override)
Rule 2 (inherited value, LINKED_ACCOUNT_NAME):  the account name
    → e.g. the "Biology-College" account carries the outer default
Default value: "UNATTRIBUTED-REVIEW"
    → nothing matched; OCB flags it for review
```

**How the value reaches OCB:** in FOCUS 1.2, Cost Category values are in the `Tags` column itself, "with the "aws:tags:CostCategory/" prefix."  (In FOCUS 1.0 they were in a separate `x_CostCategories` column.)  So you can point OCB straight at it, without a transform:

```yaml
tag_mapping:
  fund_org: "aws:tags:CostCategory/effective_fund_org"   # exact key: confirm with the test
```

Confirm the exact key in a real export before you rely on it.  AWS gives the prefix but not a full worked key.

Cost Category rules have their own time rules:

- "Cost categories are effective at the start of the current month."  A rule change re-categorizes the current month from the 1st.
- `EffectiveStart` can reach back: "Dates can't be before the previous twelve months."  A change there restates closed months, so re-import or knowingly leave them.
- Tag rules "match only costs that had the tag in that month."
- New rules take up to 24 hours to show as Applied.  Management or standalone account only.

#### Tool 3: Tag policies (standardize the keys)

**Tag policies** in AWS Organizations standardize tag keys and allowed values, attached at the root, an OU or an account.  Their limits matter:

- "Untagged resources or tags that aren't defined in the tag policy aren't evaluated for compliance."  A tag policy on its own won't find the resource that has no `fund_org` at all.
- Checking that a required key is *present* is a separate feature: `report_required_tag_for` in the policy, plus IaC hooks (added 2025-11) that check deployments before resources are created.  It's separate from the policy's enforcement of values.

A tag policy is how the college says "if `fund_org` is present, it's spelled this way, with one of these values."  It governs the key and its values, not whether every resource has one.

#### Tool 4: Service Control Policies (hard-deny creation without tags)

An **SCP** at the OU or account level can deny resource-creating calls unless a required tag key is present (e.g. deny `ec2:RunInstances` when `aws:RequestTag/fund_org` is absent).  This is the hammer.  Use it where untagged spend is genuinely unacceptable, and test it on a throwaway account first.

#### Choosing the combination: your call, not ours

| If you want… | Use | Where |
|--------------|-----|-------|
| A college-wide default that covers everything in an account | **Account tags** | Each college account |
| Override-with-fall-through in one resolved value | **Cost Categories** inherited-value rules | Organization-wide |
| Consistent key spelling and values | **Tag policy** | OU or account |
| Find resources missing a required key | `report_required_tag_for` + OCB's review queue | OU or account |
| Hard-block untagged resource creation | **SCP** | OU or account |

OCB's soft enforcement means an occasional blank tag is a review-queue item, not a catastrophe, so you don't have to lead with SCPs.

### Tag-to-FOCUS mapping

Activated tags reach the FOCUS `Tags` column, which AWS documents as `map<string, string>`.  OCB maps keys to its fields:

```yaml
# config.yaml
tag_mapping:
  pi_email: "pi_email"        # Required
  fund_org: "fund_org"        # Required
  project_id: "project_id"    # Recommended
  cost_center: "cost_center"  # Recommended
```

> **Before go-live: confirm what the `Tags` cell actually looks like.**  Two things are undocumented, and both decide whether this mapping works at all:
>
> 1. **Serialization.**  AWS documents only `map<string, string>`, not how a map is written into a CSV cell.  OCB parses the cell with `json.loads`.  If the cell isn't a JSON object, OCB **refuses the row** with an import error that says so.  If AWS writes every cell that way, nothing imports.
> 2. **Key prefix.**  No current FOCUS page says whether user tag keys arrive bare (`pi_email`) or prefixed (`user:pi_email`, as the legacy cost allocation report did).  The GA conformance pages list no `Tags` gap, which suggests bare keys, but nothing states it.  If they're prefixed, put the prefixed key on the right-hand side above.  Until you do, OCB refuses the rows, and the error names the prefixed `pi_email` key it found.
>
> Run the **[tag-behavior test](tag-behavior-test.md)**: its report prints a sample of any cell that isn't JSON and names any prefixed keys.  Or [check one raw Tags cell](#check-one-raw-tags-cell) from your first real export.

See **[TAG-SPECIFICATION.md](../TAG-SPECIFICATION.md)** for the full field reference.

---

## Exporting the FOCUS Report

AWS produces FOCUS through **Data Exports** in Billing and Cost Management.  This replaces the old Cost and Usage Report workflow.  (CUR 2.0 is a separate table; you don't need it for OCB.)

### Which FOCUS version

- **FOCUS 1.2 with AWS columns** (`FOCUS_1_2_AWS`): GA since November 2025.  "57 FOCUS columns + 3 AWS columns (60 total)": `x_Discounts`, `x_Operation`, `x_ServiceCode`.  One table setting: `TIME_GRANULARITY` = `HOURLY | DAILY | MONTHLY`.  **Use this.**  `DAILY` keeps the file small and is plenty for monthly chargeback.
- **FOCUS 1.0 with AWS columns** (`FOCUS_1_0_AWS`): "There are no table configurations," and exports are hourly only.  Cost Categories sit in `x_CostCategories` instead of `Tags`.

1.2 is "not backwards compatible with FOCUS 1.0 … You'll need to create a new FOCUS 1.2 export."  You can't switch an existing 1.0 export to 1.2.

**Quota:** "Number of exports of FOCUS 1.2 table (FOCUS_1_2_AWS): 2" per account.  The tag-behavior test uses one while it runs.

**Can you edit an export later?**  AWS's docs disagree with themselves.  One page says "Table configurations can't be changed after an export is created" and "the table selected can't be changed."  Another says you can update table configurations, time granularity, compression type and file format.  Plan to **recreate** rather than edit.

### Creating the export (console)

1. In the **management account**, open **Billing and Cost Management** → **Data Exports**.  Region: us-east-1.
2. **Create** → **Standard data export**.
3. **Export name**: e.g. `ocb-focus-monthly`.
4. **Data table**: the user guide lists **FOCUS 1.2 with AWS columns**.  AWS's GA blog shows a single table, **FOCUS with AWS columns**, with a 1.0/1.2 dropdown.  Pick 1.2 either way.
5. **Time granularity**: **Daily**.
6. **Columns**: all of them.  OCB ignores the ones it doesn't use.
7. **Refresh cadence**: **Daily** is the only option.  "The export is refreshed each time the source data updates, at least once a day and up to three times a day."
8. **File versioning**:
   - **Overwrite existing file**: "Each export refresh overwrites the previous delivery within the data partition."  One current copy per month.  **Recommended for OCB.**
   - **Create new file**: every refresh is kept in its own folder.  Each one is a full month-to-date copy, so ingesting more than one of them double-counts.  You can switch from Create New to Overwrite later, "but not from Overwrite to Create New."
9. **Compression / format**: **gzip – text/csv**.  The console also offers Parquet and zip; the FOCUS migration table lists only GZIP and Parquet, so zip for FOCUS is unverified.  OCB ingests CSV.
10. **Storage**: an S3 bucket and a prefix like `ocb/focus`.  **If you pick an existing bucket in the console, "Data Exports will overwrite your existing S3 bucket policy."**  Use a dedicated bucket.
11. **Create.**  The first delivery is "typically about 24 hours … might take up to 72 hours (3 days)."

**Encryption:** "By default, your data exports are encrypted using server-side encryption with Amazon S3 managed keys (SSE-S3).  If you want to use … SSE-KMS … you need to trigger encryption with KMS after the export has been delivered."

### Creating the export (CLI)

The bucket needs this policy first.  "The following policy must be applied to every S3 bucket, whether owned by you or a different AWS account":

```json
{"Version":"2012-10-17","Statement":[{"Sid":"EnableAWSDataExportsToWriteToS3","Effect":"Allow",
 "Principal":{"Service":["bcm-data-exports.amazonaws.com"]},"Action":["s3:PutObject"],
 "Resource":"arn:aws:s3:::{bucket-name}/*",
 "Condition":{"ArnLike":{"aws:SourceArn":"arn:aws:bcm-data-exports:us-east-1:{source-account-id}:export/*"},
              "StringEquals":{"aws:SourceAccount":"{source-account-id}"}}}]}
```

AWS's own Cloud Intelligence Dashboards template also grants `s3:GetBucketAcl` and `s3:GetBucketPolicy` to the same principal.  Whether those are required is unverified.

Then the export.  The column list is the full 60-column FOCUS 1.2 set:

```bash
cat > export.json <<'EOF'
{
  "Name": "ocb-focus-monthly",
  "DataQuery": {
    "QueryStatement": "SELECT AvailabilityZone, BilledCost, BillingAccountId, BillingAccountName, BillingAccountType, BillingCurrency, BillingPeriodEnd, BillingPeriodStart, CapacityReservationId, CapacityReservationStatus, ChargeCategory, ChargeClass, ChargeDescription, ChargeFrequency, ChargePeriodEnd, ChargePeriodStart, CommitmentDiscountCategory, CommitmentDiscountId, CommitmentDiscountName, CommitmentDiscountQuantity, CommitmentDiscountType, CommitmentDiscountUnit, CommitmentDiscountStatus, ConsumedQuantity, ConsumedUnit, ContractedCost, ContractedUnitPrice, EffectiveCost, InvoiceId, InvoiceIssuerName, ListCost, ListUnitPrice, PricingCategory, PricingCurrency, PricingCurrencyContractedUnitPrice, PricingCurrencyEffectiveCost, PricingCurrencyListUnitPrice, PricingQuantity, PricingUnit, ProviderName, PublisherName, RegionId, RegionName, ResourceId, ResourceName, ResourceType, ServiceCategory, ServiceName, ServiceSubcategory, SkuId, SkuMeter, SkuPriceId, SkuPriceDetails, SubAccountId, SubAccountName, SubAccountType, Tags, x_Discounts, x_Operation, x_ServiceCode FROM FOCUS_1_2_AWS",
    "TableConfigurations": { "FOCUS_1_2_AWS": { "TIME_GRANULARITY": "DAILY" } }
  },
  "DestinationConfigurations": { "S3Destination": {
      "S3Bucket": "EXAMPLE-BUCKET", "S3BucketOwner": "111122223333",
      "S3Prefix": "ocb/focus", "S3Region": "us-east-1",
      "S3OutputConfigurations": { "OutputType": "CUSTOM", "Format": "TEXT_OR_CSV",
                                  "Compression": "GZIP", "Overwrite": "OVERWRITE_REPORT" } } },
  "RefreshCadence": { "Frequency": "SYNCHRONOUS" }
}
EOF
aws bcm-data-exports create-export --region us-east-1 --export file://export.json
```

`S3BucketOwner` is optional; use it for a bucket in another account.  The query can filter, e.g. `WHERE SubAccountId = '…'` to export one college's accounts.  Supported operators are `= != <> < <= > >= AND OR NOT IN`, strings take single quotes, and the statement can be up to 36,000 characters.

### IAM: who needs what

No AWS managed policy grants Data Exports actions to users.  `job-function/Billing` covers the cost-allocation-tag and Cost Category actions, and `AWSBillingReadOnlyAccess` covers listing tags, but neither has any `bcm-data-exports` action.  Write custom policies.

**To set up and manage the export** (management account):

```json
{"Version":"2012-10-17","Statement":[
 {"Effect":"Allow","Action":[
   "bcm-data-exports:CreateExport","bcm-data-exports:UpdateExport","bcm-data-exports:DeleteExport",
   "bcm-data-exports:GetExport","bcm-data-exports:ListExports",
   "bcm-data-exports:GetExecution","bcm-data-exports:ListExecutions",
   "bcm-data-exports:GetTable","bcm-data-exports:ListTables",
   "cur:PutReportDefinition"],"Resource":"*"},
 {"Effect":"Allow","Action":["s3:CreateBucket","s3:PutBucketPolicy","s3:GetBucketPolicy"],
  "Resource":"arn:aws:s3:::EXAMPLE-BUCKET"},
 {"Effect":"Allow","Action":[
   "ce:ListCostAllocationTags","ce:UpdateCostAllocationTagsStatus",
   "ce:StartCostAllocationTagBackfill","ce:ListCostAllocationTagBackfillHistory"],"Resource":"*"}]}
```

`cur:PutReportDefinition` is documented as needed only for the CUR tables, but the Service Authorization Reference lists it as a dependent action of `CreateExport`, so it's included to be safe.  Add `ce:*CostCategoryDefinition` if the same person manages Cost Categories.  From a member account, the `ce` tag actions return `AccessDeniedException`.

**To read and download the files** (the OCB delivery job):

```json
{"Version":"2012-10-17","Statement":[
 {"Effect":"Allow","Action":"s3:ListBucket","Resource":"arn:aws:s3:::EXAMPLE-BUCKET",
  "Condition":{"StringLike":{"s3:prefix":["ocb/focus/*"]}}},
 {"Effect":"Allow","Action":"s3:GetObject","Resource":"arn:aws:s3:::EXAMPLE-BUCKET/ocb/focus/*"}]}
```

Add `kms:Decrypt` only if you apply SSE-KMS after delivery.

### Where it lands in S3

From AWS's delivery docs, for **overwrite** mode:

```
s3://<bucket>/<prefix>/<export-name>/data/<partition>/<export-name>-<chunk-number>.csv.gz
s3://<bucket>/<prefix>/<export-name>/metadata/<partition>/<export-name>-Manifest.json
```

- **Partition** is `BILLING_PERIOD=YYYY-MM`.  AWS states that explicitly only for CUR 2.0.  For FOCUS it's likely but not stated verbatim.
- **Chunks**: "Chunk numbers always have five digits … starting at 00001."  A big month is several chunks.
- **Manifest**: the docs name it both `<export-name>-Manifest.json` and `Manifest.json`.  Match `*Manifest.json`.  "The Manifest.json is only delivered once all of the export data files have been delivered to S3."  Its `dataFiles` list is what to ingest: "We recommend identifying which files to ingest by programmatically reading this list."
- **Leftover chunks**: in overwrite mode, extra chunks from an earlier, larger refresh are overwritten "with empty data."  A plain `aws s3 sync` of the partition can pull those empty files.  Read the manifest instead.
- **Create-new** mode adds a `<timestamp>-<execution-id>/` folder per refresh under the partition.  Syncing the partition pulls every refresh: duplicates.

### When a month is final

The current month refreshes as usage arrives.  A closed month still changes: "After the billing period ends, AWS may update the export delivery for the previous billing period within the first two weeks after it ended."

So: **import a month around the 15th of the next month, and finalize it in OCB after that.**  If you import early, re-import after the 15th, before you finalize: OCB matches re-imported rows to existing charges by identity, so a re-import updates rather than adds.  A finalized period is locked.

---

## Automating Delivery to OCB

The export lands in S3.  Getting it to OCB is your choice: OCB ingests a file, it doesn't reach into your AWS account.

Two facts about OCB shape the delivery step:

- `openchargeback ingest` takes **one file**.
- OCB keeps rows that share an identity (resource, charge period, category, SKU) apart only **within one file**.  So **join a month's chunks into one CSV with one header** before you ingest it, rather than ingesting each chunk separately.

### Option A: scheduled pull, manifest-driven (simplest)

A cron job on the OCB host pulls the closed month after AWS's restatement window:

```bash
# Conceptual example: cron on the 16th, for the prior month, overwrite-mode export
set -euo pipefail
PERIOD=$(date -d "-1 month" +%Y-%m)
BASE="s3://your-bucket/ocb/focus/ocb-focus-monthly"
DEST="/srv/openchargeback/incoming/aws/${PERIOD}"
mkdir -p "${DEST}/parts"

# The manifest names the data files.  Don't sync the folder: it may hold empty leftovers.
MANIFEST=$(aws s3 ls "${BASE}/metadata/BILLING_PERIOD=${PERIOD}/" | awk '/Manifest\.json$/ {print $4}' | tail -n1)
aws s3 cp "${BASE}/metadata/BILLING_PERIOD=${PERIOD}/${MANIFEST}" "${DEST}/Manifest.json"
python3 -c 'import json,sys; print("\n".join(json.load(open(sys.argv[1]))["dataFiles"]))' \
    "${DEST}/Manifest.json" | while read -r f; do aws s3 cp "$f" "${DEST}/parts/"; done

# One CSV, one header
first=1
for p in "${DEST}"/parts/*.csv.gz; do
  if [ "$first" = 1 ]; then zcat "$p"; first=0; else zcat "$p" | tail -n +2; fi
done > "${DEST}/focus-${PERIOD}.csv"

openchargeback ingest "${DEST}/focus-${PERIOD}.csv" --source aws --period "${PERIOD}"
```

The example assumes `dataFiles` holds full `s3://` URIs.  AWS documents the field but not the element format, so check one manifest and adjust.

### Option B: S3 event → Lambda → central file share

An **S3 event notification** on the `metadata/` prefix fires when a manifest lands, which is after all its data files are in place.  A small **Lambda** reads the manifest, copies the listed files and joins them.  Remember the two-week restatement window: either deliver only after the 15th, or let a later delivery replace the month and re-import.

### Option C: SES email to a designated address

If your intake is a mailbox: a Lambda on the same manifest event emails the joined file via **Amazon SES** to an address like `billing-intake@example.edu`.  Heaviest of the three.

### Choosing

| If… | Use |
|-----|-----|
| OCB host can reach S3 with read credentials | **Option A** |
| You want push, file-share delivery | **Option B** |
| Your intake is an email inbox | **Option C** |

---

## Troubleshooting

| Symptom | Likely cause | Resolution |
|---------|--------------|------------|
| **Every** row is refused: `Tags is not valid JSON`, `Tags is JSON but not an object`, or `Missing pi_email tag (found 'user:pi_email' …)` | The `Tags` cell isn't a JSON object, or the keys are prefixed | [Check one raw Tags cell](#check-one-raw-tags-cell); fix `tag_mapping` or convert the column in delivery |
| Charges import but `Tags` is empty for some rows | Keys not activated, or activated after the usage | Activate in the management account; run a [backfill](#backfill-activation-can-reach-back-12-months) and re-import |
| Tag is on the resource but not in the export | Up to 24h for the key to appear, plus up to 24h after activation | Wait; check activation status with `aws ce list-cost-allocation-tags` |
| Activation fails with `AccessDeniedException` | Running in a member account | Activate from the management account |
| Export only shows one account's costs | Export created in a member account | Create it in the management account |
| Some resources fall to the wrong fund/org | Cost Category rule order, or account-name mismatch | First match wins: put the tag rule **before** the account rule |
| A closed month's totals changed | AWS's two-week restatement, a backfill, or a Cost Category `EffectiveStart` change | Re-import that month after the 15th |
| Month total is double what AWS shows | Create-new versioning: several refreshes ingested | Use only the newest refresh, or switch to Overwrite |
| Empty files in the download | Overwrite leftovers | Download from the manifest's `dataFiles`, not the folder |
| Export file is Parquet | Chose Parquet | Recreate the export with gzip text/csv |
| Can't create a third FOCUS 1.2 export | Quota is 2 per account | Delete an unused one |
| `RunInstances` denied for a legit user | Over-broad SCP | Loosen it; test SCPs on a throwaway account first |

### Check one raw Tags cell

```bash
zcat ocb-focus-monthly-00001.csv.gz | python3 -c '
import csv, sys
for row in csv.DictReader(sys.stdin):
    if row["Tags"]:
        print(repr(row["Tags"])); break'
```

You want something like `'{"pi_email":"martinez.sofia@example.edu","fund_org":"BIOLOGY-GRANTS-2025"}'`: a JSON object with the keys exactly as `tag_mapping` names them.  Anything else needs a decision before go-live.

### Testing

Before you trust the monthly run:

1. Run the **[tag-behavior test](tag-behavior-test.md)**.  It settles the `Tags` format, the key prefix, and what a mid-month change does.
2. Dry-run one real month: `openchargeback ingest <file> --source aws --period YYYY-MM --dry-run`.
3. Compare OCB's month total to the AWS bill for the same accounts, and look at the review queue.
4. Then schedule delivery.

---

## Using AI Assistance for Implementation

Most of this guide is console or CLI work.  The place you might want code is the **delivery step**.  An AI coding assistant can generate it from this document.

### How to Use This Document with AI

1. **Paste this entire document** into your AI assistant.
2. **Add the prompt below.**
3. **Answer its clarifying questions** about your environment.
4. **Review the generated code** before deploying.

### Sample Prompt for AI Assistant

```
I need to automate delivery of an AWS Data Exports FOCUS 1.2 file into
OpenChargeback each month.  AWS already produces FOCUS; I need only the
delivery glue.

**Environment:**
- FOCUS export name: ocb-focus-monthly, in the management account, us-east-1
- Lands in: s3://[YOUR_BUCKET]/ocb/focus/ocb-focus-monthly/
- Overwrite versioning, gzip CSV, partitioned BILLING_PERIOD=YYYY-MM
- Manifest at metadata/BILLING_PERIOD=YYYY-MM/*Manifest.json; its dataFiles
  list is the set of files to use (the folder can hold empty leftovers)
- OpenChargeback host: [YOUR_OCB_HOST], intake path [YOUR_INTAKE_PATH]

**What I want:**
- On the 16th, take the prior month: read the manifest, download the listed
  files, join them into ONE CSV with ONE header row, then run:
  openchargeback ingest <that file> --source aws --period YYYY-MM
- Delivery method: [cron pull  /  S3 event -> Lambda  /  SES email]

**Constraints:**
- AWS may restate a closed month for two weeks; never import before the 15th
  (or re-import after it)
- Idempotent: re-running a month must not double-ingest
- Log success/failure; alert on failure to [YOUR_ALERT_CHANNEL]
- Least-privilege IAM: s3:ListBucket on the prefix, s3:GetObject under it

Before writing code, ask me about: delivery method, how the OCB host
authenticates to S3, the intake path, alerting, and the exact format of
dataFiles entries in my manifest (full s3:// URIs or keys).
```

### Questions the AI Should Ask You

| Topic | What to know |
|-------|--------------|
| Delivery method | Cron pull, S3-event Lambda push, or SES email |
| S3 auth | Instance role, access keys, or named profile on the OCB host |
| Intake location | The path OCB actually ingests from |
| Versioning | Overwrite (recommended) or create-new |
| Manifest format | What a `dataFiles` entry looks like in your bucket |
| Fund/org fall-through | Account tags, Cost Categories, or OCB's review queue |

### Tips for Working with the AI

1. **Be specific**: bucket, prefix, OCB host, intake path.
2. **Tell it AWS already emits FOCUS**, so it doesn't write a converter.
3. **Insist on the manifest**, not a folder sync.
4. **Insist on one joined file per month** and on idempotency.
5. **Request least-privilege IAM** for the download.
6. **Review before running.**

---

## Questions?

For questions about AWS tagging, the FOCUS export, or OCB ingestion, contact your Research Computing billing administrator.  For the canonical tag list see **[TAG-SPECIFICATION.md](../TAG-SPECIFICATION.md)**; for the FOCUS column reference see **[focus-format.md](../../user-guide/focus-format.md)**.

Sources: AWS Data Exports user guide (table dictionaries for FOCUS 1.2 and 1.0, export delivery, manifest, S3 bucket policy, standard export creation), AWS Billing user guide (activating tags, cost allocation tag backfill, AWS-generated tags, account tags), AWS CLI reference (`bcm-data-exports create-export`), the Service Authorization Reference for Data Exports, and AWS What's New posts from November 2025 (FOCUS 1.2 GA) and December 2025 (account tags).  Checked December 2026.
