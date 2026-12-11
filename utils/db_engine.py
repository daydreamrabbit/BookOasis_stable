"""Select the storage mode without treating PostgreSQL as SQLite."""

import os

POSTGRESQL_ENGINES = frozenset({'postgres', 'postgresql'})


def is_postgresql_mode():
    engine = os.environ.get('DB_ENGINE', os.environ.get('DBMS', 'sqlite')).strip().lower()
    return engine in POSTGRESQL_ENGINES


def require_application_backend():
    """Reject a PostgreSQL app launch until the native repositories are wired."""
    if is_postgresql_mode():
        raise RuntimeError(
            'PostgreSQL is available for isolated schema validation. '
            'The web and scanner repository rollout is incomplete.'
        )
