"""Shared high-risk and security surface classification rules (single source of truth).

Used by:
- preflight.py (routing security-and-hygiene-review)
- spec_gate.py (deterministic small -> standard auto-tier escalation)
- release_gate.py (Stage 6 risk-triggered rollback requirement)
"""

from __future__ import annotations

import re

from shared.git_diff import is_doc_only_file, is_test_file

RISK_RULES: tuple[tuple[str, re.Pattern[str]], ...] = (
    (
        "db_migration",
        re.compile(r"(^|/)(migrations?|alembic|prisma/migrations)/|\.sql$", re.IGNORECASE),
    ),
    (
        "api_or_schema_contract",
        re.compile(
            r"(openapi|swagger|\.proto$|\.graphql$|(^|/)schemas?/|(^|/)routes?/|(^|/)endpoints?/)",
            re.IGNORECASE,
        ),
    ),
    (
        "auth_or_billing",
        re.compile(
            r"(auth|login|session|token|jwt|oauth|rbac|permission|billing|payment|stripe|checkout|webhook)",
            re.IGNORECASE,
        ),
    ),
    (
        "env_or_infra",
        re.compile(
            r"(^\.github/workflows/|dockerfile|docker-compose|\.tf$|(?:^|/)\.env|(^|/)(infra|deploy|k8s|helm)/)",
            re.IGNORECASE,
        ),
    ),
)

EXTRA_SECURITY_PATH_RE = re.compile(
    r"(secret|crypto|middleware|router|handler|controller|api/|query)",
    re.IGNORECASE,
)

SECURITY_CODE_RE = re.compile(
    r"(subprocess\.|os\.system\(|shell\s*=\s*True|\beval\s*\(|\bexec\s*\(|"
    r"pickle\.loads?|yaml\.load\(|innerHTML|dangerouslySetInnerHTML|"
    r"Authorization|Bearer\s|api[_-]?key|password|verify\s*=\s*False|"
    r"\bCORS\b|SELECT\s+.+\s+FROM\s+|INSERT\s+INTO\s+|DELETE\s+FROM\s+)",
    re.IGNORECASE,
)


def detect_risk_surfaces(changed_files: list[str]) -> dict[str, list[str]]:
    """Classify touched files into deterministic high-risk categories."""
    triggered: dict[str, list[str]] = {}
    for path in changed_files:
        if is_test_file(path) or is_doc_only_file(path):
            continue
        for category, pattern in RISK_RULES:
            if pattern.search(path):
                triggered.setdefault(category, []).append(path)
    return triggered


def is_security_relevant_path(file_path: str) -> bool:
    if is_test_file(file_path) or is_doc_only_file(file_path):
        return False
    if any(pattern.search(file_path) for _, pattern in RISK_RULES):
        return True
    return bool(EXTRA_SECURITY_PATH_RE.search(file_path))
