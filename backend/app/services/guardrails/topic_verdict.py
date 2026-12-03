"""Read the start of a topic classifier verdict without parsing explanations."""

import re


def is_explicitly_off_topic(response: str) -> bool:
    """Recognize a leading 'non'; unrecognized output follows existing fail-open policy."""
    match = re.match(r"^(oui|non)\b", response.strip().lower())
    return bool(match and match.group(1) == "non")
