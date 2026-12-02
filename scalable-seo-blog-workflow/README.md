# Scalable SEO Blog Workflow

[简体中文](README.zh-CN.md) · Version 0.17.1 · [MIT license](LICENSE)

**Start with a reader's question. Deliver a useful article, relevant images, and copy-ready publishing pages.**

Scalable SEO Blog Workflow is an open-source AI skill bundle for quick platform selection, post-handoff research, localized writing, images, independent review and CDP publication. It supports brand content, multilingual SEO and articles published on third-party platforms.

Use it for a single article or multiple independent articles. Reuse relevant research, writers and reviewers, then check and deliver each article.

[Core capabilities](#why-use-this-workflow) · [SEO value](#seo-value-of-the-delivered-article) · [Deliverables](#what-you-get) · [Workflow](#workflow) · [Task cost](#how-task-cost-is-controlled) · [Getting started](#getting-started)

## Why use this workflow?

- **Deliver articles built for SEO and relevant backlinks.** Preserve keyword meanings and search intent, support links with useful content, and use language and platform fit to reduce avoidable removal risks and avoid link-farm-style content.
- **Write for a specific reader problem.** Shape the topic around who needs what answer, then deliver useful explanations, steps, or choices. Connect product recommendations to the actual task.
- **Localize SEO with evidence.** Preserve required keyword meanings, prefer applicable brand wording, and check regional natural variants. Each title highlights the question its article answers.
- **Turn research into a writing plan.** Use the destination's content to understand readers and depth, then propose a topic, content direction and a concrete product role within the owner's search goal. Independent sources inform the plan; factual claims need support, while useful new angles need not already be popular.
- **Use rich, brand-aligned images to explain.** Show concrete objects, actions, comparisons or usable examples beside the relevant text. Let content determine composition, inspect every final image, and provide a separate cover.
- **Review the finished article.** Independent R examines the rendered page, real images and material sources, then checks affected changes after repairs.
- **Deliver complete illustrated articles.** The model selects an image host and obtains public direct URLs, then builds complete HTML and Markdown pages from one draft, with clean article text, images and reader-facing captions. Image reference details stay outside the body, alongside separate SEO fields and an excerpt.
- **Reduce repeated work.** Reuse research, writers and reviewers. Let code generate publishing pages, count links and check file consistency.

## SEO value of the delivered article

- **Align the title and body with one search goal.** Keep required keyword meanings in the title and answer related specific questions in the body. Different articles offer different answers around the same main keyword.
- **Give links a useful context.** Explain which step the recommended product helps with, include its confirmed brand name in visible target-product link text, and retain required anchors and link counts. Prefer a naturally adjacent, relevant official reference. With a limited link allowance, identify the official organization and document in plain text.
- **Reduce avoidable removal risks.** Match language and format to actual platform articles, follow verified rules and support capability or result claims with evidence.
- **Avoid articles written merely to carry links.** Give each article useful content and a distinct focus. Keep links relevant to its question. Preserve requested anchors and links while checking applicable rules; count target-link occurrences across introductions, recommendations and sources together.
- **Check consistency through to the public page.** Review titles, SEO fields, excerpts, links and images in the finished publishing page. After publication, the coordinator checks the rendered public page.

Links must follow [Google's spam policies](https://developers.google.com/search/docs/essentials/spam-policies) and each platform's current rules. Refer conflicting requirements to the owner. Search engines and platforms determine rankings, indexing and content removal.

## What you get

Open the publishing page in a browser, select the content and copy it into a rich-text editor.

| Deliverable | Purpose |
| --- | --- |
| Complete illustrated HTML page | Full article with public images at their exact positions; copy a clean title and body, with operation notes outside the article |
| Complete illustrated Markdown page | Full article with public image URLs, alt text and captions for Markdown editors |
| Numbered PNG/JPG/JPEG body images | Match adjacent sections, with quantity and placement agreed in the plan |
| Separate cover image | Local file and public URL listed at the end, separate from body images |
| SEO title, tags, and description | Retrieve individual fields at the bottom |
| Excerpt | A separate reader-facing summary for platform cards or excerpt fields |

The page follows a consistent order: **title → complete illustrated body → SEO fields → excerpt**. Select the text to copy it.

One draft and one asset set generate the delivery, with source notes kept alongside the article.

## Workflow

G coordinates the task, W writes the article, and R reviews it independently.

```text
G: quickly fill the candidate platform list and suggest initial topics
        ↓
Owner verifies account publishability and hands over the logged-in page
        ↓
G: research the destination and native fields, then refine topics
        ↓
Same R: lightly check the detailed plan; G reports and continues within authorization
        ↓
W: write, illustrate, host images and build complete HTML/Markdown pages
        ↓
Same R: independently review the finished article, images and sources
        ↓
G: accept requirements and continue through native CDP publication
        ↓
Same G: inspect the public reader page and fix affected transfer issues
        ↓
Record completion when public QA passes; retain pending-review and unverified states
```

| Role | Responsibility |
| --- | --- |
| G: `blog-gate` | Quick selection, account handoff, detailed research, requirement acceptance, CDP publication and public QA |
| W: `blog-writer` | Research, keyword localization, writing, images and publishing-page preparation |
| R: `blog-review` | Light post-handoff plan check, then independent review of final articles, images and material sources |

### When the reviewer finds a problem in the final article

```text
R identifies the problem and its location
   → Original W fixes it and rebuilds the publishing pages
   → Same R checks the changes and affected content
   → G accepts the reviewed delivery
```

Refer unresolved material issues or changes to the confirmed plan to the owner. Record the review verdict for the revised version.

## How task cost is controlled

Costs come mainly from research, writing, images, review and repairs. Usage varies with article count, language difficulty, model and context.

- Reuse valid research and working agents to reduce repeated background reading.
- Generate both publishing pages from one Markdown draft; use code for counts and consistency.
- Research destinations deeply after account verification, share relevant evidence and reuse the same R for a light detailed-plan check.
- Review the final article once, then recheck affected content after repairs. Keep approval notes brief.
- Have G accept requirements, continue through release and check the resulting public URLs.
- Save progress while waiting for human actions and resume when a reply arrives.

Image generation may carry a separate charge. Parallel work can reduce waiting; report token usage from actual records.

## Getting started

Once this workflow is connected to your local skill-capable tool, start with `$blog-gate`. Adapt this request to your task:

```text
$blog-gate

Brand and target page: <product-page URL>
Candidate platforms: <my supplied list or file>
Article count: 3, each on a different platform
Keywords: <required meanings and supporting angles>
CTA: <exact brand-bearing anchor and URL>
Images: <body-image quantity, ratio, and style; plus a cover>

First quickly suggest enough platforms and initial topics. I will verify accounts and hand over the logged-in pages.
Then research each publishing destination, refine the topics, write and review within the confirmed direction, and publish through CDP.
Deliver HTML, Markdown, images, SEO fields, an excerpt and public URLs.
```

Keep the complete `scalable-seo-blog-workflow` directory and register `blog-gate`, `blog-writer` and `blog-review` using your tool's skill installation mechanism.

### Installation and updates

1. Pull or download this repository and keep the complete package, including `docs/`, `templates/` and internal tools.
2. Point all three skill entries to their respective directories in the same package. For copied installations, update the complete bundle and the installed entries; for linked installations, update the linked bundle.
3. Confirm `matrix.yaml` reports version `0.17.1` and the loaded G/W/R entries describe quick selection, account handoff, detailed research and CDP publication. New and resumed tasks should reread those entries and the short workflow.

This version delivers complete illustrated HTML/Markdown articles by default: HTML displays public images in place, and Markdown references the same URLs at the same positions. Placeholder cards are draft-only under `preview/`; operation notes and file details stay outside the article body.

## Task boundaries

Choose distinct platforms from the owner's supplied scope. Prefer independent articles, blogs and publications. Discussion forums, Q&A and casual communities are excluded by default based on their actual publishing surface.

The owner verifies accounts and hands over logged-in pages. Detailed destination research follows. Continue writing within confirmed direction, then use CDP for native editor input, media upload, saving, preview or readback, publication and public-page QA after independent review and G acceptance. Confirm changes to scope or material promises. Follow writing-only, draft-only or explicit human-release requests as given.

Freeimage.host is the preferred image host for final intended-public article images and covers. Account registration, login, extra payment and verification follow the current task authorization. See [account handoff](docs/account-preparation.md) and [CDP publication](skills/blog-gate/references/native-publishing.md).

## Runtime and further reading

Use an environment with local skills, file tools and browser CDP access, plus Python 3.9+. Markdown building requires `markdown-it-py==3.0.0`; install it in an isolated environment where appropriate:

```sh
python -m pip install -r skills/blog-human-handoff/scripts/requirements.txt
```

Install the internal tools with the complete directory. Existing workspaces with `campaign.json`, article packages or review indexes keep their original workflow.

- [Short workflow](docs/workflow-core.md): task order and boundaries; reread after context compression.
- [Image hosting](skills/blog-writer/references/image-hosting.md): host selection, public URLs and complete illustrated publishing pages.
- [Authoring and tools](skills/blog-writer/references/markdown-authoring.md): draft format and build/check commands.
- [Editorial standard](skills/blog-writer/references/editorial-standard.md): reader value, keywords, images, and recommendations.
- [Platform matching](skills/blog-gate/references/platform-matching.md): quick selection and detailed post-handoff research.
- [CDP publication](skills/blog-gate/references/native-publishing.md): native editing, preview, publication and recovery.
- [Historical compatibility](README.legacy.md): reference for existing projects.

[MIT license](LICENSE). Contributions grounded in real articles, publishing experience and reproducible issues are welcome.
