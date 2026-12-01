"""Shared safeguards for recording AI usage without exposing internal errors."""

USAGE_TRACKING_TIMEOUT_SECONDS = 2.0


class UsageAccountingError(Exception):
    """Provider usage could not be recorded after an AI request."""
