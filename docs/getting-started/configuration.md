# Configuration

OpenChargeback uses a YAML configuration file. Copy `config.example.yaml` to `instance/config.yaml` and customize for your environment.

## Minimal Configuration

```yaml
dev_mode: true  # Start in dev mode (emails go to files)

database:
  path: ./instance/billing.db

web:
  enabled: true
  secret_key: "generate-a-real-secret-key"
  users:
    admin:
      email: admin@example.edu
      display_name: Admin User
      password_hash: "$2b$12$..."  # bcrypt hash
      role: admin
```

## Full Configuration Reference

```yaml
# Development mode:
# - Emails go to files instead of SMTP
# - Enables "Reset Data" options in Settings
# Future: Consider always writing email files (audit trail) with dev_mode only gating SMTP
dev_mode: false

# Currency symbol for display (e.g., "$", "€", "£")
currency: "$"

database:
  path: ./instance/billing.db

# SMTP settings for email delivery
smtp:
  host: smtp.example.edu
  port: 587
  use_tls: true
  username: ${SMTP_USER}      # Environment variable expansion
  password: ${SMTP_PASSWORD}

email:
  from_address: hpc-billing@example.edu
  from_name: Research Computing Billing
  subject_template: "Research Computing Charges - {billing_period}"

# Map your FOCUS CSV tag names to internal fields
# See: integrations/TAG-SPECIFICATION.md
tag_mapping:
  pi_email: "pi_email"        # Required: PI's email address
  project_id: "project"       # Project identifier
  fund_org: "fund_org"        # Fund/org code for accounting
  cost_center: "cost_center"  # Optional cost center
  account_code: "account_code"  # Optional GL account code per charge

output:
  pdf_dir: ./instance/output/pdfs
  journal_dir: ./instance/output/journals
  email_dir: ./instance/output/emails  # Used in dev_mode
  archive_dir: ./instance/output/archive  # Retained originals of uploaded source files; feeds the monthly close package

logging:
  level: INFO                     # DEBUG, INFO, WARN, ERROR
  format: splunk                  # "splunk" (key=value) or "json"
  file: ./instance/logs/openchargeback.log  # Optional file output

# Web interface settings
web:
  enabled: true
  host: 127.0.0.1
  port: 8000
  secret_key: ${WEB_SECRET_KEY}
  session_lifetime_hours: 8
  users:
    admin:
      email: admin@example.edu
      display_name: Admin User
      password_hash: "$2b$12$..."  # bcrypt hash
      role: admin
      recovery: true  # Bypasses DB auth for emergency recovery
  password_requirements:
    min_length: 8
    require_uppercase: false
    require_lowercase: false
    require_numbers: false
    require_special_chars: false
  # Only if a proxy rewrites the Host header: the address browsers actually
  # use, so form posts aren't refused as cross-site (see Security >
  # Authentication).  Exact origins, no wildcards.
  trusted_origins: []

# Automatic charge flagging rules
review:
  flag_patterns:
    - ".*gpu.*"           # Flag GPU instances for review
    - ".*training.*"      # Flag ML training jobs
  fund_org_patterns:
    - "^\\d{6}-\\d{4}$"   # Valid fund/org format — also settles its case

# Known import sources (for web UI auto-detection and journal exports)
imports:
  known_sources:
    - name: AWS
      pattern: aws
      fund_org: IT-CLOUD-AWS      # Fund/org for journal credit entries
      account_code: "54100"       # Default GL account code
    - name: Azure
      pattern: azure
      fund_org: IT-CLOUD-AZURE
      account_code: "54100"
    - name: HPC
      pattern: hpc
      fund_org: IT-HPC-COMPUTE
      account_code: "54200"

# Journal/GL export configuration
journal:
  # Regex to parse fund_org into components (using named capture groups)
  fund_org_regex: "^(?P<orgn>[^-]+)-(?P<fund>.+)$"

  # Account code validation (optional)
  account_code_regex: "^\\d{5}$"

  # Jinja2 template for GL format (in templates/ directory)
  template: journal_gl.csv

  # Default account code if not on charge or source
  default_account: "54000"

  # Description templates for journal entries
  debit_description: "{source} {period} Research Computing Charges"
  credit_description: "{source} {period} Research Computing Charges"
```

## Environment Variables

Sensitive values can use `${VAR_NAME}` syntax to read from environment variables:

```yaml
smtp:
  username: ${SMTP_USER}
  password: ${SMTP_PASSWORD}
web:
  secret_key: ${WEB_SECRET_KEY}
```

Generate a secret key:
```bash
python -c "import secrets; print(secrets.token_hex(32))"
```

## Password Hashing

User passwords must be bcrypt hashed:

```python
import bcrypt
hash = bcrypt.hashpw(b"your-password", bcrypt.gensalt()).decode()
print(hash)
# Output: $2b$12$<your-own-unique-hash>  (never reuse a hash from the docs)
```

Or use the command line:
```bash
python -c "import bcrypt; print(bcrypt.hashpw(b'yourpassword', bcrypt.gensalt()).decode())"
```

## Import Source Auto-Detection

When uploading files via the web interface, OpenChargeback auto-detects the source and billing period from filenames.

**Source Detection**: Filenames are matched against the `pattern` values in `known_sources`. Patterns are matched case-insensitively and checked longest-first for specificity.

```
# Example filename matching:
aws_billing_2025-01.csv      → matches "aws"        → AWS
it_storage_2025-01.csv       → matches "it_storage" → IT Storage
storage_report_2025-01.csv   → matches "storage"    → Storage
```

**Period Detection**: The importer looks for date patterns in filenames:

| Pattern | Example | Detected Period |
|---------|---------|-----------------|
| `YYYY-MM` | `aws_2025-01.csv` | 2025-01 |
| `YYYY_MM` | `hpc_2025_01.csv` | 2025-01 |
| `YYYYMM` | `billing_202501.csv` | 2025-01 |
| `YYYY-Q#` | `report_2025-Q1.csv` | 2025-01 |

**Configuring Sources**: Add sources with unique, non-overlapping patterns:

```yaml
imports:
  known_sources:
    - name: IT Storage
      pattern: it_storage     # More specific
    - name: Research Storage
      pattern: research_storage
    - name: Storage
      pattern: storage        # Generic fallback
```

### Tag normalization

The same project gets tagged `genomics-seq`, `Genomics-Seq` and `GENOMICS-SEQ`
in one export. Read literally that is three projects for one PI. On import,
`pi_email` and `project_id` are trimmed and lowercased so they are not; every
tag is trimmed, so a value of `"   "` counts as absent and trips the
missing-tag review flag instead of billing to a nameless project.

`fund_org` is only trimmed. That exact string is posted to the general ledger,
so its case is not OpenChargeback's to invent — it is taken from
`review.fund_org_patterns`, which has already declared what a valid code looks
like. A pattern written with a definite case (`[A-Z]`) conforms the value to
it; a case-agnostic one leaves it as tagged.

The original tag text is kept on every charge in `raw_tags` regardless. See
[the tag specification](../integrations/TAG-SPECIFICATION.md) for the full
contract.

### Import bounds

A 15 MB vendor export is roughly 72,000 FOCUS rows and imports in about
fifteen seconds. Nothing stops a file ten times that — and an unbounded import
does not fail cleanly. It runs until whatever sits in front of the app gives
up, and the operator gets a gateway error that reads like a crash rather than
a limit. These settings make the ceiling a stated policy, with the number in
the refusal:

```yaml
imports:
  max_upload_mb: 64            # Whole POST body, so it covers multi-file uploads
  max_rows_per_file: 1000000   # Checked after parse, before any row is written
  max_errors_reported: 100     # Per-row errors kept; the rest are counted
  temp_dir: ./instance/tmp     # Where uploads spool while being parsed
```

| Setting | Default | What it bounds |
|---------|---------|----------------|
| `max_upload_mb` | 64 | The whole upload request. Refused with a `413` before the body is buffered, so an oversized file is rejected immediately rather than after the transfer. |
| `max_rows_per_file` | 1,000,000 | Row count, checked once the CSV is parsed and before any row is written. Over the limit, **nothing is imported** — the file is refused whole, not half-applied. |
| `max_errors_reported` | 100 | How many per-row errors are retained. A file that is wrong in a systematic way — every row missing `pi_email`, say — would otherwise build one error string per row. The rest are counted, and the count is reported. |
| `temp_dir` | `./instance/tmp` | Where an upload is spooled and staged while it is parsed. Defaults to the instance directory rather than `/tmp` — see below. |

#### Resources the institution pays for itself

Some resources show up on the provider's bill but shouldn't be charged back
through OpenChargeback.  Typically IT pays for a shared platform directly, and
something else bills its usage to PIs.  For example, an AI gateway like
LiteLLM meters calls to an Azure AI Foundry deployment and produces its own
FOCUS export.  Those resources are usually untagged, so without a rule every
one of their rows is refused as `Missing pi_email tag`.  That buries the
refusals you actually need to see, and their cost isn't totaled anywhere.

Name them instead:

```yaml
imports:
  paid_centrally:
    - name: Azure AI Foundry          # shown on the import result and log
      column: ServiceName             # ResourceId, ResourceName or ServiceName
      pattern: "^Foundry"             # case-insensitive regex, searched
    - name: Shared AI gateway
      column: ResourceId
      pattern: "/resourceGroups/rg-ai-gateway/"
```

A row that matches any rule is **never billed, never flagged and never an
error**.  It's counted and totaled under the rule's name on the import result,
in the import log (`central_rows`, `central_cost`) and in the
`import.completed` audit event.  Each import's detail page then shows billed +
paid centrally.  Compare that with the provider's invoice: the difference is
what IT absorbed and what the other system allocated.

A matching row is central **even if it carries tags**.  If another system bills
that spend to PIs, billing it here as well would charge it twice.  The rules
are checked before the tags are read, in the order listed, and the first match
wins.  A bad regex stops the app at startup, not at the first import that
reaches it.

#### Files with some refused rows

A row-level problem, such as a missing `pi_email` or an unreadable cost,
refuses that row and nothing else.  The rest of the file imports.  When that
happens the import still counts as an import.  The file is archived for the
close package and the `import.completed` event is written, with
`rejected_rows` and `rejected_cost` (the refused rows' `BilledCost`, where it
was readable).  The web import shows the refused rows beside the imported
ones, and the CLI still exits non-zero so a script can tell.  A file where
*nothing* lands is a failed import, as before.

#### Why uploads do not use `/tmp`

An upload is written to disk by the web layer **before the application sees
it**. If that disk is small, the request dies inside the multipart parser,
upstream of any code that could explain itself, and the browser gets a bare
`500`.

This is easy to hit and hard to diagnose. Hardened container platforms commonly
mount `/tmp` as a small tmpfs — 128 MB is a typical figure — and the
application has no say in it. So OpenChargeback spools into `imports.temp_dir`,
which defaults to the instance directory the deployment already had to
provision for the database and the archive.

At startup it logs where uploads land and how much room is there:

```
upload_temp_dir path=/app/instance/tmp free_mb=48213 max_upload_mb=64
```

If the configured directory is missing or not writable, it falls back to the
system temp directory and logs `upload_temp_dir_unusable` at **error** level —
the application still starts, because a bad temp path should not take billing
down, but the fallback is never silent. If the volume cannot hold an upload at
the configured limit it logs `upload_temp_dir_too_small` at **warning** level.

Parsing needs room for roughly **twice** the upload: the body is spooled whole,
then each file is staged out of it. A request that would not fit is refused
with a `507` naming the free space, rather than being allowed to fill the disk.

If you raise `max_upload_mb`, raise the body limit on your reverse proxy to
match, or the proxy refuses the upload first and the app never sees it.

Splitting an export by month or by source is usually better than raising the
limit: each import is then its own audit-trail entry, and a bad file costs you
one source to re-do rather than the whole month.

## Public demo mode

`demo:` is for an instance strangers use, like
[ocb.projects.xram.net](https://ocb.projects.xram.net).  It's off unless you
turn it on, and a real deployment never should.

```yaml
demo:
  enabled: true
  username: demo          # printed on every page, login included
  password: demo          # also printed: never a real account's password
  reset_minutes: 60       # must divide 1440; counted from midnight UTC
  samples_dir: /demo/samples   # *.csv here are offered at /demo/samples/<name>
```

With it on, every page carries a banner: the shared sign-in, a countdown to
the next reset, a warning not to upload real data, and download links for
the sample files.  The sample route is public and serves only `*.csv` sitting
directly in `samples_dir`.

The banner only *announces* resets.  Doing them is the deployment's job:
`deploy/demo/entrypoint.sh` keeps the instance on a tmpfs, seeds it, and wipes
it on the same boundaries.  `deploy/demo/` has the rest: the demo's config (a
`recovery: true` admin, so a visitor can't lock the next one out),
`dev_mode: true` so statements' emails are written to files and never sent,
and a 5 MB upload cap.

## Next Steps

- [CLI Reference](../user-guide/cli.md) - Command-line usage
- [Web UI Guide](../user-guide/web-ui.md) - Web interface
- [TAG-SPECIFICATION.md](../integrations/TAG-SPECIFICATION.md) - Required cloud tags
