"""Restrict filesystem imports in the two isolated packaged Hermes catalog processes."""

from importlib.machinery import PathFinder
import os
from pathlib import Path
import stat
import sys


def enable(roots):
    """The parent has already checked each runtime root and its ancestors."""
    roots = tuple(Path(root) for root in roots)
    owners = {0, os.geteuid()}
    admin = None
    if sys.platform == "darwin":
        import grp
        try:
            admin = grp.getgrnam("admin").gr_gid
        except KeyError:
            pass

    def check(origin):
        path = Path(origin)
        for root in roots:
            if not path.is_relative_to(root):
                continue
            if path.resolve(strict=True) != path:
                raise ImportError("Noncanonical Hermes module path")
            while path != root:
                info = path.lstat()
                if (info.st_uid not in owners or info.st_mode & stat.S_IWOTH
                        or (info.st_mode & stat.S_IWGRP and info.st_gid != admin)):
                    raise ImportError("Untrusted Hermes module permissions")
                path = path.parent
            return

    class CatalogFinder(PathFinder):
        @classmethod
        def find_spec(cls, fullname, path=None, target=None):
            spec = super().find_spec(fullname, path, target)
            if spec is not None:
                if spec.has_location:
                    check(spec.origin)
                    if spec.cached and os.path.lexists(spec.cached):
                        check(spec.cached)
                for folder in spec.submodule_search_locations or ():
                    check(folder)
            return spec

    # Install only in this short-lived -I -S process, before any Hermes import.
    sys.meta_path[sys.meta_path.index(PathFinder)] = CatalogFinder
    sys.path[:0] = [str(root) for root in roots]
