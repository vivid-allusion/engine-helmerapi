"""The money host's names, the only addresses the engine will call.

Working names; the Owner picks the final ones. Read as ``hosts.ALLOWED_HOSTS``
at call time, never copied, so a test can add its own fake.
"""

ALLOWED_HOSTS = ("pay.helmer.sh", "pay-staging.helmer.sh")
