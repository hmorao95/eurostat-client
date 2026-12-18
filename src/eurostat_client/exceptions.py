"""
This module defines the exception and warning classes of :mod:`eurostat_client`.

:class:`ExtractionPendingError` is raised when a big extraction is still being
prepared; :class:`MissingCodesWarning` is issued when requested codes have no
observation in the response. A client asked to go faster than ``RATE_LIMIT``
raises wrapkit's ``RateLimitError``.
"""

from __future__ import annotations  # For postponed evaluation of annotations


class ExtractionPendingError(RuntimeError):
    """
    This class signals that Eurostat is still preparing a big extraction after the polling timeout.

    The API answers a request it treats asynchronously with an
    ``ASYNCHRONOUS_RESPONSE`` warning (status 413) instead of data, and has no
    callback: the same request must be sent again later. The clients do so every
    ``async_poll_interval`` seconds; this is raised once ``async_timeout``
    seconds have passed without data. Sending the same request later picks up
    the prepared data.
    """


class MissingCodesWarning(UserWarning):
    """
    This class warns that a requested code has no observation in the response.

    Eurostat does not reject a filter code it has no data for. The
    dissemination API drops an unknown code from the dimension's categories;
    Comext keeps it there, with its label, but sends no value for it. Either
    way the code is missing from the rows (and a request where every code is
    missing comes back empty) without an error. The clients compare each
    filtered dimension's requested codes with the observations they got and
    issue this warning, naming the codes, once per request.

    A code is named whether it is not a code of the dataset at all or a valid
    code with no data for the request (period and other filters): the API does
    not tell the two apart. The other codes' rows are returned as usual. To
    make it an error, ``warnings.simplefilter("error", MissingCodesWarning)``;
    to silence it, ``warnings.simplefilter("ignore", MissingCodesWarning)``.
    """
