"""Identity constants. Standard library only.

The TUI imports this module, not ``engine.py``, so reading the provider's
display name never pulls in the provider's SDK.
"""

PROVIDER_NAME = "Template"
PROVIDER_HOMEPAGE = "https://template.invalid"
PLATFORM = "template"
API_KEY_ENV_VAR = "TEMPLATE_API_KEY"
API_KEY_PATTERN = r".+"
