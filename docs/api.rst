API reference
=============

Clients
-------

.. autoclass:: eurostat_client.Eurostat
   :members:
   :undoc-members:
   :show-inheritance:

.. autoclass:: eurostat_client.AsyncEurostat
   :members:
   :undoc-members:
   :show-inheritance:

Errors
------

.. autoexception:: eurostat_client.ExtractionPendingError

Helpers
-------

.. autofunction:: eurostat_client.build_session

Constants
---------

.. data:: eurostat_client.BASE

   The default dissemination API data endpoint,
   ``https://ec.europa.eu/eurostat/api/dissemination/statistics/1.0/data``.
   A dataset's JSON-stat response is fetched from ``BASE/<dataset code>``.

.. data:: eurostat_client.RATE_LIMIT

   The request rate both clients keep to: one request per second, shared by
   every client in the process (a :class:`wrapkit.http.RateLimit`). Eurostat
   publishes no number; this is the client's choice.

Command line
------------

.. autofunction:: eurostat_client.main
