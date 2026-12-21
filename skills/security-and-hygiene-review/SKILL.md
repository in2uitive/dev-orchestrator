---
name: security-and-hygiene-review
description: Audit changed code and config for concrete security vulnerabilities, auth/permission gaps, injection vectors, unsafe shell/deserialization, and secret/PII leakage. Use as an atomic pass inside review-changes.
---

# Security & Hygiene Review

## Purpose
Catch concrete security, authorization, and data-handling flaws in changed code or configuration before merge—especially risks that linters miss and human reviewers easily skim past.

## Scope & Boundaries
- **Inspect:** Missing auth/authorization or tenant-isolation checks on endpoints/mutations, SQL/command/template/XSS injection, SSRF or unvalidated redirect URLs, unsafe deserialization (`pickle`, `yaml.load`, `eval`), path traversal, hardcoded secrets/tokens/keys, sensitive PII logged or returned in API responses/errors, overly permissive CORS/IAM/CI workflow permissions.
- **Do NOT inspect:** General code readability, PR scope alignment, performance optimization, or mechanical formatting/linting issues.

## Input Contract
Reads a `ReviewInput` JSON payload matching `contracts/review-input.schema.json`. Inspect security-relevant source and config hunks in `diff_scope.unified_diff`.

## Evaluation Rules
1. **Exploitability / concrete risk required:** Every finding's `evidence` must trace a specific untrusted input, missing guard, or exposed secret in the diff—never generic compliance checklists ("consider adding rate limiting everywhere").
2. **Respect existing trust boundaries:** Distinguish genuinely untrusted external input (HTTP params, webhooks, user uploads) from internal typed constants.
3. **Severity calibration:**
   - `blocking`: Real injection vector, missing auth/tenant check, leaked secret/credential, unsafe shell/code execution on untrusted input, or PII exposure in logs/responses.
   - `suggestion`: Defense-in-depth hardening on a realistic attack surface (e.g., tightening CORS, adding explicit input bounds, redacting error details).
   - `nit`: Low-risk hygiene polish (suppressed in teammate mode).
4. **Strict grounding:** Cite exact changed `file` and `line_range` overlapping `diff_scope.file_line_ranges`.

## Output Contract
Emit **only** valid JSON matching `contracts/review-output.schema.json` with:
- `"schema_version": "1.0"`
- `"skill_name": "security-and-hygiene-review"`
- Finding IDs prefixed with `SEC-` (e.g., `SEC-01`).
- Both `recommended_action` and `teammate_phrasing` required on every finding.
