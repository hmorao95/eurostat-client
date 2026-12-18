"""
This module runs the command-line interface as ``python -m eurostat_client``.

The ``eurostat-client`` console script runs the same :func:`eurostat_client.cli.cli`.
"""

from eurostat_client.cli import cli  # For the console script run by ``python -m``

if __name__ == "__main__":
    cli()
