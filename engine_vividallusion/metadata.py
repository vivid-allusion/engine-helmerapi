"""Identity constants. Standard library only.

The TUI imports this module, not ``engine.py``, so reading the provider's
display name never pulls in the provider's SDK.
"""

PROVIDER_NAME = "Vivid Allusion"
PROVIDER_HOMEPAGE = "https://helmer.sh"
PLATFORM = "vividallusion"
API_KEY_ENV_VAR = "HELMER_API_KEY"
API_KEY_PATTERN = r".+"
