"""Errors from reading data a run needs."""

from contextlib import contextmanager

try:
    from polars.exceptions import PanicException
except ImportError:  # Intraday cloud sweeps read JSON and don't install Polars.
    _READ_ERRORS = (Exception,)
else:
    _READ_ERRORS = (Exception, PanicException)


class DataFetchError(RuntimeError):
    """A query the run needs failed, so it has no result to give."""


@contextmanager
def reading(what):
    """Name the failed read and keep its cause for a local traceback."""
    try:
        yield
    except DataFetchError:
        raise
    except _READ_ERRORS as e:
        first_line = (str(e).splitlines() or [""])[0][:120]
        raise DataFetchError(f"{what} failed ({type(e).__name__}: {first_line})") from e
