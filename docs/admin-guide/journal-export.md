# Journal Export

This guide covers exporting billing data for your accounting system (Banner, Workday, PeopleSoft, etc.).

> **Note:** The monthly [close package](billing-workflow.md#step-6-download-the-close-package)
> — the deterministic hashed archive handed to research accounting — bundles the GL
> as **`journal.csv`**: the balanced, account-coded **Custom Template (GL)** export
> described below, the file your ERP actually imports. It also bundles
> **`journal_summary.csv`**, the human-readable PI/project/service rollup, clearly
> labeled a convenience view rather than the handoff. Use the standalone exports
> below for ad-hoc needs; the package is the canonical month-end handoff.

## Export Formats

OpenChargeback supports multiple export formats to match your institution's needs.

### Standard Detail (web UI)

One row per charge. Best for audit trails and detailed analysis.

| Column | Description |
|--------|-------------|
| period | Period (YYYY-MM) |
| pi_email | PI's email address |
| project_id | Project identifier |
| fund_org | Fund/org code |
| service_name | Service category |
| resource_id | Resource identifier |
| resource_name | Resource display name |
| billed_cost | Billed cost |
| list_cost | List (undiscounted) cost, if available |
| discount_amount | Discount, if available |

The CLI `export-journal` command produces a similar detail format, aggregated by
PI / project / service (columns: BillingPeriod, PIEmail, ProjectID, FundOrg,
ServiceName, Amount, ResourceCount).  The CLI only implements this one format, and
refuses any other `--format` rather than quietly writing this one.  For the balanced
GL from a script, use `openchargeback export-package` — its `journal.csv` is the
Custom Template (GL) export.

### Summary by PI/Project (web UI)

Aggregated totals. Best for simple charge summaries.

| Column | Description |
|--------|-------------|
| period | Period |
| pi_email | PI's email |
| project_id | Project |
| fund_org | Fund/org code |
| total_cost | Sum of all charges |
| charge_count | Number of charges |

### General Ledger (web UI)

A simple double-entry format.  Creates one **debit** row per fund/org (the sum
of that fund/org's charges) and a single balancing **credit** row to a
hardcoded `CLOUD-CLEARING` account.

| Column | Description |
|--------|-------------|
| period | Period |
| account | Fund/org code (debits) or `CLOUD-CLEARING` (credit) |
| description | "Cloud computing charges - {period}" |
| debit | Debit amount |
| credit | Credit amount |

This format does **not** use account codes, `fund_org_regex` parsing, or
per-source credit fund/orgs — those belong to the Custom Template export below.
If your institution needs real GL account coding, use the template export.

### Custom Template (GL)

Uses a Jinja2 template for your institution's specific format.  This is the
exporter that builds true balanced GL entries:

- **Debit entries**: Charges to each PI's fund_org (expense), with account
  codes resolved from charge tags, per-source config, or `journal.default_account`
- **Credit entries**: Offsetting entries to each service provider's configured
  fund_org (revenue). A source with **no** configured `fund_org` is credited to
  `journal.clearing_fund_org` (or a visible `CLEARING-<source>` placeholder if
  that too is unset) rather than dropped — so the journal **always balances**.
  The exporter asserts debits equal credits before returning; an unbalanced
  journal is a hard error, never a silently shipped file.
- **Zero-dollar lines are omitted**: a fund/source combination whose charges
  net to exactly `$0.00` moves nothing — the dollars are already reflected in
  the PI's invoice — so it produces no GL row. This never affects the balance
  (a `$0.00` line adds nothing to either side) and keeps the handoff clean for
  ERPs that reject zero-dollar rows. Zero-cost activity still appears on the
  statement and in `journal_summary.csv`; it just isn't a ledger transfer.

All of the `journal:` configuration below (fund/org parsing, account codes,
credit fund/orgs) applies to this format.  See [Templates](templates.md) for
template customization.

The template (`journal_gl.csv`) ships inside the package, so this export works
out of the box — including in the Docker image. Dropping a `journal_gl.csv` into
your own `templates/` directory still overrides it.

---

## Configuration

These settings apply to the **Custom Template** export.

### Fund/Org Parsing

The `fund_org_regex` extracts components from fund/org strings:

```yaml
journal:
  # Example: "BIOLOGY-GRANTS-2025" → orgn="BIOLOGY", fund="GRANTS-2025"
  fund_org_regex: "^(?P<orgn>[^-]+)-(?P<fund>.+)$"

  # Example: "123456-1234" → fund="123456", orgn="1234"
  fund_org_regex: "^(?P<fund>\\d{6})-(?P<orgn>\\d{4})$"
```

Named capture groups (`?P<name>`) define the extracted fields.

### Account Codes

Default GL account code for charges:

```yaml
journal:
  default_account: "54000"  # General computing charges
```

Per-source overrides:

```yaml
imports:
  known_sources:
    - name: AWS
      account_code: "54100"  # Cloud computing
    - name: HPC
      account_code: "54200"  # HPC computing
    - name: Storage
      account_code: "54300"  # Storage services
```

### Credit Fund/Org

Where credits post for each service:

```yaml
imports:
  known_sources:
    - name: AWS
      fund_org: IT-CLOUD-AWS      # IT receives credit
    - name: HPC
      fund_org: IT-HPC-SERVICES   # HPC center receives credit
```

---

## How Debit/Credit Works (Custom Template export)

For each billing period, the template export creates balanced entries:

### Example

Period 2025-01 has:
- $1,000 AWS charges to BIOLOGY-GRANTS
- $500 AWS charges to PHYSICS-RESEARCH
- $750 HPC charges to BIOLOGY-GRANTS

**Debit Entries** (charge the departments):

| Fund/Org | Account | Amount | Description |
|----------|---------|--------|-------------|
| BIOLOGY-GRANTS | 54100 | $1,000 | AWS 2025-01 charges |
| PHYSICS-RESEARCH | 54100 | $500 | AWS 2025-01 charges |
| BIOLOGY-GRANTS | 54200 | $750 | HPC 2025-01 charges |

**Credit Entries** (revenue to IT):

| Fund/Org | Account | Amount | Description |
|----------|---------|--------|-------------|
| IT-CLOUD-AWS | 54100 | $1,500 | AWS 2025-01 charges |
| IT-HPC-SERVICES | 54200 | $750 | HPC 2025-01 charges |

Total debits ($2,250) = Total credits ($2,250) ✓

---

## Exporting

### Via Web UI

1. Go to **Journal Export**
2. Select period
3. Choose format
4. Click **Download**

### Via CLI

```bash
# The CLI's only format: detail aggregated by PI / project / service
openchargeback export-journal --period 2025-01

# Custom output path
openchargeback export-journal --period 2025-01 --output ./accounting/jan.csv
```

### Output Location

Web UI exports download directly in the browser.  CLI exports are saved to
`instance/output/journals/` by default (configurable via `output.journal_dir`):

```
instance/output/journals/
├── journal_2025-01_20250205_120000.csv
├── journal_2025-01_20250205_143022.csv  # Re-export
└── journal_2025-02_20250305_090000.csv
```

Filenames include timestamp to prevent overwrites.

---

## Validation

Before sending to accounting, verify:

### Totals Match

```bash
# Sum of debit amounts should equal sum of credit amounts
awk -F, 'NR>1 {debit+=$7; credit+=$8} END {print "Debit:", debit, "Credit:", credit}' journal.csv
```

### All Fund/Orgs Valid

```bash
# Check for unexpected fund/org values
awk -F, 'NR>1 {print $1"-"$2}' journal.csv | sort -u
```

### Period Correct

Verify all entries are for the expected billing period.

---

## Integration Examples

### Banner Upload

Banner expects specific column ordering. Use a custom template:

```jinja2
FUND,ORGN,ACCT,PROG,ACTV,LOCN,DR_AMT,CR_AMT,DESCRIPTION
{%- for entry in entries %}
{{ entry.fund }},{{ entry.orgn }},{{ entry.account }},{{ entry.program }},{{ entry.activity }},{{ entry.location }},{% if entry.is_debit %}{{ "%.2f"|format(entry.amount) }}{% endif %},{% if entry.is_credit %}{{ "%.2f"|format(entry.amount) }}{% endif %},{{ entry.description|truncate_desc }}
{%- endfor %}
```

### Workday Integration

For Workday, you may need to add additional fields. Modify the template to include company, cost center, or other Workday-specific fields.

### PeopleSoft

PeopleSoft journal imports typically require:
- Business unit
- Journal ID
- Journal date
- Account, fund, department codes

Customize the template to match your PS configuration.

---

## Troubleshooting

### "Fund/org doesn't match pattern"

Check the `fund_org_regex` configuration. Test with:

```python
# The same engine OpenChargeback uses (RE2: no lookarounds or backreferences)
from openchargeback.patterns import match
m = match(r"^(?P<orgn>[^-]+)-(?P<fund>.+)$", "BIOLOGY-GRANTS-2025")
print(m.groupdict())  # {'orgn': 'BIOLOGY', 'fund': 'GRANTS-2025'}
```

### "Missing account code"

Ensure either:
1. `journal.default_account` is set, or
2. Each source has `account_code` configured

### "Journal doesn't balance"

The Custom Template (GL) export balances by construction — every debit gets an
offsetting credit, and the exporter asserts debits equal credits before it
returns. If you ever see the balance assertion fail, it points to a real bug,
not a config gap; capture the period and file it.

What a missing source `fund_org` *does* cause is credits landing in a placeholder
`CLEARING-<source>` account instead of a real one. To route them somewhere
meaningful, set each source's `fund_org` (or a global `journal.clearing_fund_org`).
The entry still balances either way.
