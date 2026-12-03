# Free Backlink Prospecting Workflow for SEO

English · [简体中文](README.zh-CN.md) · Version 2.0.4 · [MIT License](LICENSE)

Use these Codex skills to find free submission routes and self-publishing platforms. Run either track on its own or use them together. Reuse historical records to deduplicate each batch, then use execution feedback to improve the next one.

## Two tracks

| What you need | Skill | When an opportunity counts |
|---|---|---|
| [Free submission](#free-submission)<br>Submit a product or website to a directory, listing, or resource page | `$backlink-batch-expansion` | You have the submission route and evidence of a free basic listing |
| [Free self-publishing](#free-self-publishing)<br>Write public long-form articles from an author account | `$backlink-free-longform-expansion` | You have a native author entry point and public long-form evidence from a regular author. Count it as awaiting a posting trial |

A directory form with an unknown fee goes into reserve. A publishing platform with public writing evidence can go into the trial list even when the fee only becomes visible after login.

## Free submission

**Deliver a batch of submission routes with evidence of a free option.** This covers tool directories, product listings, startup databases, community profiles, and resource pages.

### Where to look

Use competitors' referring domains, existing candidate lists, public resource pages, outbound links from directories, and public backlink lists. Start screening if your source pool is ready. If you are starting with Semrush exports, use the [source preparation skill](skills/backlink-source-prep/SKILL.md) first.

### How to screen

1. **Merge and deduplicate.** Normalize domains and URLs. Compare them with historical submissions, previous workbooks, and exported batches. Keep one URL when several lead to the same form.
2. **Find the actual route.** Check the site's navigation, footer, or a few common paths. Record the entry URL, brand fit, and evidence of a free option. Use authority, traffic, and competitor coverage to decide what to check first.
3. **Confirm a free basic option.** A site can still qualify if it also offers paid upgrades. Registration, login, CAPTCHA, manual review, and `nofollow` are acceptable. Put unclear fees or entry points in reserve. Exclude paid-only routes, mandatory reciprocal links or badges, formal article or press release requirements, and clear deletion risks.
4. **Export by batch.** Keep the IDs and membership of delivered batches. Record actual fees, entry changes, and submission outcomes during execution to improve the next batch.

### What you get

One workbook with a `Free` sheet by default. Its four columns are Domain, URL, Submission conditions, and Suitable brand websites. Each counted item has evidence of a free submission route and is marked as a candidate for execution.

> **Example**　A directory offers a free listing with manual review. Include it. If you find a form but cannot verify a free route, keep it in reserve.

```text
Use $backlink-batch-expansion to top up the free submission workbook to N entries.
Use the existing source pool and deduplicate against past submissions and delivered batches.
Include only routes with evidence of a free basic option.
```

<details>
<summary>How to start with Semrush data</summary>

1. Export organic competitors for the target sites. Select reference competitors by topic, shared keywords, estimated organic traffic, and how useful their link sources might be.
2. Export Backlink Gap or referring-domain batches within the tool's comparison limits. Record the target, competitors, batch, and export date. Keep the source files.
3. Use the [source preparation skill](skills/backlink-source-prep/SKILL.md) to merge and normalize the records, remove duplicates and unrelated entries, and decide which sites to check first.
4. Give the prioritized pool to the [free submission skill](skills/backlink-batch-expansion/SKILL.md). Use the source data to discover prospects, then verify the entry and fee on the site.

See the [Semrush export guide](skills/backlink-source-prep/references/semrush-export.md) and [candidate-pool fields](skills/backlink-batch-expansion/references/schema-and-rules.md) for more detail.

</details>

## Free self-publishing

**Deliver a shortlist of platforms worth trying.** Authors write from their own accounts, and readers can find public long-form articles by regular authors on the platform.

### Where to look

Start with writing-platform recommendations, creator guides, and platforms used by real authors. Search in the target languages. Once you find a domain, use site search or `site:example.invalid` with the real domain to locate the writing instructions and public samples.

| Language | Example searches |
|---|---|
| English | `"start writing" "explore articles"`, `"publish an article" "create an account"` |
| Japanese | `"無料" "記事を書く" "投稿"` |
| Korean | `"글쓰기" "발행" "회원가입"` |
| Traditional Chinese | `"發表文章" "會員註冊"` |

### How to screen

1. **Check history first.** Compare against delivered platform lists, submissions, and the current pool. Count aliases, redirects, and multiple routes into one publishing service once. Leads that only appeared in raw source material can be reconsidered.
2. **Save two pieces of public evidence.** First, keep a native author registration or writing route, or an official publishing guide. Second, keep a public long-form article by a regular author or a platform directory showing such articles. Prioritize examples with clickable text links in the article body.
3. **Record what still needs a trial.** Candidates with both pieces of evidence can enter the pool. Note fees, review, and body-link behavior when they can only be checked after login. Exclude known paid-only services, closed registration, mandatory editorial review before every article, and rules that prohibit the required body links. Also exclude tools built primarily for creating standalone sites, posting comments, or sharing short posts.

### What you get

One deduplicated platform workbook. Put Domain, Publishing entry, Publishing conditions, Suitable brand websites, and Main user languages first. Follow with Platform, Public article or directory, Body-link evidence, and Trial status.

> **Example**　A site has an author entry point and a public tutorial by a regular author. Its free access and body links are still unknown. Include it as awaiting a posting trial.

```text
Use $backlink-free-longform-expansion to top up the free self-publishing pool to N platforms.
Search in the specified languages. Keep an author entry and public long-form evidence for every platform.
Leave account-level questions for the posting trial.
```

## Delivering both tracks

- **Set the scope.** Provide the target brands, languages, historical records, target counts, and output location. When topping up an existing list, add only the difference.
- **Deduplicate.** A directory form and a separate native writing route on the same site can each qualify under their own rules. See [deduplication and batch freeze](skills/backlink-workbook-delivery/references/dedup-and-batches.md).
- **Deliver the workbooks.** Create one workbook per track and read each back to check counts, headers, links, and layout. Record source files, duplicate counts, and final row counts in the QA notes. See the [workbook contract](skills/backlink-workbook-delivery/references/workbook-contract.md).
- **Track outcomes.** Record candidates, actual submissions, and public results separately. Registration, login, submission, posting trials, and outreach need separate authorization. See [status boundaries](skills/backlink-expansion-matrix/references/status-boundaries.md).

## Installation and skill commands

Run from the repository root:

```sh
cp -R free-backlink-prospecting-workflow-for-seo/skills/* ~/.codex/skills/
```

| Skill | When to use it |
|---|---|
| [`$backlink-expansion-matrix`](skills/backlink-expansion-matrix/SKILL.md) | Choose the track, set a target, or coordinate both tracks |
| [`$backlink-source-prep`](skills/backlink-source-prep/SKILL.md) | Prepare competitors, backlink exports, or local source workbooks |
| [`$backlink-batch-expansion`](skills/backlink-batch-expansion/SKILL.md) | Expand the pool of submission routes with evidence of a free option |
| [`$backlink-free-longform-expansion`](skills/backlink-free-longform-expansion/SKILL.md) | Collect self-publishing candidates with public evidence |
| [`$backlink-workbook-delivery`](skills/backlink-workbook-delivery/SKILL.md) | Deduplicate, assign batches, build workbooks, and check the result |
