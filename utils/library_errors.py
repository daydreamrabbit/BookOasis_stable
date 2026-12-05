from utils.i18n import _t


class LibraryFormError(ValueError):
    """An expected library form validation failure."""

    def __init__(self, code, key, **values):
        self.code = code
        self.key = key
        self.values = values
        super().__init__(_t(key, **values))
