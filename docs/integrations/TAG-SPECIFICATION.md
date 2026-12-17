# Cloud Resource Tag Specification

This document defines the required and optional tags for cloud resources that will be billed through OpenChargeback. Distributed IT teams and cloud administrators should follow this specification when creating resources.

## Overview

OpenChargeback uses tags to attribute charges to the appropriate PI, project, and funding source. Tags must be applied to cloud resources at creation time and flow through to FOCUS-format billing data.

## Required Tags

These tags **must** be present on all billable resources:

| Tag Key | Description | Example | Validation |
|---------|-------------|---------|------------|
| `pi_email` | PI's institutional email address | `smith@example.edu` | Valid email format |
| `fund_org` | Funding/organization code for billing | `BIOLOGY-GRANTS-2025` | Must match configured patterns |

## Recommended Tags

These tags are strongly recommended for complete attribution:

| Tag Key | Description | Example |
|---------|-------------|---------|
| `project_id` | Unique project identifier | `genomics-seq-2025` |
| `cost_center` | Institutional cost center code | `CC-12345` |

## Optional Tags

These tags provide additional context:

| Tag Key | Description | Example |
|---------|-------------|---------|
| `account_code` | GL account code override | `54100` |
| `end_date` | Project/grant end date | `2025-06-30` |
| `reconciliation_end` | Final date for charges | `2025-09-30` |

## Custom Reference Fields

OpenChargeback provides two configurable reference fields for institution-specific tracking. These become first-class columns in the database and are available in journal templates.

| Config Field | Default Tag | Common Uses |
|--------------|-------------|-------------|
| `reference_1` | (none) | Grant/award number, purchase order, allocation ID |
| `reference_2` | (none) | Request ticket, work order, sponsor code |

Configure in `config.yaml`:
```yaml
tag_mapping:
  # ... standard fields ...
  reference_1: "grant_number"    # Maps cloud tag "grant_number" → reference_1
  reference_2: "request_id"      # Maps cloud tag "request_id" → reference_2
```

These fields:
- Are extracted during import and stored as dedicated columns
- Appear in journal exports via `{{ charge.reference_1 }}`
- Are searchable in the web UI
- Preserve the original tag names in `raw_tags` for audit

## Tag Formats

### pi_email

- Must be a valid institutional email address
- Used for statement delivery and attribution
- **Example**: `john.smith@example.edu`

### fund_org

Format depends on your institution. Common patterns:

| Pattern | Example | Description |
|---------|---------|-------------|
| `DEPT-PROJECT-YEAR` | `BIOLOGY-GRANTS-2025` | Department-Project-FiscalYear |
| `NNNNNN-NNNN` | `123456-1234` | Fund-Org numeric codes |
| `GR-NNNNNN` | `GR-123456` | Grant number |

Configure validation in OpenChargeback:
```yaml
review:
  fund_org_patterns:
    - "^[A-Z]+-[A-Z0-9-]+-\\d{4}$"
    - "^\\d{6}-\\d{4}$"
    - "^GR-\\d{6}$"
```

### project_id

- Alphanumeric with hyphens
- Unique within your organization
- **Example**: `climate-model-2025`, `ai-research`

### Case and whitespace

Tags are typed by hand, and the same project reliably arrives spelled three
ways in one export. Read literally, `genomics-sequencing`,
`Genomics-Sequencing` and `GENOMICS-SEQUENCING` are three projects: three
statements, three journal rows, one real project.

OpenChargeback folds the identity tags on import so that does not happen:

| Tag | Normalization |
|-----|---------------|
| `pi_email` | Trimmed, lowercased. Case in an address carries no meaning. |
| `project_id` | Trimmed, lowercased. It is an identifier, not a label. |
| `fund_org` | Trimmed. **Case is decided by `review.fund_org_patterns`** — see below. |
| everything else | Trimmed. |

`fund_org` is the exception because that exact string is posted to the general
ledger, and OpenChargeback does not get to invent what your finance system
receives. But the institution has already declared what a valid code looks
like, in the validation pattern. So if a pattern is written with a definite
case, a code is conformed to it:

```yaml
review:
  fund_org_patterns:
    - "^[A-Z]{2,4}-\\d{4}-\\d{3}$"
```

With that pattern, `bio-2024-001` is stored as `BIO-2024-001` and merges with
the correctly-cased rows. With a case-agnostic pattern — or no pattern at all —
nothing has declared an answer, so the value is stored exactly as tagged.

Two consequences worth knowing:

- **A tag of `"   "` is an absent tag.** Whitespace is truthy, so a blank
  `project` tag used to sail past the missing-project check and bill to a
  nameless project. It now trips `missing_project` and lands in review.
- **The original spelling is never lost.** Every charge keeps the vendor's
  literal tag JSON in `raw_tags`, and the uploaded CSV is retained whole in the
  close package. Folding changes how charges group, not what was recorded.

### end_date / reconciliation_end

- ISO 8601 date format: `YYYY-MM-DD`
- `end_date`: Last day for new charges
- `reconciliation_end`: Final date for late-arriving charges

These dates enable warnings in billing statements for expiring projects.

## Cloud Provider Implementation

### Azure

Apply tags at the Resource Group level, **and turn on tag inheritance in Cost
Management.**  "Tags must be applied directly to resources and aren't
implicitly inherited from the parent resource group," unless an Azure Policy
copies them onto resources.  Without inheritance, an RG tag never reaches the
cost export, and every row arrives untagged and lands in the review queue.

Turn it on at the EA enrollment, MCA billing profile, or subscription scope:
Cost Management → Settings → *Tag inheritance*.  These behaviors matter for
chargeback:

- **A mid-month change probably rewrites the whole month.  Not documented,
  test it.**  Microsoft says "any update to the setting or the tags being
  inherited takes effect for the current month," in 8–24 hours, and the
  setting applies tags "to current month's usage data of child resources."
  Its one worked example is turning inheritance on: records are "updated from
  October 1 using the tags that existed on October 20."  The docs don't say
  outright that a *changed* value is re-applied back to the 1st.  That's the
  natural reading, and we haven't tested it.  Plain resource tags are
  "only included in usage data while the tag is applied to the resource," so
  earlier usage should keep the old value, though Microsoft doesn't state
  that for a changed value either.  Either way, make funding switches on the
  1st.  [The tag-behavior test](azure/tag-behavior-test.md) settles both
  questions for your tenant in about a week, for about $1.20.
- **Days 1–5 are a gray zone.  Not documented, test it.**  The prior month
  stays open for a few days ("charges can change until the fifth day after
  your current billing period ends"), and a daily export refreshes it during
  that window.  Which tag value a late-arriving prior-month record gets after
  a change on the 1st isn't documented.  If the switch has to be exact, change
  tags on the 6th and accept a few days on the old funding, or check those
  rows by hand.
- **Resource tags win by default, and that's usually what you want.**  A
  stale `fund_org` left on one resource overrides the RG's value for that
  resource's rows.  The fix is to keep chargeback tags off resources and put
  them only on RGs.  The precedence switch (`preferContainerTags`, labeled
  "Use the subscription or resource group tag" on EA and "Use the inherited
  tag" on MCA) is not a general fix: it makes the **highest** scope win.  On
  EA that's the subscription over the RG, and on MCA the billing profile and
  invoice section over both.  So a college default on the subscription would
  override every research group's RG.  Turn it on only when chargeback keys
  live on RGs and nowhere above them.
- **Tag keys are case-insensitive in Azure, but inheritance matches them
  case-sensitively** ([finops-toolkit #1430](https://github.com/microsoft/finops-toolkit/issues/1430)).
  One row can carry both `Fund_Org` and `fund_org`.  OCB treats case
  variants that agree as one tag, and leaves variants that disagree unset so
  review flags the row.  Pick one spelling and stick to it.
- **Only stable keys belong in tags.**  A value rewritten nightly (a
  remaining balance, a burn rate, an as-of date) would rewrite every row of
  the month, every night.  Keep those in the system that computes them.  The
  tag carries the key (`fund_org`, an encumbrance ID), never the facts about
  it.

See [Group and allocate costs using tag inheritance](https://learn.microsoft.com/en-us/azure/cost-management-billing/costs/enable-tag-inheritance)
and the [Azure export guide](azure/README.md).

```bash
az group create \
  --name rg-genomics-research \
  --location eastus \
  --tags \
    pi_email=smith@example.edu \
    fund_org=BIOLOGY-GRANTS-2025 \
    project_id=genomics-seq \
    end_date=2027-06-30
```

To require the tags, assign the built-in policy **"Require a tag on resource
groups"** (deny effect) once per key.  A custom policy that targets resource
groups needs `"mode": "All"`:

```json
{
  "mode": "All",
  "policyRule": {
    "if": {
      "allOf": [
        { "field": "type", "equals": "Microsoft.Resources/subscriptions/resourceGroups" },
        { "field": "tags['pi_email']", "exists": "false" }
      ]
    },
    "then": {
      "effect": "deny"
    }
  }
}
```

### AWS

Apply tags via AWS CLI:
```bash
aws ec2 create-tags \
  --resources i-1234567890abcdef0 \
  --tags \
    Key=pi_email,Value=smith@example.edu \
    Key=fund_org,Value=BIOLOGY-GRANTS-2025 \
    Key=project_id,Value=genomics-seq
```

Or enforce via AWS Organizations tag policies.

### GCP

Apply labels (GCP's equivalent of tags):
```bash
gcloud compute instances add-labels my-instance \
  --labels=pi_email=smith@example.edu,fund_org=biology-grants-2025
```

Note: GCP labels have restrictions (lowercase, no special characters). Use a mapping layer in your preprocessor.

## Tag-to-FOCUS Mapping

Tags flow into the FOCUS `Tags` column as JSON:

```json
{
  "pi_email": "smith@example.edu",
  "fund_org": "BIOLOGY-GRANTS-2025",
  "project_id": "genomics-seq",
  "cost_center": "CC-12345",
  "end_date": "2025-06-30"
}
```

OpenChargeback configuration maps these to internal fields:
```yaml
tag_mapping:
  pi_email: "pi_email"
  project_id: "project_id"
  fund_org: "fund_org"
  cost_center: "cost_center"
  # Custom reference fields (map to your institution's tags)
  reference_1: "grant_number"
  reference_2: "request_id"
```

## Lifecycle Tags

For grant and project lifecycle management:

### Warning Thresholds

| Days Before End | Warning Level | Statement Message |
|-----------------|---------------|-------------------|
| 180+ | None | No warning |
| 90-180 | Informational | "Project ending in X months" |
| 30-90 | Warning | "Plan your wind-down" |
| 1-30 | Urgent | "Final month - complete wind-down" |
| 0 | Expired | "Project has ended - charges flagged" |
| Past reconciliation | Closed | "Project closed - provide alternate funding" |

### Example Timeline

```
Project: genomics-seq
end_date: 2025-06-30
reconciliation_end: 2025-09-30

Jan 2025: "Project ending June 30, 2025 (6 months)"
Apr 2025: "Project ending in 3 months - plan your wind-down"
Jun 2025: "Final month - time to close up shop"
Jul 2025: "Project ended - charges flagged for review"
Oct 2025: "Past reconciliation - provide alternate funding"
```

## Enforcement

### Soft Enforcement (Recommended)

Charges with missing or invalid tags are **flagged for review** rather than blocked:
- Resources still function in cloud
- Charges appear in review queue
- Administrator resolves attribution

### Hard Enforcement (Optional)

Use cloud provider policies to prevent resource creation without tags:
- Azure Policy: Deny resources without required tags
- AWS Service Control Policies: Require tags for specific services
- GCP Organization Policies: Label requirements

## Migration

### Existing Resources

For resources created before tagging requirements:

1. Audit untagged resources
2. Contact resource owners
3. Apply tags retroactively
4. Future charges will be attributed correctly

### Retroactive Attribution

For historical charges without tags:
1. Import data normally (charges will be flagged)
2. Review flagged charges
3. Approve with correct attribution (may require manual database update)

## Best Practices

1. **Tag at creation**: Apply tags when resources are created, not after
2. **Use automation**: Infrastructure as Code (Terraform, ARM, CloudFormation) should include tags
3. **Regular audits**: Periodically check for untagged resources
4. **Documentation**: Document your tag values in a central registry
5. **Consistency**: Use the same tag values across cloud providers

## Questions?

For questions about tag requirements or configuration, contact your Research Computing billing administrator.
