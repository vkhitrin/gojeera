"""Validate HTTPS base URLs from Jira Cloud."""

import re
from urllib.parse import SplitResult, unquote, urlsplit


def _parse_jira_site(site: object) -> SplitResult | None:
    """Parse a Jira URL and validate its hostname."""
    if not isinstance(site, str):
        return None
    try:
        parsed = urlsplit(site)
        host = parsed.hostname
        if host and all(
            re.fullmatch(r'[a-z0-9](?:[a-z0-9-]*[a-z0-9])?', part) for part in host.split('.')
        ):
            return parsed
    except ValueError:
        pass
    return None


def normalize_cloud_base_url(base_url: object) -> str | None:
    """Return a clean HTTPS origin and optional base path for Jira Cloud."""
    site = _parse_jira_site(base_url)
    if not site or not site.hostname or not isinstance(base_url, str):
        return None
    host = site.hostname
    if (
        site.scheme != 'https'
        or site.netloc.lower() not in (host, f'{host}:443')
        or '?' in base_url
        or '#' in base_url
        or any(part in ('.', '..') for part in unquote(site.path).split('/'))
        or '\\' in base_url
        or any(char.isspace() or not char.isprintable() for char in base_url)
    ):
        return None
    return f'https://{host}{site.path.rstrip("/")}'
