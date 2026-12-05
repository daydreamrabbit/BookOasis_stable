"""Invalid selections or positions supplied by the reader."""


class ReaderNoteInputError(ValueError):
    def __init__(self, code):
        self.code = code
        super().__init__(code)


def reader_position(value, code):
    """Parse a nonnegative chapter or text offset supported by both catalogs."""
    try:
        index = int(value)
    except (TypeError, ValueError, OverflowError):
        raise ReaderNoteInputError(code) from None
    if not 0 <= index <= 2**31 - 1:
        raise ReaderNoteInputError(code)
    return index
