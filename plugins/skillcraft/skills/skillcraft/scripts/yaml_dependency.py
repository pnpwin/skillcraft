"""Use the installed YAML package or the bundled pure Python fallback."""

try:
    import yaml
except ModuleNotFoundError as error:
    if error.name != 'yaml':
        raise
    from scripts._vendor import yaml
