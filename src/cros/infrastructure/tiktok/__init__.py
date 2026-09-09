"""TikTok transport: reading a creator's own numbers (SPEC 16.1, M7).

Reading only, and that is the whole shape of what TikTok permits an app like
this one. Publishing is closed: an unaudited Content Posting client may only
post ``SELF_ONLY``, and the audit is for clients "intended for a wide audience,
not limited to internal groups/private use". A private post earns nothing, so
CROS publishes to TikTok the way it always has - by handing the file and the
caption to the operator - and there is no adapter here that pretends otherwise.

The Display API is a different product with a different answer, and it is open:
with ``video.list``, a creator's own posts report ``view_count`` and the rest.
So TikTok is measured automatically and published by hand, which is an odd pair
until you notice they are two separate permissions and only one of them was
ever refused.
"""

from cros.infrastructure.tiktok.oauth import TikTokOAuth

__all__ = ["TikTokOAuth"]
