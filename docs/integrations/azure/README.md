# Microsoft Azure FOCUS Export Guide

This guide shows you how to feed your Microsoft Azure cloud spend into OpenChargeback. Azure Cost Management can export your monthly cost and usage data **natively in FOCUS format** — the exact format OpenChargeback ingests. That makes Azure the simplest integration we have.

> **Don't panic.** Unlike the [Slurm](../slurm/) or Qumulo guides, **there is no preprocessor to write here.** Azure emits FOCUS 1.0+ on its own. Your whole job is three things: (1) put the right tags on your resources, (2) turn on a monthly FOCUS export, and (3) get that file to OpenChargeback. Most of this is point-and-click in the Azure portal. The [Using AI Assistance](#using-ai-assistance-for-implementation) section at the end can write any automation glue you want.

### Must-Read Sections

Before configuring anything, review these:

1. **[Tagging Your Resources (with Fall-Through)](#tagging-your-resources-with-fall-through)** — How attribution tags get onto your charges, and how a college-level default can fall through to a research group's override
2. **[Exporting the Monthly FOCUS Report](#exporting-the-monthly-focus-report)** — The Cost Management export that produces the file OpenChargeback reads
3. **[Delivering the Export to OpenChargeback](#delivering-the-export-to-openchargeback)** — Options for getting the file from Azure Storage to OCB
4. **[Permissions by task](#permissions-by-task)** — Which role each step needs (Owner isn't enough to download the files)
5. **[Using AI Assistance](#using-ai-assistance-for-implementation)** — How to use this doc with Copilot to generate any automation glue

If you need to know what a mid-month tag change does to past usage in your tenant, run the [tag-behavior test](tag-behavior-test.md).  Microsoft doesn't document it.

Everything else is reference material for edge cases and troubleshooting.

---

## Overview

**Goal**: Get Azure cloud charges, correctly attributed to each PI / project / fund-org, into OpenChargeback every month.

**Data Source**: Azure Cost Management **Exports** — the built-in **Cost and usage details (FOCUS)** dataset.

**Billing Model**: Azure already calculates the costs. OpenChargeback reads them straight from the FOCUS file. You don't compute rates, prorate anything, or build a CSV by hand. The only thing you own is **attribution** — making sure each charge carries the tags that tell OCB whose budget it belongs to.

**No preprocessor needed.** Azure's FOCUS export already matches the columns OCB expects (`BilledCost`, `ListCost`, `ContractedCost`, `EffectiveCost`, `ResourceId`, `ResourceName`, `ServiceName`, `Tags`, the billing/charge period columns, and more). You point OCB at the file and ingest.

> **Account types matter.**  Check each subscription, not just the institution's main agreement.  Universities often have an EA or MCA plus a few pay-as-you-go, sponsorship, or credit subscriptions on the side.

| Account / offer type | FOCUS export | Tag inheritance |
|---|---|---|
| Enterprise Agreement (EA) | Yes (enrollment, department, account, subscription, RG) | Yes |
| Microsoft Customer Agreement (MCA), including MCA bought through the Azure website or a partner | Yes | Yes (billing profile or subscription) |
| Microsoft Partner Agreement (MPA) | Yes (customer, subscription, RG) | Yes, for Azure plan subscriptions |
| Pay-as-you-go on the legacy MOSP agreement | No: "Azure MOSP billing scopes and subscriptions don't support FOCUS datasets" | Not listed, so assume no |
| Azure Sponsorship, Azure for Students / Starter, classic CSP | No.  These offers aren't supported by Cost Management at all, so there's no export of any kind | No |

Research credits usually arrive as a Sponsorship offer, so they're invisible to this pipeline.  Cost Management also notes that "costs shown don't include free and prepaid credits."

**A subscription that can't export FOCUS** has two options:
- **Move it under the EA or MCA.**  This is the clean path.
- **Export ActualCost or AmortizedCost and convert it.**  The FinOps toolkit's [FOCUS conversion guide](https://github.com/microsoft/finops-toolkit/blob/dev/docs-mslearn/focus/convert.md) maps the legacy columns: `ChargePeriodStart` = `Date`, `ChargePeriodEnd` = `Date` plus one day, and `Tags` wrapped in `{` `}` if the braces are missing.  That's a preprocessor, so it's no longer a zero-code integration.  It also means no tag inheritance: the tags have to be on the resources themselves.  Whether a MOSP subscription can create even a non-FOCUS export isn't clear from the exports tutorial.  Not documented, test it.

---

## Tagging Your Resources (with Fall-Through)

This is the part that takes thought. Everything else is configuration.

OpenChargeback attributes each charge using the tags in the FOCUS `Tags` column. You decide the tag **names** — OCB maps them in its config — but you need the **values** to land on every billable charge. The hard part in a real institution is hierarchy: a **college owns an outer scope** (a management group, a subscription, or a resource group), but an individual **research group has its own fund-org** at their level. When the research group sets a tag, it should win. When they leave it blank, the charge should **fall through** to the college's default.

Azure gives you two complementary mechanisms to make that happen. Use both.

### The tags OpenChargeback needs

These come from the canonical [Tag Specification](../TAG-SPECIFICATION.md) — link there, don't memorize this:

| Tag | Status | Example value |
|-----|--------|---------------|
| `pi_email` | **Required** | `martinez.sofia@example.edu` |
| `fund_org` | **Required** | `BIOLOGY-GRANTS-2025` |
| `project_id` | Recommended | `climate-modeling` |
| `cost_center` | Recommended | `CC-12345` |
| `account_code` | Optional | `54100` |
| `end_date` | Optional | `2026-06-30` |
| `reconciliation_end` | Optional | `2026-09-30` |

The **tag key names are your institution's choice.** If your team already uses `PIEmail` and `FundOrg`, keep them — you map them to OCB's internal fields in `config.yaml`:

```yaml
tag_mapping:
  pi_email: "pi_email"        # ← left side is OCB's field, right side is your Azure tag key
  fund_org: "fund_org"
  project_id: "project_id"
  cost_center: "cost_center"
```

### Mechanism 1: Tag Inheritance (the fall-through engine)

Azure Cost Management has a setting called **Tag inheritance**. When enabled, it copies **subscription and resource-group tags onto each child resource's usage records** — the billing rows — so a resource doesn't need its own copy of every tag to be attributed correctly.  On MCA it also carries **billing profile and invoice section** tags down.

This is exactly the fall-through model you want, and the precedence rule is the key fact:

> **By default, if a resource has its own tag with the same key, the resource's tag wins. The inherited (outer-scope) tag only fills in where the resource left it blank.**

That's fall-through. The college sets `fund_org=COLLEGE-OF-SCIENCE-GENERAL` on the subscription; a research group sets `fund_org=BIOLOGY-GRANTS-2025` on their own resource group or resource; the research group's value overrides for their charges, and everything else inherits the college default.

**Important nuances:**

- **Inherited tags are applied to the usage records, not to the resources themselves.** The resources stay untouched; only the billing data gets the tag. That's perfect for chargeback — it means you can attribute charges without modifying anyone's infrastructure.
- The default precedence (resource tag wins) is what you want for fall-through. Azure *does* let you flip it so the inherited tag overrides the resource tag — the option is named **"Use the subscription or resource group tag"** (EA) or **"Use the inherited tag"** (MCA). **Leave it at the default** unless you specifically want the college to override the research groups.
- If you flip to inherited-wins, the **highest** scope wins, not the nearest.  On EA, when a subscription tag and a resource-group tag share a key, the **subscription** tag is used.  On MCA, "billing profile is the highest scope, followed by invoice sections, subscriptions and resource groups."  So inherited-wins lets a college default on the subscription override every research group's RG.  That's why the default is right for fall-through.
- After you enable or change the setting, it takes roughly **8–24 hours** to apply.  Microsoft says "any update to the setting or the tags being inherited takes effect for the current month."  The one worked example is for *enabling* it: records are "updated from October 1 using the tags that existed on October 20."  Whether a *changed* tag value is re-applied back to the 1st isn't documented.  Not documented, test it: see the [tag-behavior test](tag-behavior-test.md).  Past months are never re-tagged.
- **Tag key case:**  Azure treats tag keys as case-insensitive, but inheritance matches them case-sensitively ([finops-toolkit #1430](https://github.com/microsoft/finops-toolkit/issues/1430)).  So one row can carry both `Fund_Org` (from the resource) and `fund_org` (from its RG).  OpenChargeback treats case variants that agree as one tag.  Variants that disagree are left unset, so review flags the row instead of OCB picking a fund.  Pick one spelling institution-wide.
- **Budgets:**  "You can create Budgets with filters on the inherited tags, 24 hours after enabling tag inheritance."  If a tag change does re-tag the current month, a budget filtered on that tag would jump when the tag changes (inference, untested).

**How to turn it on** (Azure portal):

1. Search for **Cost Management** (the green hexagon — *not* "Cost Management + Billing").
2. Select your scope: **EA billing account**, **MCA billing profile**, or a **subscription**.
3. Left menu → **Settings** → **Configuration** (billing account) or **Manage subscription** / **Manage billing profile**.
4. Under **Tag inheritance**, select **Edit**.
5. Check **Automatically apply subscription and resource group tags to new data** (EA), or **Automatically apply billing, subscription and resource group tags to new usage data** (MCA).
6. Leave the precedence option at the default (resource tag wins) for fall-through.

> **Permissions:** You need **Cost Management Contributor** on a subscription, **Enterprise Administrator** on an EA billing account, or **Billing profile contributor** on an MCA billing profile to edit this setting.  To only view it: **Cost Management Reader**, **Enterprise Administrator (read only)**, or **Billing profile reader**.

### Mechanism 2: Azure Policy (require and/or auto-apply tags)

Tag inheritance handles fall-through *in the billing data*. **Azure Policy** is how you make sure the tags actually exist in the first place — either by **requiring** them, or by **auto-applying** them. You choose the enforcement posture; here are the sane options.

**Option A — Require tags (deny or audit).** Block (or just flag) any resource or resource group created without `pi_email` and `fund_org`. The built-in definitions "Require a tag on resources" and "Require a tag on resource groups" hard-code the **`deny`** effect (no tag, no resource).  For a softer **`audit`** posture (the resource is created but shows as non-compliant), make a custom copy with the effect changed.  The Tag Specification has a sample — see [TAG-SPECIFICATION.md → Azure](../TAG-SPECIFICATION.md#azure).

**Option B — Auto-apply tags (modify).** The **`modify`** effect stamps a tag onto a resource or resource group.  Two families of built-ins matter here, and they behave very differently for chargeback:

- **"Add a tag to resource groups"** (add if missing) puts a default on the *resource group*.  Combined with Cost Management tag inheritance, this is the fall-through you want: the RG carries the value, its resources inherit it on their usage rows, and a research group can still set its own value on its RG.
- **"Inherit a tag from the resource group"** / **"...from the subscription"** copy the value onto each *resource*.  Be careful with these.  A modify policy only fires "when any resource is created or updated."  If the RG's value changes later, the copies on existing resources stay stale until a **remediation task** runs.  And because they're now resource tags, they **beat** the inherited value under the default precedence.  If your automation changes RG tags (a new fund, a new encumbrance), stamped copies quietly keep billing the old one.  Prefer Cost Management inheritance from the RG over copying tags onto resources.

**You choose the scope** Azure Policy is assigned at. This is where the college-vs-research-group hierarchy lives:

| Assign policy at... | Good when... |
|---------------------|--------------|
| **Management group** | The college (or central IT) wants one rule across many subscriptions. *Note: see the export caveat below — FOCUS exports don't run at management-group scope, but Policy still does.* |
| **Subscription** | One subscription per college/department; the subscription default is the fall-through value. |
| **Resource group** | A research group manages its own resource groups and sets its own overrides. |
| **Per-resource** | Fine-grained, rarely needed if inheritance is doing its job. |

A common institutional setup:

- **At the management group or subscription** (college level): an **"Add a tag to resource groups"** policy gives every new RG `fund_org` = the college's general fund-org *if the RG doesn't already have one*, plus a `deny`-or-`audit` policy requiring `pi_email` on RGs.
- **At the research group's resource group**: the group replaces `fund_org` with their own value on their RG.  The add-if-missing policy leaves it alone, and tag inheritance carries the RG's value to every resource in it.  Fall-through achieved, with nothing stamped on resources.

> **Don't** use an inherit-to-resources policy for the college default.  It writes the college value onto each resource as a resource tag, resource tags beat inherited RG tags, and the research group's RG value never takes effect.

> **There is no single "right" enforcement level.** Start soft (`audit` + inheritance) so nothing breaks, watch the OCB review queue for unattributed charges, then tighten to `deny` on the tags you can't live without. OCB itself uses **soft enforcement** — charges with missing tags are flagged for review, not dropped — so you have a safety net either way.

### Find out who's ready: the tag audit

[`tools/azure/tag_audit.py`](../../../tools/azure/tag_audit.py) takes a list of the subscriptions that *should* be tagged and reports which ones are.  It's one Python file with nothing to install beyond the Azure CLI, so it runs the same in Cloud Shell, on Windows and on Linux.  It only reads.

```bash
az login
cat > subscriptions.txt <<'EOF'
# subscription ID or exact name, optional label
00000000-0000-0000-0000-000000000000, College of Science
research-prod, Research Computing
EOF
python3 tag_audit.py subscriptions.txt --out reports
```

| It checks | Result when it's wrong |
|-----------|------------------------|
| Every resource group has `pi_email`, `project_id` and `fund_org`, on itself or from the subscription | FAIL.  WARNING if the group is empty, or every resource has its own copy |
| Values are usable: `pi_email` is an address, and `fund_org` matches `--fund-org-pattern` if you give one | FAIL |
| A resource carries its own copy that differs from its group's | WARNING: the resource wins |
| A tag is spelled with different capitals | WARNING, or FAIL when the spellings disagree |
| Tag inheritance is on for the subscription | COULD NOT CHECK when it isn't set there, because it may be set on the billing account |
| An active FOCUS export exists on the subscription | WARNING, because a billing-account export may cover it |

You get an HTML report to read or send, and a CSV with one row per problem to work through.  Subscriptions the login can see that aren't on your list are named at the end.  Set `--required` if your tag keys differ from OCB's defaults.

It needs **Reader** and **Cost Management Reader** on each subscription.  Anything it couldn't read is reported as **COULD NOT CHECK**, never as a pass.  The exit code is 0 when everything passed, 1 when something failed, and 2 when nothing failed but something couldn't be checked, so a nightly job can act on it.

The audit reads tags as they are now.  It can't tell you whether usage from before a tag was added will carry it.

### Quick win: tag a resource group directly

If you're not ready for Policy yet, you can set the fall-through defaults by hand on a resource group, and tag inheritance will carry them down:

```bash
# Conceptual example — a research group sets its own values on its resource group
az group create \
  --name rg-climate-research \
  --location eastus \
  --tags \
    pi_email=martinez.sofia@example.edu \
    fund_org=BIOLOGY-GRANTS-2025 \
    project_id=climate-modeling \
    cost_center=CC-12345 \
    end_date=2027-06-30
```

Any resource in that group that doesn't set its own `fund_org` inherits `BIOLOGY-GRANTS-2025` on its usage records. A resource that *does* set `fund_org=NSF-ATM-2024` overrides it for its own charges.  That works, but every resource-level tag is one more place a value can go stale when funding changes.  Keep chargeback tags on RGs unless a resource really is funded differently.

---

## Exporting the Monthly FOCUS Report

Once tags are flowing, set up the export. This is the file OpenChargeback reads.

### Create the export

1. In the Azure portal, search for **Cost Management** and open it.
2. Select your **scope** — a **subscription**, **resource group**, **EA enrollment/department**, or **MCA billing account/profile/invoice section**.
   > **Caveat:** **Management group scope is *not* supported for FOCUS exports.** If a college spans several subscriptions, create one FOCUS export per subscription (or export at the EA billing-account / MCA billing-profile scope to capture them all at once).
3. Left menu → **Exports** → **+ Create**.
4. On the **Basics** tab, pick a template or choose **Create your own export**.
5. Set **Type of data** to **Cost and usage details (FOCUS)**.
6. Set **Dataset version** — see [Which FOCUS version](#which-focus-version) below.
7. Set **Frequency** to **Monthly export of last month's costs** (or **...last billing month's costs** for EA/MCA).  This runs once a month for the prior month.  The current docs don't say which day the monthly run happens, and "charges can change until the fifth day after your current billing period ends."  So don't treat a run on the 1st or 2nd as final.  When you're unsure, re-export the month after the 5th.
8. On the **Destination** tab:
   - **Storage type**: Azure blob storage (default).
   - Choose the **storage account**, **container**, and **directory** the file lands in. Note these down — you'll point your delivery automation here.
   - **Format**: **CSV**. (Parquet is also offered; OCB ingests CSV.)
   - **Compression**: **None** for the simplest path, or **Gzip** if you want smaller files and your delivery step can unzip.
9. **Review + create.** New exports are enabled by default. The first run can take up to 24 hours.  The portal turns on **overwrite** by default.  REST doesn't; see [Overwrite](#overwrite-and-why-it-matters).

> **Permissions:** see [Permissions by task](#permissions-by-task).  In short: **Owner** can manage any export on the scope, **Contributor** their own.  The least-privilege path is **Cost Management Contributor** on the scope plus **Storage Account Contributor** on the storage account's RG.  Billing scopes (EA enrollment, MCA billing profile) use billing roles instead.

**Timing facts worth knowing:**
- A new subscription can take up to 48 hours before Cost Management works for it.
- After a run starts, "your data should be available within 4 hours."  Schedules are in UTC, and the API doesn't convert from local time.
- **Days 1–5 are special.**  A daily export runs twice a day for the first five days of the month: the extra run refreshes the *prior* month to match the invoice, and it isn't shown in run history.  A daily export created on days 1–5 won't produce the prior month.
- The portal can backfill 13 months, one at a time.  The Execute API can reach back up to 7 years.

### Pull past months for one subscription

To see real data before any of this is automated, [`tools/azure/pull_focus.py`](../../../tools/azure/pull_focus.py) fetches the last few months for one subscription:

```bash
az login
python3 pull_focus.py --subscription research-prod --months 3
openchargeback ingest focus-data/azure-research-prod-2026-11.csv \
  --source azure-research --period 2026-11 --dry-run
```

It creates a small private storage account and a temporary export, runs the export once per month, downloads the files, checks their row counts against Azure's manifest, and joins each month into one CSV.  It asks before creating anything, deletes the export when it finishes, and prints how much of each month's cost has no `pi_email`.  The storage account stays until you delete it.

**Contributor on the subscription should be enough.**  With Owner, the export gets its own identity to write with.  Without it, the script creates the export with no identity, which the API allows but Microsoft doesn't describe further.

**A billing admin may have to turn on one setting first.**  Being Owner of a subscription doesn't by itself let you see its costs:

| Agreement | Setting | Who can turn it on |
|-----------|---------|--------------------|
| EA | **Account owners can view charges**, under Cost Management + Billing → your billing account → Policies | Enterprise Administrator |
| MCA | **Azure charges**, under the billing profile's Policies | Billing profile owner |

If Cost analysis already shows you the subscription's costs in the portal, that setting is on.  To export every subscription at once, ask for a billing role instead.  On an EA, **Enterprise Administrator (read only)** can see all the costs and "can manage budgets and exports."

### Where the file lands

Azure writes to a predictable path inside your container:

```
{container}/{directory}/{ExportName}/{YYYYMMDD-YYYYMMDD}/{RunID}/
    part0.csv            ← the data (example name; may be split into several parts)
    manifest.json        ← lists every data file for that run
```

What to know:

- **Find files through `manifest.json`, never by name or path depth.**  Microsoft: "Avoid hardcoding or guessing partition names, as file naming conventions may change."  The manifest's `blobs[]` array lists every data file as `{blobName, byteCount, dataRowCount}`, with `blobName` relative to the container.  It also carries `exportConfig` (including `dataVersion`) and `runInfo` (run ID, start and end dates).  The FinOps toolkit's code also expects an extra timestamp folder before the RunID in some layouts, so don't depend on path depth either.  `_manifest.json` is the **legacy** name from older exports.
- **Partitioning** can't be turned off in the portal; the REST API has a `partitionData` flag.  Each uncompressed file is kept under 1 GB, "each file partition has headers," and Gzip files end in `.csv.gz`.
- For **monthly last-month exports**, each month lands in its own dated folder (e.g. `20260501-20260531`), so months don't clobber each other.

#### Overwrite, and why it matters

Each run of a **daily month-to-date** export is a full snapshot of the month so far, not just one day.
- **With overwrite:** "You see only one RunID within the month folder, representing the latest run."
- **Without overwrite:** you get one RunID folder per run, about 30 per month.

The portal defaults to overwrite.  **The REST API defaults to `CreateNewReport`**, so set `dataOverwriteBehavior` explicitly.

Either way, **ingest only the newest run for a month.**  OpenChargeback upserts each charge on its identity (period, source, resource, charge day, charge category, SKU).  So re-importing a later snapshot of the same month updates rows rather than adding them.  But a row that disappeared from the newer run stays in OCB.  A naive script that concatenates every run's files *would* double-count before OCB ever saw it.  And two exports at overlapping scopes (a billing account and one of its subscriptions) **do** double-count if you ingest them under different `--source` names.

### Which FOCUS version

Azure lets you pick the FOCUS dataset version when you create the export. As of mid-2026, the choices are:

| Version | Notes |
|---------|-------|
| **1.0-preview(v1)** | Original preview. Don't use for new exports. |
| **1.0** | Stable FOCUS 1.0. Date columns omit seconds (`2026-05-01T00:00Z`). |
| **1.0r2** | **Recommended stable.** Same as 1.0 but date columns include seconds (`2026-05-01T00:00:00Z`) to match the FOCUS 1.0 spec exactly. |
| **1.2-preview** | Newest. Adds columns (capacity reservations, richer SKU price details, etc.). Use if you want the latest schema and can tolerate a preview. |

**Recommendation:** use **1.0r2** for a stable production feed, or **1.2-preview** if you want the newest schema. OpenChargeback only needs a small subset of columns (cost columns + `Tags`), so any 1.0+ version works. Pin one version and stay on it so your pipeline is predictable.  Over REST, pin it explicitly: if `dataVersion` is omitted, "the export will default to latest data version," which silently changes your schema when Microsoft ships a new one.

For the OCB-side column reference, see the [FOCUS File Format guide](../../user-guide/focus-format.md).

### What the file looks like

The Azure FOCUS file has ~50–100 columns. OCB reads the ones it needs and ignores the rest. The relevant slice looks like this (header trimmed for readability):

```csv
BillingPeriodStart,BillingPeriodEnd,ChargePeriodStart,ChargePeriodEnd,ServiceName,ResourceName,ResourceId,ListCost,ContractedCost,EffectiveCost,BilledCost,BillingCurrency,Tags
2026-05-01T00:00:00Z,2026-06-01T00:00:00Z,2026-05-14T00:00:00Z,2026-05-15T00:00:00Z,Virtual Machines,climate-sim-vm-03,/subscriptions/.../climate-sim-vm-03,42.1800,38.9200,38.9200,38.9200,USD,"{""pi_email"":""martinez.sofia@example.edu"",""fund_org"":""BIOLOGY-GRANTS-2025"",""project_id"":""climate-modeling"",""cost_center"":""CC-12345""}"
2026-05-01T00:00:00Z,2026-06-01T00:00:00Z,2026-05-14T00:00:00Z,2026-05-15T00:00:00Z,Storage,climatedata,/subscriptions/.../climatedata,8.5000,8.5000,8.5000,8.5000,USD,"{""pi_email"":""martinez.sofia@example.edu"",""fund_org"":""NSF-ATM-2024"",""project_id"":""climate-modeling""}"
```

Notice the `Tags` column is JSON, and the two rows carry **different** `fund_org` values.  The first row inherited `BIOLOGY-GRANTS-2025` from its resource group (`rg-climate-research`, above).  The second resource set its own `fund_org=NSF-ATM-2024`, which overrides the RG for its charges.  That's the fall-through showing up in the actual billing data.  `x_ResourceGroupName` (trimmed here) names the RG on every row.

### Discount columns: useful, with caveats

OCB shows PIs both a list price and a billed price. Azure's FOCUS file populates the cost columns for you, so you don't compute anything — but read the caveats below the table:

| OCB concept | Azure FOCUS column |
|-------------|--------------------|
| List / retail price | `ListCost` |
| Contracted (EA/MCA negotiated) price | `ContractedCost` |
| Amount actually billed | `BilledCost` |
| Cost with commitment purchases amortized | `EffectiveCost` |

Caveats:
- **`EffectiveCost` amortizes; it doesn't subtract credits.**  Cost Management's numbers "don't include free and prepaid credits."
- **`ListCost` − `BilledCost` is Microsoft's discount to your institution**, from EA/MCA pricing and commitments.  It isn't an institutional subsidy to the researcher.  Label it that way on statements.
- **These columns aren't always complete.**  The FinOps toolkit has to "populate missing `ListCost`" and `ContractedCost` values, and "fix `ContractedCost` … due to a bug in Cost Management."  Spot-check before you put list-price savings in front of PIs.
- **Reservation usage rows** carry `BilledCost` = 0.  The purchase is billed separately; `EffectiveCost` spreads it over the usage.

### Creating the export with REST

The portal is fine for one export.  To script it (or to manage many subscriptions), use the REST API.  The `az costmanagement export create` CLI only knows `ActualCost`, `AmortizedCost`, and `Usage`.  It can't create a FOCUS export, so call REST through `az rest`.  `FocusCost` needs api-version **2025-03-01** or later; the examples use **2026-06-01**.

**1. Register the exports provider** on the storage account's subscription, once.  The portal does this for you; the API "may need to register the subscription explicitly":

```bash
az provider register --namespace Microsoft.CostManagementExports --wait
```

**2. Create the export.**  A daily month-to-date export (for watching the month as it goes):

```bash
az rest --method put \
  --url "https://management.azure.com/subscriptions/{sub}/providers/Microsoft.CostManagement/exports/ocb-focus-daily?api-version=2026-06-01" \
  --body @ocb-focus-daily.json
```

```json
{
  "identity": { "type": "SystemAssigned" },
  "location": "global",
  "properties": {
    "exportDescription": "OCB FOCUS daily MTD",
    "schedule": {
      "status": "Active",
      "recurrence": "Daily",
      "recurrencePeriod": { "from": "2026-12-18T00:00:00Z", "to": "2031-12-31T00:00:00Z" }
    },
    "format": "Csv",
    "compressionMode": "none",
    "partitionData": true,
    "dataOverwriteBehavior": "OverwritePreviousReport",
    "deliveryInfo": {
      "destination": {
        "type": "AzureBlob",
        "resourceId": "/subscriptions/{sub}/resourceGroups/{rg}/providers/Microsoft.Storage/storageAccounts/{sa}",
        "container": "cost-exports",
        "rootFolderPath": "ocb/focus"
      }
    },
    "definition": {
      "type": "FocusCost",
      "timeframe": "MonthToDate",
      "dataSet": { "granularity": "Daily", "configuration": { "dataVersion": "1.0r2" } }
    }
  }
}
```

The monthly last-month export OCB ingests is the same body with name `ocb-focus-monthly`, `"recurrence": "Monthly"`, and `"timeframe": "TheLastMonth"` (or `"TheLastBillingMonth"` to follow the invoice period).

Notes from the API spec:
- `recurrencePeriod.from` must be in the future.
- `location` can only be set at creation.  `"global"` is the FinOps toolkit's default.
- Compression values are lowercase: `gzip`, `snappy`, `none`.
- `dataOverwriteBehavior` defaults to `CreateNewReport` over REST.  Set it.
- Pin `dataVersion`.  Omitted, it floats to the newest.
- An update needs the export's current eTag: "Update operation requires latest eTag to be set in the request."

**3. Give the export's identity write access.**  The portal assigns this for you; over REST you do it yourself.  Grant **Storage Blob Data Contributor** to the export's `identity.principalId`, on the container (or the account, if the container doesn't exist yet):

```bash
PRINCIPAL=$(az rest --method get \
  --url "https://management.azure.com/subscriptions/{sub}/providers/Microsoft.CostManagement/exports/ocb-focus-daily?api-version=2026-06-01" \
  --query identity.principalId -o tsv)
az role assignment create --assignee-object-id "$PRINCIPAL" --assignee-principal-type ServicePrincipal \
  --role "Storage Blob Data Contributor" \
  --scope "/subscriptions/{sub}/resourceGroups/{rg}/providers/Microsoft.Storage/storageAccounts/{sa}/blobServices/default/containers/cost-exports"
```

Without an identity, runs use the creator's own permissions, every time.  The FinOps toolkit's dev-branch docs (not yet on Learn) report that such exports fail with `AccessToStorageAccountDenied` once that person leaves or their PIM role lapses.

**4. Run it now** (optional; "Queues an unplanned export to run at the next available moment").  The body can carry a `timePeriod` of up to one calendar month:

```bash
az rest --method post \
  --url "https://management.azure.com/subscriptions/{sub}/providers/Microsoft.CostManagement/exports/ocb-focus-daily/run?api-version=2026-06-01"
```

At MCA billing scopes, the FinOps toolkit's dev-branch docs report that a run call made through a managed identity is rejected (`RBACAccessDenied`).  Not documented on Learn, test it.

**Tag inheritance over REST.**  Read it with a GET, change it with a PUT, at a subscription, billing account, or billing profile scope:

```bash
URL="https://management.azure.com/subscriptions/{sub}/providers/Microsoft.CostManagement/settings/taginheritance?api-version=2026-06-01"
az rest --method get --url "$URL"
az rest --method put --url "$URL" --body '{"kind":"taginheritance","properties":{"preferContainerTags":false}}'
```

What the GET returns while inheritance is off (probably a 404), and whether DELETE is how you turn it off, isn't documented.  Not documented, test it.

### Storage account requirements

- A storage account "configured for blob or file storage."  Don't point an export at a container that's an object-replication destination.
- **Behind a firewall:**
  - Enable "Allow trusted Azure services access."  It's enabled automatically when you create an export against an existing account.
  - "The storage account configuration must have the Permitted scope for copy operations (preview) option set to From any storage account."
  - Firewalls aren't supported for cross-tenant exports.
- Creating an export against a firewalled account needs **Owner** on the storage account, or a custom role with `Microsoft.Authorization/roleAssignments/write` and `Microsoft.Authorization/permissions/read`.  Updating or deleting an export that removes its identity's role needs `roleAssignments/delete`.

### Permissions by task

| Task | Role | Notes |
|---|---|---|
| Create, modify, delete exports (subscription scope) | **Owner** (any export), **Contributor** (their own), or least privilege: **Cost Management Contributor** on the scope + **Storage Account Contributor** on the storage RG | Billing scopes use billing roles (EA Enterprise Administrator, MCA billing profile roles) |
| Read cost data | **Cost Management Reader** (or Contributor) on the subscription | On EA, account owners also need the "AO view charges" setting on |
| View tag inheritance | **Cost Management Reader** (subscription), **Enterprise Administrator (read only)** (EA), **Billing profile reader** (MCA) | |
| Edit tag inheritance | **Cost Management Contributor** (subscription), **Enterprise Administrator** (EA), **Billing profile contributor** (MCA) | Affects the current month for everything at that scope |
| Grant the export's identity storage access | `Microsoft.Authorization/roleAssignments/write` on the storage account (for example, Owner) | The portal does this as part of creation |
| Download the export files | **Storage Blob Data Reader** on the account or container | **Owner and Contributor don't include blob data access.**  Downloads with `--auth-mode login` need a data role even for an Owner |

> **Don't stack scopes.**  An export at the EA billing account and another at one of its subscriptions both contain that subscription's rows.  Ingest one or the other.

---

## Delivering the Export to OpenChargeback

The export lands in an Azure Storage blob container. Getting it to OpenChargeback is the last step. **This is your org's choice** — here are three sane patterns, from least to most automated. Pick one.

> The front door is the blob container path you configured above.  Every option below starts by reading the newest `manifest.json` for the month and fetching exactly the files in its `blobs[]` list.

### Option A — Pull on a schedule (cron + az CLI)

Run a small monthly cron job on the host where OCB lives.  It finds the newest manifest for the month, downloads exactly the files it lists, joins them into one CSV, and ingests that.  A recursive `*.csv` copy is the wrong tool here.  It pulls every month and every run (duplicates, if overwrite is off), and it misses `.csv.gz` files.

```bash
# Conceptual example — monthly pull for May 2026, run after the 5th of June
ACCOUNT=[YOUR_STORAGE_ACCOUNT]; CONTAINER=[CONTAINER]
PREFIX="[DIR]/[EXPORT_NAME]/20260501-20260531/"
SOURCE=azure-research        # one source name per subscription
INBOX=/var/openchargeback/inbox/$SOURCE/2026-05; mkdir -p "$INBOX"
PARTS=$(mktemp -d)           # fresh every run, so no older run's files get joined in

# Newest run's manifest (ends_with also matches the legacy _manifest.json)
MANIFEST=$(az storage blob list --auth-mode login --account-name "$ACCOUNT" -c "$CONTAINER" \
  --prefix "$PREFIX" --query "[?ends_with(name, 'manifest.json')].[properties.lastModified, name]" \
  -o tsv | sort | tail -n1 | cut -f2)
az storage blob download --auth-mode login --account-name "$ACCOUNT" -c "$CONTAINER" \
  -n "$MANIFEST" -f "$INBOX/manifest.json"

# Exactly the data files that run produced
jq -r '.blobs[].blobName' "$INBOX/manifest.json" | while read -r BLOB; do
  az storage blob download --auth-mode login --account-name "$ACCOUNT" -c "$CONTAINER" \
    -n "$BLOB" -f "$PARTS/$(basename "$BLOB")"
done
gunzip -f "$PARTS"/*.gz 2>/dev/null || true   # if you chose Gzip

# One CSV, one header
awk 'FNR == 1 && NR != 1 { next } { print }' "$PARTS"/*.csv > "$INBOX/$SOURCE-2026-05.csv"

openchargeback ingest "$INBOX/$SOURCE-2026-05.csv" --source "$SOURCE" --period 2026-05 --dry-run
```

**Join a split export before you ingest it; don't loop over the partitions.**  OCB keeps rows that share an identity (resource, charge day, category, SKU) apart only within one file.  Ingested one by one, a look-alike row in the second file overwrites the one from the first, and its cost disappears without an error.  Rows with no `ResourceId` are the likeliest to collide.

Drop `--dry-run` once the summary looks right.  Authenticate with `--auth-mode login` as a user, managed identity, or service principal that holds **Storage Blob Data Reader** on the account, or use a **SAS token** scoped to the container.  Simple, transparent, easy to debug.

### Option B — Push from Azure (Logic App or Function on blob-created)

Let Azure push instead of you pulling. A **Logic App** or **Azure Function** triggers when the new blob appears in the container, then forwards it:

- copy it to a **central institutional file share** OCB already watches (SFTP, SMB, or another blob/S3 bucket), **or**
- **email** the CSV to a designated intake address your billing process monitors.

Good when you'd rather not run a cron host, or when the OCB box can't reach Azure outbound but Azure can reach it.

### Option C — Email it to a designated address

Lowest-tech: a Logic App (or even a scheduled script) emails the monthly CSV to a billing inbox — e.g. `azure-billing@example.edu` — where your team drops it into OCB's import folder, or an OCB email-ingest rule picks it up. Fine for smaller volumes and a human-in-the-loop month-end.

> **Multiple subscriptions?** If a college has one FOCUS export per subscription, **give each subscription its own source name**: `azure-research`, `azure-teaching`, and so on.  The `Tags` on each row still decide who pays.  The source name keeps the files from overwriting each other: rows with no `ResourceId` can look identical across subscriptions, and under one shared name the last file in wins.  Add each name to [`imports.known_sources`](../../getting-started/configuration.md) with a filename `pattern`, so the web import picks the source for you.  Keep the names stable, too: the same export imported again under a new name is billed twice.

Whatever you choose, the OCB side is always the same:

```bash
openchargeback ingest /path/to/azure-research-2026-05.csv --source azure-research --period 2026-05
```

---

## Troubleshooting

| Symptom | Likely Cause | Resolution |
|---------|--------------|------------|
| Charges land in OCB's review queue, unattributed | Tags missing on the resources, or tag inheritance not enabled | Enable Cost Management **Tag inheritance**; add an Azure Policy to require/inherit `pi_email` and `fund_org` |
| `fund_org` is the college default when it should be the research group's | Research group never set their own override tag | Set the tag on their resource group/resource — resource tags win over inherited by default |
| Research group's tag is being ignored, college default wins | Precedence flipped to inherited-wins, or a policy stamped the college value onto the resources | Switch Tag inheritance back to the default ("Use the subscription or resource group tag" / "Use the inherited tag" is the *override* — leave it off).  Remove inherit-to-resource policies for chargeback keys; see [Mechanism 2](#mechanism-2-azure-policy-require-andor-auto-apply-tags) |
| Tag changes don't show up in the export | Inheritance takes 8–24 hours, and only ever touches the current month | For the current month, wait a day for the next run.  A **past** month won't pick up a tag change at all: re-running its export returns the tags it already had.  Fix a past month in OCB's review queue instead |
| A tag change on an RG never reaches some resources' rows | Those resources carry their own copy of the key (often stamped by an inherit-to-resource policy), and resource tags win | Remove the resource-level copies, or run the policy's remediation task after every RG change |
| Export only has part of the month's rows | File partitioning split the data | Join **every** file in `manifest.json`'s `blobs[]` into one CSV and ingest that, not just the first |
| A month's totals look too low, with no import errors | Partitions, or several subscriptions under one `--source`, were ingested as separate files, and look-alike rows overwrote each other | Join the partitions of one export, and use one source name per subscription.  See [Option A](#option-a--pull-on-a-schedule-cron--az-cli) |
| A month's totals look too high, or a fixed charge persists | Several runs of a daily export were ingested, or two overlapping export scopes were imported under different `--source` names | Ingest only the newest run per month, and only one export per scope; see [Overwrite](#overwrite-and-why-it-matters) |
| The same tag appears twice in `Tags` with different case | Inheritance matches keys case-sensitively | Standardize the spelling.  OCB resolves agreeing variants and flags disagreeing ones |
| No FOCUS dataset option when creating the export | MOSP pay-as-you-go subscription, an offer Cost Management doesn't support (Sponsorship, Students, classic CSP), or management-group scope | FOCUS needs EA/MCA/MPA; create the export at subscription, RG, or billing-account scope.  See the [account types table](#overview) |
| "Unauthorized" creating the export to a firewalled storage account | Missing role-assignment permissions on the storage account | Use **Owner** on the storage account, or a custom role with `Microsoft.Authorization/roleAssignments/write` + `permissions/read`, during creation |
| Runs start failing with `AccessToStorageAccountDenied` | The export has no managed identity and runs with its creator's permissions, and that person left or their PIM role isn't active | Recreate the export with a system-assigned identity (the creator needs `roleAssignments/write`).  Source: FinOps toolkit dev-branch docs, not yet on Learn |
| Charges visible to admins but not to account owners (EA) | The EA "AO view charges" (or "DA view charges") setting is off | Enable it on the billing account: "The billing account AO view charges setting must be enabled for account owners and Azure RBAC users to see costs" |
| `Tags` column empty for some rows | Purchases / resources that don't emit usage at subscription scope don't get inherited tags | Tag those resources directly, or resolve in OCB's review queue |

### Testing

Before relying on the monthly job:

1. Use **Export selected dates** in the portal to generate a single past month on demand (no waiting for the schedule).  Months from before you enabled tag inheritance won't carry inherited tags; test with a month after it.
2. Download the CSV(s) and confirm the `Tags` column is populated JSON with your `pi_email` and `fund_org`.
3. Test the OCB side: `openchargeback ingest azure-research-2026-05.csv --source azure-research --period 2026-05 --dry-run`.
4. Check the dry-run summary for flagged/unattributed charges and fix tagging at the source.

---

## Using AI Assistance for Implementation

The tagging and export setup above is portal-driven — no code. But if you want to **automate delivery** (Option A/B/C) or write a script to **stitch partitioned exports together**, an AI coding assistant can do it. Paste this whole document in as context first.

### How to Use This Document with AI

1. **Paste this entire document** into your AI assistant (Copilot, ChatGPT, etc.) as context.
2. **Add the prompt below.**
3. **Answer the AI's clarifying questions** about your environment.
4. **Review the generated code** before deploying.

### Sample Prompt for AI Assistant

After pasting this entire document, add:

```
I need to automate delivery of an Azure Cost Management FOCUS export to
OpenChargeback. Azure already writes a monthly FOCUS CSV (one or more
partitioned files plus a manifest.json) to an Azure Storage blob container.
I do NOT need to convert or reformat the data — Azure emits FOCUS natively.

**Environment:**
- Azure account type: [EA / MCA / MPA]
- Export scope: [subscription / resource group / billing account]
- Storage account + container + directory: [PLACEHOLDERS]
- OpenChargeback runs on: [Linux host / container / where]
- Auth available: [SAS token / managed identity / service principal]

**What I want:**
- A scheduled job that, once a month after the export completes:
  1. Finds the newest manifest.json for the month (never several runs)
  2. Downloads exactly the files listed in its blobs[] array
  3. Joins them into ONE CSV with one header (never ingest the parts separately)
  4. Runs: openchargeback ingest <joined file> --source <name for this subscription> --period YYYY-MM
- Skip if the month was already ingested (idempotent)
- Log what it did; don't fail silently

**Constraints:**
- Don't hardcode partition filenames or folder depth — always read them from manifest.json
- Don't reformat the FOCUS columns — OCB reads them as-is
- Keep secrets out of the script (env vars / managed identity)

Before writing code, ask me clarifying questions about:
1. My auth method and whether the storage account is behind a firewall
2. Whether I want a pull (cron + az CLI) or push (Logic App / Function) model
3. CSV vs Gzip compression on my export
4. Where ingested files should be archived
5. Anything else you need
```

### Questions the AI Should Ask You

| Topic | What to decide |
|-------|----------------|
| Pull vs push | Cron + az CLI on the OCB host, or an Azure-side Logic App/Function |
| Authentication | SAS token, managed identity, or service principal |
| Partition handling | Confirm it reads `manifest.json`'s `blobs[]` rather than guessing filenames, takes only the newest run, and joins the parts into one CSV before ingest |
| Idempotency | How to detect a month already ingested |
| Archival | Where to move/keep files after ingest |

### Tips for Working with the AI

1. **Be specific about auth** — SAS vs managed identity changes the whole script.
2. **Insist on manifest-driven file discovery** — Microsoft says partition naming "may change"; hardcoded names will eventually break.
3. **Ask it to explain trade-offs** — "Why pull over push for my setup?"
4. **Request idempotency** — "What happens if this runs twice for the same month?"
5. **Review before running** — have it explain any line you don't understand.

---

## Questions?

- **Tag definitions and validation**: [Cloud Resource Tag Specification](../TAG-SPECIFICATION.md)
- **FOCUS column reference (OCB side)**: [FOCUS File Format](../../user-guide/focus-format.md)
- **Azure export details**: [Microsoft — Create and manage Cost Management exports](https://learn.microsoft.com/azure/cost-management-billing/costs/tutorial-improved-exports)
- **Azure tag inheritance details**: [Microsoft — Group and allocate costs using tag inheritance](https://learn.microsoft.com/azure/cost-management-billing/costs/enable-tag-inheritance)
- **What a mid-month tag change does in your tenant**: [Tag-behavior test](tag-behavior-test.md)
- **FOCUS export schema**: [Microsoft — Cost and usage details (FOCUS)](https://learn.microsoft.com/azure/cost-management-billing/dataset-schema/cost-usage-details-focus)
- **FinOps toolkit** (ingestion patterns, column fixes): [microsoft.github.io/finops-toolkit](https://microsoft.github.io/finops-toolkit)

For anything else, contact your Research Computing billing administrator.
