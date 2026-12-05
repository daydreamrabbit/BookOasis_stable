"""Keep per-user lock names consistent for scanners and the deferred worker."""
import getpass
import os


def runtime_user_id():
    return str(os.getuid()) if hasattr(os, 'getuid') else getpass.getuser()
