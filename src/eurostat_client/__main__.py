"""
Module entry point enabling ``python -m eurostat_client``.

Running the package as a module delegates to :func:`eurostat_client.core.main`,
which launches the Fire-generated command-line interface, the same as the
``eurostat-client`` console script.
"""

from __future__ import annotations

from eurostat_client.core import main

if __name__ == "__main__":
    main()
