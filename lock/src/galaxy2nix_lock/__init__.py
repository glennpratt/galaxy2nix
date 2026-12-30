"""galaxy2nix-lock: pin a requirements.yml for Nix. See cli.py."""


class LockError(Exception):
    """A problem the user can act on; printed without a traceback."""
