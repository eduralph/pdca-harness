---
created: 15.10.2026
type: architecture
status: living
tags:
  - architecture
---
# 3. Context and scope

> Living document. The harness from outside. Open questions are marked **[OPEN]** inline.

## 3.1 System context

```mermaid
flowchart LR
    H(["Maintainer"])
    subgraph INST["Rendered instance (e.g. pdca-pdca)"]
      D["pdca driver<br/>src/pdca_harness"]
      B[("results/issue_*/<br/>bundles")]
      PR["process/<br/>act-log · ledger"]
    end
    O[("&lt;instance&gt;.pdca-do/<br/>Do output directories")]
    T["Target repo<br/>(code under change)"]
    GH["GitHub<br/>issues · PRs · CI"]
    M["Model CLIs<br/>claude · codex · gemini"]
    TPL["pdca-harness<br/>Copier template"]
    H -- "brief, sign-off, Act" --> D
    D -- "read / write" --> B
    D -- "Act review" --> PR
    D -- "worktrees, gates, branches" --> T
    D -- "gh: issues, draft PRs" --> GH
    D -- "leaf sessions" --> M
    M -- "builder output" --> O
    D -- "copy-in of Do's files" --> O
    TPL -- "copier copy / update" --> INST
```

A builder never writes into the bundle. It writes into its own output directory beside the
instance root, and the driver copies Do's files in from there
([§6.2](06-runtime-view.md#62-other-important-paths)).

## 3.2 External interfaces

| Interface | Direction | Contract |
|---|---|---|
| `docs/INTEGRATION.md` + `pdca.toml` in the instance | in | The instance's concretization: tracker, branch targets, fixtures, gates, leaves (rendered from `template/docs/INTEGRATION.md.jinja`, `template/pdca.toml.jinja`). |
| Tracker (`gh issue view`, CSV export) | in | Source documents for Plan (`sources.py`). |
| Gate scripts (`[[gates.checks]]`) | out/in | rc 0 pass; rc 77, or rc 0 with a line that starts `PDCA-UNVERIFIABLE:`, unverifiable; rc 0 with a line that starts `PDCA-DEFERRED:` deferred, for a check publish runs again; any other exit fails, whatever the output says (the full protocol is in [spec doc 04](../../../template/PCDA/quality-cycle/04-validation-tooling.md)). A gating row that is `unverifiable` rolls `overall` up to `unverifiable`, never to `pass` (#1060); a deferred row does not count either way. **[OPEN]** written down only in code and spec doc 04 until the bundle-format spec (#712). |
| Model CLIs | out/in | Prompt on stdin; `stream-json` (claude) or JSON events (codex) back; profiles in `families.py`. Each builder family is confined in its own way ([§8.10](08-crosscutting-concepts.md#810-security)). |
| GitHub PRs | out | Draft PRs, pushed and opened by the driver. Ready-marks, merges and approvals are the human's (ADR-0004); only `wave_mode = "merge"` readies and merges, and only PRs the harness opened and marked itself, never the final wave's. |
| Host credentials | — | Not an interface: the driver removes the forge and git logins it knows of from the publisher leaf's environment, and a seeded leaf policy denies sandboxed commands the credential locations it names (#931, #935). A claude publisher runs under such a policy too, which also withholds every variable of the operator's that is not on a keep-list from its commands (#929). Neither is complete: a publisher of another family is not confined by the harness, and a command exempted from a Check leaf's sandbox is outside the policy. |
| Instance git | out | `pdca record` commits finished bundles; Act writes `process/`. |

## 3.3 Out of context

Merging PRs (outside the opt-in merge mode), CI configuration of the target project, model
hosting, and scheduling runs. Two batch-housekeeping steps — choosing the next batch and
consolidating an earlier run's PRs — are done by a person today; #698 brings them into the
Plan beat.
