# Brand Supplement Notes (`brands/`)

Optional pure-text Markdown cards (`brands/<brand>.md`, typically 1–3 KB each) holding long product descriptions, feature highlights, category tags, and legal notes that replace the legacy 13.4 MB `.docx` files.

- **No secrets here**: Never place passwords, personal emails, or phone numbers in `brands/*.md`; keep all sensitive credentials exclusively in local `env.json` (`chmod 600`, gitignored).
- Referenced from `env.json` via relative path `public.doc_file` (e.g. `brands/examplebrand.md`).
