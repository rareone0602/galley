# Galley

Galley is a local workbench for writing and reviewing LaTeX papers. It pairs a
source editor and sentence-level branch review with PDF builds, SyncTeX,
selection actions, and a citation evidence ledger. Authors apply proposed edits
explicitly.

## Run locally

```bash
cp galley.example.toml galley.local.toml
uv sync --extra dev
(cd ui && npm install && npm run build)
./run.sh
```

Set `[paths] paper_repo` and `[paper] main_tex` for the paper. Use `latexmk`
for regular builds and `latexdiff` for marked-up reviews. Selection actions use
a signed-in Claude Code CLI. Set `[quick] model` to choose the model. Existing
`[agent] quick_model` settings still load.

Run `galley hub --port 8120` for the local repository list. The hub starts and
serves projects under `/p/<slug>/`. Use `galley connect <host>` or a direct SSH
tunnel to reach a hub from another computer. The optional terminal runs in the
paper checkout and stays attached to the local process when the browser
disconnects.

## Phase 1 API

Export the deterministic OpenAPI 3.1 document for TypeScript generation.

```bash
python scripts/export_openapi.py > /tmp/galley-openapi.json
```

The command constructs the app without running its lifespan. It also accepts
`--config PATH`.

| Method and path | Request body | Success response |
| --- | --- | --- |
| `POST /api/compile` | `CompileRequest` with optional `branch` and `auto` | `BuildStatus` |
| `GET /api/build/status`, `GET /api/compile` | Optional `branch` query | `BuildStatus` |
| `POST /api/review` | `ReviewRequest` with `branch` | `BuildStatus` |
| `GET /api/review` | Required `branch` query | `BuildStatus` |
| `GET /api/pdf` | Optional `branch` and `review` queries | PDF with `X-Galley-Pdf-Rev` and `X-Galley-Pdf-Stale` |
| `POST /api/quick/action` | `QuickActionRequest` | `QuickActionResponse` with `MarginNote[]`, nullable `RevisionPatch`, and `discord_anchor` |
| `POST /api/files/patch` | `PatchApplyRequest` | `PatchApplyResponse` or HTTP 409 with a top-level `StalePatchError` |
| `GET /api/evidence` | — | `EvidenceLedgerResponse` |
| `POST /api/evidence/verify` | `VerifyCitationRequest` | `CitationEvidence` |
| `POST /api/evidence/passage` | `LocatePassageRequest` | `CitationEvidence` |
| `POST /api/evidence/confirm` | `ConfirmApplicabilityRequest` | `CitationEvidence` |
| `POST /api/evidence/gate` | Optional `CitationGateRequest` with additive `cited_keys` | `CitationGateResponse` |

A build revision combines the short Git HEAD with a digest of the changed
`.tex` and `.bib` inputs. `BuildStatus` includes `source_rev`, `pdf_rev`,
`stale`, and structured `problems`. The PDF and SyncTeX data come from the last
successful build. The draft gate rejects unverified AI-introduced bibliography
entries before TeX runs. Mark these entries with `source_origin = {ai}` in
BibTeX or register them with `source_origin: "ai"` on the verify endpoint.

After a save, read `source_rev` from `GET /api/file?path=…` before requesting a
selection action. `challenge`, `check_citation`, and `typeset` default to
notes. `tighten` proposes a patch, as does `typeset` with an instruction
starting with `replace:`. Patch ranges are one-based and inclusive. Pass
`RevisionPatch.original` as `expected_original` and
`RevisionPatch.proposed` as `replacement`. Both contain the full line range
with normalized internal newlines and no trailing line separator. A
`RevisionPatch` includes semantic deltas and the two guards needed for apply.

The ledger stores its data in `.galley/evidence.json`. Verify by
`bib_key` when the bibliography provides an unambiguous registry ID, or supply
`registry` and `resolved_id` explicitly. Manual author records also require
`canonical_bib` and `version_label`. A `CitationEvidence` contains its
`claims` as `ClaimLink[]`. For `path#L<n>` and `path#L<n>-L<m>` span IDs,
the backend reads the lines directly. Supply `claim_text` when creating a
link with an opaque ID and when its text changes. Changing the claim or the
source version reopens confirmation. Confirm after verifying the record and
locating a passage for the same version.

Tests can inject `action_runner` and `registry_fetcher` into `create_app`.
Run `python -m pytest -q` and `pyright` to check the backend.
