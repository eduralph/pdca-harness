# Documentation publishing

> **Tooling documentation, not part of the rendered template.** This describes how
> the Markdown under `docs/` (plus the vendored model spec) is rendered to the
> **pdca.dev** site. It is excluded from a rendered project's own docs.

## Overview

The `eduralph/pdca-harness` repo is the **single source of truth** for the
project's documentation. The pipeline renders that Markdown into a bespoke,
hand-rolled static site, and CI publishes the whole site to the **pdca.dev** repo.

```
docs/**/*.md  +  template/PCDA/quality-cycle/*.md
        │
        ▼  render_site.py + page.html + style.css      (render + chrome)
   static HTML in ./build
        │
        ▼  CI (docs.yml)                                (overwrite main)
   eduralph/pdca.dev  →  served at pdca.dev via GitHub Pages
```

**pdca.dev is a generated mirror** — never hand-edited. The landing page is
authored as structured content (`docs/index.yml` — words only, no markup); the
stylesheet and templates live here under `publishing/`. CI overwrites pdca.dev's
`main` branch with the built site.

## Site map

| URL | Source |
|-----|--------|
| `/` | `docs/index.yml` through `templates/home.html` (the bespoke landing) |
| `/guide/` | `docs/README.md` (the walkthrough index) |
| `/guide/<nn>-*.html` | `docs/<nn>-*.md` (the walkthrough steps 00–07 and the reference pages 08–11) |
| `/spec/` | generated index of the quality-cycle model |
| `/spec/<nn>-*.html` | `template/PCDA/quality-cycle/<nn>-*.md` (the vendored model) |
| `/design/` | `docs/design/README.md` (the design-docs index) |
| `/design/<sub>/…html` | `docs/design/<sub>/…md` — ADRs, architecture, proposals, specs, templates; a folder's `README.md` is its index, a folder without one gets a generated index |
| `/governance/` | generated index |
| `/governance/<name>.html` | `docs/governance/<NAME>.md` (stem lower-cased, `_` → `-`) |

## Layout

```
<repo root>/
├── .github/workflows/
│   ├── docs.yml          ← CI: lint → render → publish to pdca.dev (push to main)
│   └── docs-check.yml    ← CI: lint → render --check on every PR (no deploy)
└── docs/
    ├── README.md         ← GitHub-facing index of docs/     → /guide/
    ├── 00-introduction.md … 11-troubleshooting.md           → /guide/<nn>-*.html
    ├── design/**            ← ADRs, architecture, proposals, specs → /design/…
    ├── governance/*.md      ← GOVERNANCE, CODE_OF_CONDUCT          → /governance/…
    ├── index.yml         ← landing page as structured content → /
    └── publishing/       ← build tooling + site inputs (not published)
        ├── brand/         ← logo sources (avatar.svg, og.svg); not published
        ├── site/
        │   ├── assets/style.css
        │   ├── assets/og.png      ← social card, rendered from brand/og.svg
        │   ├── assets/fonts/      ← self-hosted woff2 + OFL licences (no Google Fonts requests)
        │   ├── favicon.svg, favicon.ico, apple-touch-icon.png
        │   ├── CNAME      ← pdca.dev
        │   └── .nojekyll
        ├── templates/
        │   ├── page.html  ← chrome around every rendered doc ({{TITLE}}, {{CONTENT}}, …)
        │   └── home.html  ← full-bleed landing template, filled from index.yml
        └── tools/
            ├── render_site.py   ← renders docs + spec → ./build, copies site/, audits links
            └── lint_docs.py     ← guard: no Obsidian [[wikilinks]]
```

## How a page is built

`render_site.py` discovers the published sources (every `docs/**/*.md` outside
`publishing/`, and the flat `template/PCDA/quality-cycle/*.md` set), computes each one's output URL,
renders Markdown to HTML, **rewrites relative links** — to a published page → its
site URL; to any other in-repo file (e.g. `../template/`, `../copier.yml`) → a
GitHub blob/tree URL so it still resolves — gives every heading the `id` GitHub
would (so `#section` links work on the site as they do in the repo), and wraps the
result in `templates/page.html`. The landing page renders to `/` from `docs/index.yml`
through `templates/home.html`; the `/spec/` index is generated from the model's
numbered files. A `--check` pass then fails the build on any dangling internal
link, including a fragment that names no heading of its target page.

See [tools/README.md](tools/README.md) for build and deploy instructions.

## Two properties, do not conflate

| Property | What it is | Source |
|----------|-----------|--------|
| `pdca.dev` | The site: landing + guide + spec + design + governance | this repo via `render_site.py` (generated mirror) |
| `github.com/eduralph/pdca-harness` | The repository | source of truth for everything, including the site |
