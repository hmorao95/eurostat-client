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

Helpers
-------

.. autofunction:: eurostat_client.build_session

Constants
---------

.. data:: eurostat_client.BASE

   The default dissemination API data endpoint,
   ``https://ec.europa.eu/eurostat/api/dissemination/statistics/1.0/data``.
   A dataset's JSON-stat response is fetched from ``BASE/<dataset code>``.

Command line
------------

.. autofunction:: eurostat_client.main
