"""Owner-scoped Swiggy OAuth using its verified public metadata."""
from marketplace.zepto_connection import ZeptoConnections

MCP = 'https://mcp.swiggy.com/im'


class InstamartConnections(ZeptoConnections):
    provider_id = 'instamart'
    auth_url = 'https://mcp.swiggy.com/auth'
    resource = 'https://mcp.swiggy.com/'
    scopes = 'mcp:tools'
    # The published metadata does not advertise token revocation.
    revocation_supported = False
