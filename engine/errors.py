"""Errors from reading data a run needs."""

from contextlib import contextmanager

from polars.exceptions import PanicException


class DataFetchError(RuntimeError):
    """A query the run needs failed, so it has no result to give."""


@contextmanager
def reading(what):
    """Name the failed read and keep its cause for a local traceback."""
    try:
        yield
    except DataFetchError:
        raise
    except (Exception, PanicException) as e:
        first_line = (str(e).splitlines() or [""])[0][:120]
        raise DataFetchError(f"{what} failed ({type(e).__name__}: {first_line})") from e
