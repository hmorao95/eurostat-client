"""
Run the command-line interface as ``python -m eurostat_client``.

The ``eurostat-client`` console script runs the same :func:`eurostat_client.cli.cli`.
"""

from eurostat_client.cli import cli

if __name__ == "__main__":
    cli()
