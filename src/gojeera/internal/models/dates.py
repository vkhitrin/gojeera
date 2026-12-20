from datetime import datetime


def parse_jira_datetime(value: str | None) -> datetime | None:
    """Parse Jira's ISO timestamps, including older formats accepted by dateutil."""
    if not value:
        return None

    try:
        return datetime.fromisoformat(value)
    except (TypeError, ValueError):
        from dateutil.parser import isoparse

        return isoparse(value)
