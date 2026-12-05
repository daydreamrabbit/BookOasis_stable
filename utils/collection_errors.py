"""Expected collection request and ownership failures."""


class CollectionError(ValueError):
    def __init__(self, code):
        super().__init__(code)
        self.code = code
