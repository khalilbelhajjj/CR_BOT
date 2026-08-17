"""Adapters for getting media into CROS.

One module today: the HTTPS fetcher that turns an operator-supplied link into
bytes without becoming a server-side request forgery primitive.
"""

from cros.infrastructure.media.http_fetcher import HttpMediaFetcher

__all__ = ["HttpMediaFetcher"]
