# Azure Tag-Behavior Test

When a tag value changes in the middle of a month, does Azure's FOCUS export
keep the old value on usage from *before* the change, or rewrite it?  The
answer decides when your automation is allowed to switch a research group's
funding.  Microsoft doesn't document it, so this test measures it in your own
tenant.  It takes about a week and costs about $1.20.

The script is [`tools/azure/tag-behavior-test.sh`](../../../tools/azure/tag-behavior-test.sh).
It reads the export with `tools/azure/focus_tag_report.py`, the same way
OpenChargeback reads it.

## Why this exists

What Microsoft says about **inherited** tags (resource group and subscription
tags copied onto usage rows by Cost Management):

- "Any update to the setting or the tags being inherited takes effect for the
  current month."
- The setting applies tags "to current month's usage data of child resources."
- The one worked example is for *enabling* inheritance: "if the tag
  inheritance setting is enabled on October 20, child resource usage records
  are updated from October 1 using the tags that existed on October 20."
- Updates take "about 8-24 hours."

What it doesn't say: whether a **changed** value is re-applied to the days
before the change.  The natural reading is yes, the whole month gets
rewritten.  Nobody has shown it.

What Microsoft says about **plain resource tags**: they're "only included in
usage data while the tag is applied to the resource – tags aren't applied to
historical data or to future data, after the tag is removed."  That suggests
earlier usage keeps the old value, but it's written about removing a tag, not
changing one.

The test answers both, plus one more question: when a resource and its
resource group carry the same key, which value lands on the row?

## What the test builds

| Thing | Where | Tags |
|---|---|---|
| Resource group `rg-ocb-tagtest` | the subscription | `ocb_test_inherit=before`, `ocb_test_both=rg-before` |
| Standard static public IP `pip-ocb-tagtest` | in that RG | `ocb_test_direct=before`, `ocb_test_both=res-before` |
| Storage account (random name) | its own RG, `rg-ocb-tagtest-export` | none |
| Daily month-to-date FOCUS export `ocb-tagtest-focus` | subscription scope | |

Each key isolates one mechanism:

- **`ocb_test_inherit`** is on the RG only.  It can reach the IP's usage rows
  only through tag inheritance.
- **`ocb_test_direct`** is on the IP only: a plain resource tag.
- **`ocb_test_both`** is on both, so its value shows which one wins.

The public IP bills every hour whether anything uses it, so every day has a
row.  The storage account lives in a separate RG so its own rows can't muddy
the verdict.

At the flip, all three keys change to their `after` values at once.

## Prerequisites

- **An EA or MCA subscription.**  MOSP pay-as-you-go can't export FOCUS, and
  Sponsorship, Azure for Students and classic CSP offers aren't in Cost
  Management at all.  `preflight` reads the subscription's offer and warns.
- **Prefer a sandbox subscription.**  The inheritance part of the test needs
  tag inheritance **on**, and that's a subscription-wide setting (see below).
- **Azure CLI**, signed in as a **user** (`az login`).  The script calls
  `az ad signed-in-user show`, which doesn't work for a service principal.
- **Python 3** for the report, plus `bash`, GNU `date`, and `awk`.
- **Timing:** start on the **6th or later**, with at least **8 days left** in
  the month.  The days before and after the flip must fall in the same month.
  Days 1–5 carry an extra daily run that refreshes the *prior* month, which
  would muddy the snapshots.  `preflight` checks both.

### Roles, per step

| Step | Needs |
|---|---|
| `preflight` | Reader on the subscription; **Cost Management Reader** to read the inheritance setting |
| `enable-inheritance` | **Cost Management Contributor** on the subscription |
| `setup` | **Contributor** on the subscription for the RGs, IP, storage, export and provider registration.  Its two role grants (your own **Storage Blob Data Reader**, and the export identity's **Storage Blob Data Contributor**) also need `Microsoft.Authorization/roleAssignments/write`, so **Owner** is simplest.  If you only have Contributor, the script prints what to ask an Owner for |
| `snapshot` | Permission to run the export, plus **Storage Blob Data Reader** on the test storage account.  Owner and Contributor don't include blob data access |
| `flip`, `teardown` | Contributor (tag writes, deletes) |

### The inheritance decision, and its blast radius

`preflight` prints the subscription's tag inheritance setting.  If it's off,
`ocb_test_inherit` will come back ABSENT and you only learn about plain
resource tags.  To test inheritance too:

```bash
./tag-behavior-test.sh enable-inheritance
```

That's a separate command with a typed confirmation, for a reason.  It turns
inheritance on for the **whole subscription**: within 8–24 hours, every
resource group and subscription tag gets applied to every child resource's
usage rows **for the current month**.  Precedence stays at the default (the
resource's own tag wins).  If OpenChargeback already bills this subscription,
this month's attribution can change.  That's why a sandbox subscription is the
right place for this test.

The script never turns inheritance off.  If you enabled it only for the test,
turn it off yourself afterward in Cost Management → Settings → Tag
inheritance.

## Timeline

Run everything from one working directory: the script keeps its settings in
`./.tagtest-state` and downloads into `./snapshots/`.

| Day | Command | What happens |
|---|---|---|
| 0 (the 6th or later) | `preflight`, then `setup` | Builds everything with `before` values.  The export runs daily |
| 2–3 | `snapshot pre-flip` | Triggers a run, waits up to 4 hours for the new manifest, downloads that run.  This is the baseline |
| same day, right after | `flip` | Changes all three keys to `after` and records the time |
| 5–6 | `snapshot day-3` | Triggers and downloads a later run |
| same day | `report` | The verdict |
| after | `teardown` | Deletes the export and both RGs |

You need at least one full day of usage before the flip in the baseline.  Two
days is safer: usage takes time to show up in Cost Management.

## The commands

All commands run as `./tools/azure/tag-behavior-test.sh <command>`.  Settings
come from environment variables, and `setup` saves them for the later steps:
`SUB`, `LOCATION` (default `eastus`), `RG`, `EXPORT_RG`, `SA`, `EXPORT`,
`FOCUS_VERSION` (default `1.0r2`).

- **`preflight`** shows who you're signed in as and which subscription and
  offer you're on, plus the inheritance setting, the days left in the month,
  and the roles you hold.  It changes nothing.
- **`enable-inheritance`**: see above.
- **`setup`**:
  - registers `Microsoft.CostManagementExports`
  - creates the test RG and IP with their `before` tags, plus the storage
    account in its own RG
  - grants you Storage Blob Data Reader on the storage account
  - creates the FOCUS export: `FocusCost`, daily, month-to-date, dataset
    `1.0r2`, `CreateNewReport` so each run gets its own folder
  - grants the export's managed identity Storage Blob Data Contributor.  The
    portal does that for you; REST doesn't.
- **`snapshot NAME`** runs the export now, then polls every 5 minutes for a
  `manifest.json` newer than the request (up to 4 hours).  It downloads that
  run into `snapshots/NAME`.  If the run lands later, re-run with `SKIP_RUN=1`
  to download the newest run without triggering another.
- **`flip`** sets the RG's tags to `ocb_test_inherit=after` and
  `ocb_test_both=rg-after`, and the IP's to `ocb_test_direct=after` and
  `ocb_test_both=res-after`.  It records `FLIP_AT` in UTC.  It warns if you
  haven't taken a baseline snapshot.
- **`report`** runs the reader over every snapshot, oldest first, with the
  recorded flip time.
- **`teardown`** deletes the export and both resource groups.  It leaves
  `snapshots/` and the inheritance setting alone.

## Reading the report

**First, one section per snapshot.**

- **It opens with a diagnostics line**, `Tags cells: N matched rows, X empty,
  Y not JSON`.  On Azure, "not JSON" should be zero.  If it isn't,
  OpenChargeback can't read tags from those rows either, and the reader
  prints a sample.  A `Prefixed key` line means the key arrived with a prefix
  that OCB's `tag_mapping` would have to match exactly.
- **Then a table.**  Each row is one day of one resource, with columns
  `inherit`, `direct` and `both` for the three keys.  Rows are labeled:
  - `pre`: before the flip day
  - `flip`: the flip day itself, which is mixed by nature and never judged
  - `post`: after the flip day

  `(absent)` means the row had no such tag.  Several values joined by `|`
  mean different rows that day disagreed.

**Then the verdict, from the latest snapshot, judged on the pre-flip days
only:**

| Line | Says | Means for your automation |
|---|---|---|
| `ocb_test_inherit  REWRITTEN` | Pre-flip usage now carries the new RG value | A mid-month RG tag change re-tags the whole current month.  Switch funding only on the 1st, and mind the days-1–5 caveat in the [Tag Specification](../TAG-SPECIFICATION.md#azure) |
| `ocb_test_inherit  POINT-IN-TIME` | Pre-flip usage kept the old RG value | Inherited tags stick to the day they applied.  Mid-month switches split the month cleanly |
| `ocb_test_inherit  ABSENT` | No inherited value on any pre-flip row | Inheritance is off, or hasn't applied yet.  Wait 24 hours and snapshot again |
| `ocb_test_direct   POINT-IN-TIME` | The resource tag kept its old value | What Microsoft's wording suggests |
| `ocb_test_direct   REWRITTEN` | The resource tag was rewritten too | A surprise worth reporting.  Then no tag change is safe mid-month |
| `ocb_test_both     the resource tag wins` | `res-*` values on the rows | Default precedence.  A stale resource tag beats the RG |
| `ocb_test_both     the inherited RG tag wins` | `rg-*` values on the rows | `preferContainerTags` is on for this subscription |
| `MIXED: [...]` | Some pre-flip days show old values and some new | Probably a snapshot taken mid-propagation (8–24 hours).  Take another snapshot a day later and re-run `report` |

**Last, the strongest evidence: `Same pre-flip rows`.**  With two snapshots,
the reader compares the exact same pre-flip days between the baseline and the
later run:
- `history held` means not one pre-flip value changed.
- Otherwise it lists each change, like
  `2027-01-05 pip-ocb-tagtest ocb_test_inherit: before -> after`.  That's a
  rewrite caught in the act, not inferred from a single file.

`No usage dated before ... Nothing to judge yet` means the latest snapshot has
no pre-flip days for the test RG.  Usually the baseline was taken too soon
after `setup`.

## Cost

| Item | Price | Over the test |
|---|---|---|
| Standard static public IPv4 | $0.005/hour (Azure retail price, East US) | about $0.12/day, about $1.20 for ten days |
| Storage account (a few small CSV runs) | pennies | |
| The export | no charge beyond storage | |

## Teardown, and what to do with the result

```bash
./tools/azure/tag-behavior-test.sh teardown
```

Then:

1. **Treat `snapshots/` as cost data.**  The export is at subscription scope,
   so the files hold every row in the subscription, not just the test RG.
   Keep the `report` output and delete the snapshots, or store them wherever
   your cost data lives.
2. **Turn inheritance off** if you enabled it only for this test.
3. **Post the result** on the #openchargeback board.  Include:
   - the `report` verdict lines and the `Same pre-flip rows` section
   - the agreement type (EA or MCA)
   - the date
4. **Update the [Tag Specification](../TAG-SPECIFICATION.md#azure).**  Replace
   "probably rewrites the whole month … not documented, test it" with what you
   measured, and say when and on which agreement type.  Then update the
   matching bullet in the [Azure guide](README.md#mechanism-1-tag-inheritance-the-fall-through-engine).
