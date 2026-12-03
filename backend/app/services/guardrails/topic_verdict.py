"""Read the start of a topic classifier verdict without parsing explanations."""

import re

_VERDICT = re.compile(
    r'^(?:\*\*(oui|non)\*\*|\*(oui|non)\*|"(oui|non)"|«\s*(oui|non)\s*»|(oui|non)\b)'
    r'(?=$|[\s.,;:!?…])'
)


def is_explicitly_off_topic(response: str) -> bool:
    """Recognize clear leading verdicts; unknown output follows the existing fail-open policy."""
    match = _VERDICT.match(response.strip().lower())
    return bool(match and "non" in match.groups())
