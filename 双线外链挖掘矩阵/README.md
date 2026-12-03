# Dual-Track Backlink Prospecting Matrix

English · [简体中文](README.zh-CN.md) · Version 2.0.0 · [MIT License](LICENSE)

This Codex skill suite covers two ways to find free backlink opportunities. Free submission keeps the established prospecting and batching workflow. Free self-publishing uses native author entry points and public longform writing as evidence. Either track can run on its own.

## Two tracks

| Track | Opportunities | What counts |
|---|---|---|
| Free submission | Tool directories, product listings, startup databases, community profiles, and resource pages | An identifiable submission route with evidence of free basic listing. Registration, login, manual review, CAPTCHA, and `nofollow` are allowed |
| Free self-publishing | Platforms where regular authors can publish public longform articles | A native author entry point and public longform evidence. Each qualifying platform counts as awaiting a posting trial |

## Skill matrix

| Skill | Responsibility | Main outputs |
|---|---|---|
| `backlink-expansion-matrix` | Freeze scope, route stages, inspect handoffs, and enforce status boundaries | Project route, stage boundaries, acceptance result |
| `backlink-source-prep` | Prepare organic competitors, Backlink Gap exports, referring domains, and public lists | Source register, consolidated pool, exclusions, priority pool, summary |
| `backlink-batch-expansion` | Screen directories, product listings, startup databases, community profiles, and resource pages | Executable batch pool, reserve pool, exclusions |
| `backlink-free-longform-expansion` | Find platforms with native author publishing and public longform articles | One deduplicated workbook of candidates awaiting a posting trial |
| `backlink-workbook-delivery` | Deduplicate history and tracks, freeze batches, build workbooks, and run QA | Free submission workbook, self-publishing candidate workbook, QA results |

### Finding self-publishing platforms

Use this workflow to build a candidate list for public longform publishing from an author account. The list is ready for evaluation in a later posting trial.

1. **Start with public discovery.** Search curated resource pages, publishing guides, and terms in the target languages. Try `"start writing" "explore articles"`, `"publish an article" "create an account"`, or their local equivalents. Backlink exports are an optional source when requested.
2. **Deduplicate before screening.** Check the current list, formally delivered lists, and submission history. Count aliases and redirects of the same publishing service once. Raw research leads that were never delivered or submitted can be reconsidered.
3. **Save two pieces of evidence per platform.** Keep an on-platform registration or writing entry point and a public longform article by a regular user, or a directory that shows such articles. A clickable text link in the article body helps prioritize the candidate. Known paid-only access, closed registration, or mandatory editorial review before every article are grounds for exclusion. Focus on platforms with a shared author and reader experience.
4. **Put account-level unknowns in the trial notes.** Mark each candidate as awaiting a posting trial. Record known limits now and confirm costs, publishing permissions, review, and body-link behavior during a separately authorized trial.
5. **Deliver one workbook.** Put Domain, Publishing entry, Publishing conditions, Suitable brand websites, and Main user languages first. Follow with Platform, Public article or directory, Body-link evidence, and Trial status. Read back the workbook to check counts, duplicates, links, and layout.

Suggested starting prompt:

```text
Use $backlink-free-longform-expansion to top up the self-publishing candidate pool to N platforms.
Use public resource pages and publishing guides in the specified languages.
Deduplicate against the existing workbook and the lists of previously delivered or submitted platforms.
Keep an author entry point and public longform evidence for each platform. Mark account-level unknowns for the posting trial.
Deliver one workbook in the default column order.
```

## Workflow

```text
Free submission: competitors, referring domains, history, and public sources → screen free routes → deduplicate and freeze batches → submission workbook
Free self-publishing: public lists and writing guides in target languages → check author entry points and longform articles → deduplicate → candidate workbook
```

## Why compress free submission sources before screening

Backlink exports can contain repeated referring domains, repeated target–domain pairs, irrelevant networks, and multiple URLs pointing to the same submission route. Normalize and consolidate the raw files first, then prioritize domains for site-level review. The repository intentionally contains no real brand list, business dataset, account detail, historical submission record, or project-specific threshold.

## Installation

Run from the repository root:

```sh
cp -R 双线外链挖掘矩阵/skills/* ~/.codex/skills/
```

The installed skills can then be invoked directly:

```text
$backlink-expansion-matrix
$backlink-source-prep
$backlink-batch-expansion
$backlink-free-longform-expansion
$backlink-workbook-delivery
```

## Complete practical tutorial

Use Steps 2–6 for free submission. Start with screening if you already have a prepared source pool. For free self-publishing only, go directly to Step 7. Deliver each requested track in its own workbook.

### Step 0: Freeze the scope

Provide Codex with:

- canonical brand names and websites;
- whether free submission, free self-publishing, or both are required;
- existing prospect workbooks, historical submissions, and frozen batches;
- whether the target means “top up to N” or “create a new batch of N”;
- batch size;
- whether Semrush browser export is authorized;
- whether subagent parallelism is explicitly authorized;
- final visible columns and output location.

“Top up A existing rows to B” means adding `B-A` rows, not producing another B rows.

Suggested starting prompt:

```text
Use $backlink-expansion-matrix to start a dual-track backlink expansion project.
Top up free submission to N entries and free self-publishing to M platforms for the specified brands.
Deduplicate against the specified history and deliver one workbook per track.
```

### Step 1: Create a working directory

A practical layout is:

```text
workspace/
├── 01-source-materials/
│   ├── organic-competitors/
│   ├── semrush-backlink-gap-raw/
│   ├── historical-prospects/
│   └── historical-submissions/
├── 02-candidate-pools/
│   ├── free-submission/
│   └── free-publishing/
├── 03-deliverables/
└── 04-process-and-qa/
```

Copy and register source files without overwriting them. Keep intermediate pools, exclusions, QA reports, and final workbooks separate.

### Step 2: Obtain organic competitors

Export the complete Semrush organic-competitor report for every target site. Select reference competitors using a combination of:

- competitor relevance;
- shared keywords;
- organic keywords and estimated organic traffic;
- product and audience fit;
- whether the competitor’s link sources can plausibly inform the target brand.

Do not restrict the entire project to a single comparison batch. Build a broader reference pool first, then split it according to the comparison slots supported by the current product interface.

### Step 3: Export Backlink Gap batches

Use the batch size supported by the current product interface. Record the target, competitors, batch number, and export date. A useful naming convention is:

```text
gap-target-domain-batch01-YYYY-MM-DD.csv
gap-target-domain-batch02-YYYY-MM-DD.csv
```

During browser work:

- use only the account and browser session authorized by the user;
- do not access unrelated pages or change account, security, or subscription settings;
- stop at CAPTCHA or security verification instead of bypassing it;
- register each export immediately to avoid missing or repeating batches.

Organic competitors and competitor backlinks are independent sources. The first answers “who is worth studying”; the second answers “where those competitors obtained links.”

### Step 4: Audit raw exports

Run:

```sh
python3 skills/backlink-source-prep/scripts/audit_semrush_exports.py \
  --input-dir /path/to/semrush-exports \
  --report /path/to/source-audit.json
```

This script inventories CSV count, nonblank rows, empty files, read errors, and header variants. It does not determine whether a domain is a valid submission platform and does not replace business screening.

### Step 5: Consolidate and compress source data

Invoke:

```text
Use $backlink-source-prep to process these Semrush exports.
Preserve source files and provenance, normalize domains, and output a consolidated pool,
an exclusion table, a priority pool, and a statistical report.
Do not describe source candidates as verified submission platforms.
```

Recommended compression order:

1. Remove blank and unparseable records.
2. Merge identical target–referring-domain pairs.
3. Mark owned domains and competitor-owned domains.
4. Exclude obvious shorteners, gambling, malware, mirrors, and spam patterns.
5. Calculate target coverage, competitor coverage, and cross-target unique domains.
6. Prioritize with coverage, authority, traffic, and topic signals.

Include data volume in filenames, for example:

```text
backlink-gap-raw-<rows>-rows-<files>-files/
consolidated-candidates-<rows>-rows.csv
priority-candidates-<rows>-rows.csv
excluded-records-<rows>-rows.csv
```

A high-authority generic site is not automatically a submission platform. A small vertical directory should not be discarded solely because its authority is low.

### Step 6: Screen free submission routes

Invoke:

```text
Use $backlink-batch-expansion to expand the free submission track from the priority pool.
Favor scale. Allow registration, login, CAPTCHA, manual review, and nofollow.
Exclude opportunities requiring a formal article, mandatory reciprocal link or badge,
or carrying a clear deletion risk. Output candidates with evidence of a free route, plus internal reserve and excluded pools.
```

Keep unverified entry points and unknown fees in the internal reserve. Record paid-only routes as excluded. Different real submission objects on the same domain may be retained; paths resolving to the same form should be consolidated.

Validate the pool:

```sh
python3 skills/backlink-batch-expansion/scripts/validate_candidate_pool.py \
  --input /path/to/candidate-pool.csv \
  --report /path/to/candidate-pool-qa.json
```

### Step 7: Find free self-publishing platforms

Follow [Finding self-publishing platforms](#finding-self-publishing-platforms). Record the native author entry point and public longform evidence from a regular author. If fees, review, or body links can only be verified after login, record them as trial items and count the platform as a candidate.

### Step 8: Deduplicate history and freeze batches

Invoke:

```text
Use $backlink-workbook-delivery to deduplicate both tracks against historical submissions,
cross-track entries, and frozen exported batches. If the historical file has no brand field,
state that only platform-level deduplication is possible; do not claim a specific brand was submitted.
Keep exported batches frozen.
```

Deduplication has three layers:

1. normalized URL;
2. entry-level judgment within the same platform domain;
3. historical submissions, earlier batches, and cross-track conflicts.

A real tool submission route and an independent native writing route on the same domain may both be retained when each meets its own track criteria. Count self-publishing candidates by distinct publishing service.

### Step 9: Build one workbook per track

Free submission uses a single `Free` sheet by default. The visible columns are Domain, URL, Submission conditions, and Suitable brand websites. Paid-only and fee-unknown items stay in the internal candidate pool.

Free self-publishing uses one candidate workbook. Put Domain, Publishing entry, Publishing conditions, Suitable brand websites, and Main user languages first. Keep the public article or directory, body-link evidence, and trial status available.

Validate the four-column CSV before creating the free submission workbook:

```sh
python3 skills/backlink-workbook-delivery/scripts/validate_delivery_csv.py \
  --input /path/to/delivery.csv \
  --report /path/to/delivery-qa.json
```

Reimport both XLSX deliverables to check headers, counts, duplicates, evidence links, and layout.

### Step 10: Feed execution results into the next batch

After real execution begins, collect a user-approved feedback sample from the first batch. Record:

- whether the route still works;
- actual free or paid status;
- login or CAPTCHA requirements;
- mandatory reciprocal-link or badge requirements;
- brand fit;
- submitted, awaiting review, published, rejected, or outcome unknown.

If route failure, forced payment, or brand mismatch rises materially, adjust ordering and screening before generating the next batch. Once self-publishing trials return results, record fees, review, and public body links. Report candidate counts, actual submissions, and public results separately.

## Common invocation patterns

### Source preparation only

```text
Use $backlink-source-prep to inventory and prepare these exports. Deliver only the source register,
consolidated pool, exclusions, priority pool, and statistical report. Stop before site screening.
```

### Top up free submission

```text
Use $backlink-batch-expansion to top up the existing free submission workbook from A to B rows.
Add only B-A rows and preserve existing batch membership.
```

### Top up free self-publishing

```text
Use $backlink-free-longform-expansion to top up the candidate pool to N platforms.
Keep a native author entry point and public longform evidence for each platform.
```

### Deduplication and workbook delivery only

```text
Use $backlink-workbook-delivery with the screened pools and historical submissions.
Deliver each track in its own format. Check historical duplicates and frozen batches.
```

## Acceptance checklist

- Source files were not overwritten.
- Every prospect retains traceable provenance.
- Free submission entries have evidence of a free basic route.
- Self-publishing candidates have author entry and longform evidence, with account-level unknowns marked for trial.
- Normalized URLs, platform domains, historical files, and frozen batches were checked.
- Exported batches were not reassigned.
- Workbooks expose only requested columns.
- Workbooks were reimported and visually inspected.
- Deliverables distinguish submission candidates from platforms awaiting a posting trial.
- A reachable page, existing form, or HTTP 200 was not reported as a completed submission or placement.

## Data and execution boundaries

- The repository contains only generic workflows, rules, templates, and validators. It contains no proprietary brand configuration, business dataset, project statistics, submission history, or account information.
- Semrush, competitor backlinks, and public lists are prospect sources, not proof of eligibility.
- Without separate authorization, the skills do not register, log in, pay, submit, or contact site owners.
- CAPTCHA and security verification must be completed through the site’s native flow or by the user, never bypassed.

## Directory structure

```text
双线外链挖掘矩阵/
├── README.md
├── README.zh-CN.md
├── LICENSE
├── matrix.yaml
└── skills/
    ├── backlink-expansion-matrix/
    ├── backlink-source-prep/
    ├── backlink-batch-expansion/
    ├── backlink-free-longform-expansion/
    └── backlink-workbook-delivery/
```

## License

[MIT](LICENSE)
