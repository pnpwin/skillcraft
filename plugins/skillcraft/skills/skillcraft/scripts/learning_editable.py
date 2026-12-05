"""Shared defaults and approval-aware resolution for Learning edit scopes."""

DEFAULT_EDITABLE = ['SKILL.md', 'references/*', 'assets/*', 'scripts/*', 'agents/*']
EDITABLE_DEFAULTS_APPROVAL_VERSION = 1


def effective_editable(settings, *, defaults_approved=False):
    """Return an explicit scope, an approved built-in default, or None.

    An explicitly configured empty list is preserved and denies every path.
    Older enable markers do not receive the current default implicitly.
    """
    if 'editable' in settings:
        return settings['editable']
    if defaults_approved:
        return list(DEFAULT_EDITABLE)
    return None
