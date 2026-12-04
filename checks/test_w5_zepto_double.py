"""In-memory Zepto MCP double for W5 cart/order tests. Records every tools/call.

The double now lives in marketplace.zepto_fake (it also backs SCOUT_ZEPTO_FAKE=1); re-exported here.
Order and payment tools only ever reach this double, never a live server.
"""
from marketplace.zepto_fake import CATALOG, SEARCH, ZeptoDouble  # noqa: F401
