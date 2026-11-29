"""Network helpers shared by the exchange clients."""
import socket

import urllib3.util.connection


def force_ipv4():
    """Make this process connect over IPv4 only.

    Exchange API keys are whitelisted to the home server's static IPv4; its IPv6 address changes.
    Each trader runs in its own process (strata@<exchange>_trades), so nothing else is affected.
    """
    urllib3.util.connection.allowed_gai_family = lambda: socket.AF_INET
