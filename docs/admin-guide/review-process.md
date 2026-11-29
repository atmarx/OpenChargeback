# Review Process

This guide covers the charge review workflow, including automatic flagging rules and manual review procedures.

## Why Review?

Not all charges should be billed automatically. Some require manual verification:

- Missing attribution (who should pay?)
- Unusual charges (GPU burst, unexpected services)
- Data quality issues (malformed tags, wrong period)
- Policy compliance (fund/org format, project approval)

Flagged charges are **excluded from statements** until approved, ensuring no incorrect bills are sent.

---

## Automatic Flagging Rules

Charges are automatically flagged based on configuration rules.

### Missing Required Tags

Charges without required attribution tags are flagged:

| Tag | Flag Reason |
|-----|-------------|
| `project_id` | `missing_project` - No project context |
| `fund_org` | `missing_fund_org` - No billing code |

A missing `pi_email` tag is different: the row cannot be attributed at all, so
it is **skipped** during import and reported as an error ("Missing pi_email
tag") rather than flagged.

### Fund/Org Validation

If `fund_org_patterns` is configured, charges with non-matching fund/org codes are flagged:

```yaml
review:
  fund_org_patterns:
    - "^\\d{6}-\\d{4}$"     # 123456-1234
    - "^[A-Z]+-[A-Z]+-\\d{4}$"  # DEPT-PROJECT-2024
```

Charges that don't match any pattern are flagged as `invalid_fund_org`.

### Pattern-Based Flagging

Custom patterns flag specific charge types for review:

```yaml
review:
  flag_patterns:
    - ".*gpu.*"           # GPU instances
    - ".*p4d\\..*"        # P4d instances (ML training)
    - ".*training.*"      # Training workloads
    - ".*research-storage.*"  # Research storage
```

Patterns are matched against `ServiceName` and `ResourceName`.

### Pattern Syntax: RE2

Every pattern you write here — flag patterns, fund/org patterns,
`imports.paid_centrally` rules and `journal.fund_org_regex` — runs on
[RE2](https://github.com/google/re2/wiki/Syntax), not Python's `re`.

That's a safety choice.  Python's engine backtracks, and some patterns
(`^(.+)+X$` is the classic) take time exponential in the length of the text
they're matched against.  One such pattern and one long ResourceId froze a
whole instance during an import, and the pattern was saved to config.yaml, so
restarting didn't clear it.  RE2 runs in time linear in the input, whatever
the pattern.

What you give up: **lookarounds** (`(?=`, `(?!`, `(?<=`, `(?<!`) and
**backreferences** (`\1`).  Anchors, character classes, alternation,
repetition and named groups like `(?P<fund>...)` all work as before.  `\d`
and `\w` match ASCII only.  A pattern RE2 can't run is refused when you save
it on the Settings page, or when the config loads, with the reason.

### Period Mismatch

When importing with `--period`, charges with different `BillingPeriodStart` dates are flagged as `period_mismatch`.

---

## Reviewing Charges

### Via Web UI

1. Navigate to **Review Queue**
2. Flagged charges are listed with:
   - Charge details (service, resource, cost)
   - Flag reason
   - PI/project attribution (if available)
3. For each charge, choose:
   - **Approve**: Include in billing
   - **Reject**: Remove from system

### Via CLI

```bash
# List all flagged charges
openchargeback review list

# Filter by period
openchargeback review list --period 2025-01

# (Filtering by flag reason is available in the web Review Queue, not the CLI.)

# Approve specific charge
openchargeback review approve --id 12345

# Bulk approve all for period
openchargeback review approve --period 2025-01

# Reject a charge
openchargeback review reject --id 12345
```

---

## Review Decisions

### When to Approve

- **Missing tags but known**: You know who should pay and can verify
- **Pattern match but valid**: GPU usage is approved for this project
- **Period mismatch but correct**: Late billing from provider is expected

### When to Reject

- **Duplicate charge**: Same charge imported twice
- **Test/sandbox data**: Non-production charges
- **Billing error**: Charge should not exist
- **Wrong attribution**: Will be re-imported with corrections

### When to Defer

If you can't make a decision:
1. Leave charge flagged
2. Contact PI or project owner
3. Document in notes
4. Approve or reject after clarification

---

## Bulk Operations

### Approve All for Period

After verifying flagged charges are acceptable:

```bash
openchargeback review approve --period 2025-01
```

> **Caution**: Only use after manually reviewing the list.

### Approve by Reason

Approve all charges with a specific flag reason:

```bash
# Not yet implemented - review individually or by period
```

---

## Audit Trail

All review actions are logged:

| Field | Description |
|-------|-------------|
| `charge_id` | The reviewed charge |
| `action` | `approved` or `rejected` |
| `user` | Who performed the action |
| `timestamp` | When the action occurred |
| `reason` | Optional notes |

This audit trail is preserved even after period finalization.

---

## Configuration Tips

### Balancing Strictness

Too strict (many flags):
- Review overhead increases
- Statements delayed
- Team frustration

Too lenient (few flags):
- Incorrect bills sent
- PI complaints
- Accounting issues

Start strict and loosen patterns as you learn your data quality.

### Common Pattern Examples

```yaml
review:
  flag_patterns:
    # High-cost services
    - ".*gpu.*"
    - ".*p4d\\..*"
    - ".*ml\\..*"

    # Storage tiers
    - ".*glacier.*"
    - ".*archive.*"

    # Development/test (shouldn't be billed)
    - ".*-dev-.*"
    - ".*-test-.*"
    - ".*sandbox.*"

  fund_org_patterns:
    # Standard format: 6 digits, dash, 4 digits
    - "^\\d{6}-\\d{4}$"

    # Department format: DEPT-PROJECT-YEAR
    - "^[A-Z]{2,8}-[A-Z0-9-]+-\\d{4}$"

    # Grant format: starts with GR
    - "^GR-\\d{6}$"
```

### Testing Patterns

Before deploying new patterns:

1. Export current charges to CSV
2. Test the pattern against the data (Settings → *Test Against Charges* runs
   it the same way an import will)
3. Count expected matches
4. Verify false positives are acceptable

---

## Troubleshooting

### Too Many Flagged Charges

1. Review your patterns - may be too broad
2. Check source data quality
3. Consider fixing at source rather than reviewing

### Missing Expected Flags

1. Verify patterns are correct regex
2. Check pattern is matching correct fields
3. Test pattern manually against sample data

### Charges Disappearing from Statements

Flagged charges are excluded. Check the review queue for unapproved items.
