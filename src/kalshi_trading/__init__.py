"""kalshi-trading: small, inspectable Kalshi event-contract execution engine."""
import os

__version__ = "0.1.0"
# The checkout this code runs from (src/kalshi_trading/ -> two levels up). The strategy environment and the rule that
# a key file lives outside the repository are relative to THIS, never to the folder a command happens to be run in
# (on the server that folder is /var/lib/kt, not the code).
CODE_ROOT = os.path.dirname(os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
