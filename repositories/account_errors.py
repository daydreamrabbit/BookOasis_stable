"""Errors shared by the account write service and storage adapters."""


class AccountConflict(ValueError):
    """The requested operation no longer matches the stored account."""


class AccountNotFound(AccountConflict):
    pass


class LastAdmin(AccountConflict):
    pass


class EmailInUse(AccountConflict):
    pass
