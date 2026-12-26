"""This module tests :mod:`eurostat_client.cli`; the network is faked throughout."""

from __future__ import annotations  # For postponed evaluation of annotations

import json  # For reading the printed JSON
import logging  # For log levels and the package logger
import sys  # For the command-line arguments
import time  # For the polls' waits, skipped here
from pathlib import Path  # For the log file and output paths
from typing import Any  # For type hints

import fire  # For driving the CLI facade
import pandas as pd  # For reading back the written files
import pytest  # For fixtures, markers and raises
import requests  # For a failing HTTP answer

from eurostat_client import (
    BASE,  # For the dissemination API base URL
    COMEXT_BASE,  # For the Comext base URL
    Eurostat,  # For the client the CLI builds
)
from eurostat_client import cli as es_cli  # For the CLI facade and entry points
from fakes import (
    COMEXT_PAYLOAD,  # For the Comext answer
    EMPTY_PAYLOAD,  # For an answer without observations
    PAYLOAD,  # For the dataset answer
    PAYLOAD_UNITS,  # For the answer with units
    PENDING,  # For the pending-extraction answer
    TIDY_COLUMNS,  # For the expected tidy columns
    FakeSession,  # For the fake session
    make_cli,  # For a CLI on the fake API
    make_client,  # For a client on the fake API
    revised,  # For an answer with revised values
    serve_cli,  # For serving the fake API to the CLI
)


def test_cli_data() -> None:
    """This function checks that ``data`` prints JSON rows, honours ``--limit`` and passes filters through."""
    cli, session = make_cli()
    out = fire.Fire(
        cli, command=["data", "x", "--geo", "DE", "--limit", "1", "--labels=False"]
    )
    assert json.loads(out) == [{"geo": "DE", "time": "2020", "value": 10}]
    assert session.calls[0][1]["geo"] == "DE"


@pytest.mark.parametrize(
    ("typed", "sent"),
    [
        ("[01012100,01012910]", ["01012100", "01012910"]),
        ("[27101999, 01012100]", ["27101999", "01012100"]),
        ("[Y15-24,Y15-64]", ["Y15-24", "Y15-64"]),
        ("['01',\"02\"]", ["01", "02"]),
        ("['01',02]", ["01", "02"]),
        ('["00","10"]', ["00", "10"]),
        ("[DE]", ["DE"]),
        ("01012100", "01012100"),
        ("C10-C12", "C10-C12"),
    ],
)
def test_cli_codes_keep_zeros_and_hyphens(typed: str, sent: str | list[str]) -> None:
    """This function checks that a code, or each code of a list, is sent as it is spelled."""
    cli, session = make_cli()
    fire.Fire(cli, command=["data", "x", "--product", typed])
    assert session.calls[0][1]["product"] == sent


@pytest.mark.parametrize(
    "command",
    [
        ["data", "x", "--tidy"],
        ["dimensions", "x"],
        ["categories", "x", "geo"],
        ["raw", "x"],
        ["to-parquet", "x.parquet", "x"],
        ["update-csv", "x.csv", "x"],
    ],
)
def test_cli_code_lists_on_every_command(
    command: list[str], tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """This function checks that every command that takes filters splits such a list."""
    monkeypatch.chdir(tmp_path)
    cli, session = make_cli()
    fire.Fire(cli, command=[*command, "--product", "[01012100,01012910]"])
    assert session.calls[0][1]["product"] == ["01012100", "01012910"]


def test_cli_dimensions_and_categories() -> None:
    """This function checks that ``dimensions`` summarises and ``categories`` lists one dimension."""
    cli, _ = make_cli()
    assert (
        fire.Fire(cli, command=["dimensions", "x"])
        == "geo (Geo): 2 categories\ntime (Time): 2 categories"
    )
    assert json.loads(fire.Fire(cli, command=["categories", "x", "geo"])) == {
        "DE": "Germany",
        "FR": "France",
    }
    with pytest.raises(ValueError, match="unknown dimension"):
        cli.categories("x", "nace_r2")


def test_cli_raw() -> None:
    """This function checks that ``raw`` prints the JSON-stat payload."""
    cli, _ = make_cli()
    assert json.loads(cli.raw("x")) == PAYLOAD


def test_main_reports_errors(
    monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    """This function checks that expected errors exit with code 1 and a one-line message."""

    def _fail(self: Eurostat, *args: Any, **kwargs: Any) -> dict[str, Any]:
        msg = "404 Client Error"
        raise requests.HTTPError(msg)

    monkeypatch.setattr(Eurostat, "dataset_json", _fail)
    monkeypatch.setattr(sys, "argv", ["eurostat-client", "raw", "nope"])
    with pytest.raises(SystemExit) as info:
        es_cli.main()
    assert info.value.code == 1
    assert "404 Client Error" in capsys.readouterr().err


def test_main_gives_the_reason_of_a_refusal(
    monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    """This function checks that a misspelt dimension is named in the one-line error."""
    answer = {"error": [{"status": 400, "label": 'Dimension "TYPO" is not defined'}]}
    serve_cli(monkeypatch, lambda: FakeSession(answer, 400))
    monkeypatch.setattr(sys, "argv", ["eurostat-client", "data", "x", "--typo", "X"])
    with pytest.raises(SystemExit):
        es_cli.main()
    (line,) = capsys.readouterr().err.splitlines()
    assert line.startswith("Error: 400 Client Error")
    assert line.endswith('Eurostat\'s reason: Dimension "TYPO" is not defined')


@pytest.mark.parametrize("status", [413, 200])
@pytest.mark.parametrize(
    "command",
    [
        ["data", "x"],
        ["data", "x", "--tidy"],
        ["dimensions", "x"],
        ["categories", "x", "geo"],
        ["raw", "x"],
        ["to-parquet", "x.parquet", "x"],
        ["update-csv", "x.csv", "x"],
    ],
)
def test_main_reports_a_pending_extraction(
    command: list[str],
    status: int,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
    tmp_path: Path,
) -> None:
    """This function checks that an extraction still in preparation ends in one line and exit code 1."""
    monkeypatch.chdir(tmp_path)
    waits: list[float] = []
    monkeypatch.setattr(time, "sleep", waits.append)
    serve_cli(monkeypatch, lambda: FakeSession(PENDING, status))
    monkeypatch.setattr(sys, "argv", ["eurostat-client", *command])
    with pytest.raises(SystemExit) as info:
        es_cli.main()
    assert info.value.code == 1
    assert sum(waits) == 900
    out, err = capsys.readouterr()
    assert not out
    (line,) = err.splitlines()
    assert line.startswith("Error: Eurostat is still preparing x after 900 s")
    assert "Send the same request again later" in line
    assert list(tmp_path.iterdir()) == []


def test_configure_logging_rejects_unknown_level() -> None:
    """This function checks that a misspelled level is a clear error, not a silent default."""
    with pytest.raises(ValueError, match="log_level must be one of"):
        es_cli._configure_logging("loud")


def test_configure_logging_does_not_stack_handlers() -> None:
    """This function checks that reconfiguring replaces the CLI handlers instead of adding more."""
    es_cli._configure_logging("INFO")
    es_cli._configure_logging("DEBUG")
    log = logging.getLogger("eurostat_client")
    ours = [h for h in log.handlers if getattr(h, es_cli._CLI_HANDLER_FLAG, False)]
    assert len(ours) == 1
    assert log.level == logging.DEBUG


def test_configure_logging_console_goes_to_stderr(
    capsys: pytest.CaptureFixture[str],
) -> None:
    """This function checks that console log lines go to stderr so stdout stays pipeable."""
    es_cli._configure_logging("INFO")
    logging.getLogger("eurostat_client").info("hello from the log")
    captured = capsys.readouterr()
    assert "hello from the log" in captured.err
    assert "hello from the log" not in captured.out


def test_configure_logging_file_gets_debug(tmp_path: Path) -> None:
    """This function checks that the log file records DEBUG lines even when the console is quieter."""
    log_file = tmp_path / "run.log"
    es_cli._configure_logging("WARNING", str(log_file))
    logging.getLogger("eurostat_client").debug("detail for the file")
    text = log_file.read_text(encoding="utf-8")
    assert "eurostat_client - DEBUG - detail for the file" in text


def test_log_file_traceback_has_no_color_codes(tmp_path: Path) -> None:
    """This function checks that a traceback colored for the console is written plain to the log file."""
    log_file = tmp_path / "run.log"
    es_cli._configure_logging("DEBUG", str(log_file))
    for handler in logging.getLogger("eurostat_client").handlers:
        formatter = getattr(handler, "formatter", None)
        if formatter is not None and hasattr(formatter, "force_color"):
            formatter.force_color = True  # color the console even off a tty
    with pytest.raises(ValueError, match="log_level") as info:
        es_cli._configure_logging("loud")
    logging.getLogger("eurostat_client").debug("failed", exc_info=info.value)
    text = log_file.read_text(encoding="utf-8")
    assert "ValueError: log_level must be one of" in text
    assert "\x1b[" not in text


@pytest.mark.parametrize(
    "command",
    [
        ["--log-level", "info", "dimensions", "x", "--geo", "DE"],
        ["dimensions", "x", "--geo", "DE", "--log-level", "info"],
    ],
)
def test_cli_log_level_flag(
    command: list[str],
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    """This function checks that --log-level works before or after the subcommand, never as a filter."""
    session = FakeSession()
    serve_cli(monkeypatch, lambda: session)
    out = fire.Fire(es_cli._Cli, command=command)
    assert "geo (Geo)" in out
    assert logging.getLogger("eurostat_client").level == logging.INFO
    # The flag is consumed by the CLI, not sent to the API as a query key.
    assert session.calls[0][1] == {"format": "JSON", "lang": "en", "geo": "DE"}
    assert "INFO" not in capsys.readouterr().out


def test_main_writes_traceback_to_log_file(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    """This function checks that on an expected error the log file keeps the full traceback."""
    log_file = tmp_path / "eurostat.log"
    session = FakeSession(status=404)
    serve_cli(monkeypatch, lambda: session)
    monkeypatch.setattr(
        sys, "argv", ["eurostat-client", "--log-file", str(log_file), "raw", "nope"]
    )
    with pytest.raises(SystemExit):
        es_cli.main()
    text = log_file.read_text(encoding="utf-8")
    assert "Command failed" in text
    assert "Traceback" in text


def test_cli_tidy_and_writers(tmp_path: Path) -> None:
    """This function checks that the CLI passes ``--tidy`` through and writes Parquet and CSV extracts."""
    cli = es_cli._Cli()
    cli._es, _ = make_client(PAYLOAD_UNITS)
    out = fire.Fire(cli, command=["data", "x", "--tidy", "--limit", "2"])
    assert out.splitlines()[0].split() == TIDY_COLUMNS
    assert len(out.splitlines()) == 3

    target = tmp_path / "x.parquet"
    msg = fire.Fire(cli, command=["to-parquet", str(target), "x", "--tidy"])
    assert msg == f"Wrote {target}"
    assert pd.read_parquet(target).columns.tolist() == TIDY_COLUMNS

    csv = tmp_path / "x.csv"
    msg = fire.Fire(cli, command=["update-csv", str(csv), "x", "--labels=False"])
    assert msg == f"Created {csv} with 5 rows"
    assert "geo_label" not in pd.read_csv(csv).columns
    msg = fire.Fire(cli, command=["update-csv", str(csv), "x", "--labels=False"])
    assert msg == f"{csv} is up to date (5 rows)"


def test_main_bare_labels_flag_keeps_dataset(
    monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    """This function checks that a bare ``--labels`` before the dataset does not swallow it."""
    monkeypatch.setattr(Eurostat, "dataset_json", lambda *_a, **_k: PAYLOAD)
    monkeypatch.setattr(sys, "argv", ["eurostat-client", "data", "--labels", "x"])
    es_cli.main()
    rows = json.loads(capsys.readouterr().out)
    assert rows[0]["geo_label"] == "Germany"


@pytest.mark.parametrize(
    ("argv", "base"),
    [
        (["--comext", "dimensions", "DS-045409"], COMEXT_BASE),
        (["dimensions", "DS-045409", "--comext"], COMEXT_BASE),
        (["dimensions", "DS-045409"], BASE),
    ],
)
def test_cli_comext_flag(
    argv: list[str],
    base: str,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    """This function checks that a bare ``--comext`` before or after the command switches the endpoint."""
    session = FakeSession(COMEXT_PAYLOAD)
    serve_cli(monkeypatch, lambda: session)
    monkeypatch.setattr(sys, "argv", ["eurostat-client", *argv])
    es_cli.main()
    assert "partner (partner): 3 categories" in capsys.readouterr().out
    url, params, _ = session.calls[0]
    assert url == f"{base}/DS-045409"
    # The flag is consumed by the CLI, not sent to the API as a query key.
    assert params == {"format": "JSON", "lang": "en"}


@pytest.mark.filterwarnings("default::eurostat_client.MissingCodesWarning")
def test_cli_logs_missing_codes(
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
    tmp_path: Path,
) -> None:
    """This function checks that on the command line the warning is a log line on stderr and in the file."""
    log_file = tmp_path / "run.log"
    session = FakeSession(COMEXT_PAYLOAD)
    serve_cli(monkeypatch, lambda: session)
    argv = ["--comext", "--log-file", str(log_file), "data", "DS-045409"]
    argv += ["--partner", "[AE,EXT_EU27_2020]", "--labels=False"]
    monkeypatch.setattr(sys, "argv", ["eurostat-client", *argv])
    es_cli.main()
    out, err = capsys.readouterr()
    assert len(json.loads(out)) == 6  # the fake serves every row
    assert "no observations for partner EXT_EU27_2020" in err
    assert "fire" not in err  # not Python's "file:line: Warning" quoting Fire
    text = log_file.read_text(encoding="utf-8")
    assert "WARNING - DS-045409: no observations for partner EXT_EU27_2020" in text


def test_cli_missing_codes_as_error(
    monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    """This function checks that under ``-W error`` (here pytest's own filter) it is a one-line error."""
    serve_cli(monkeypatch, FakeSession)
    monkeypatch.setattr(sys, "argv", ["eurostat-client", "raw", "x", "--geo", "ZZ"])
    with pytest.raises(SystemExit) as info:
        es_cli.main()
    assert info.value.code == 1
    assert capsys.readouterr().err.startswith("Error: x: no observations for geo ZZ.")


def test_cli_showwarning_passes_other_warnings_on(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """This function checks that warnings other than MissingCodesWarning reach Python's own printer."""
    shown: list[tuple[Any, ...]] = []
    monkeypatch.setattr(es_cli, "_SHOW_WARNING", lambda *args: shown.append(args))
    es_cli._cli_showwarning("old", DeprecationWarning, "f.py", 3)
    assert shown == [("old", DeprecationWarning, "f.py", 3, None, None)]


def test_utf8_pipes(monkeypatch: pytest.MonkeyPatch) -> None:
    """This function checks that piped standard streams are switched to UTF-8."""

    class Stream:
        def __init__(self) -> None:
            """This method starts in the Windows ANSI code page."""
            self.encoding = "cp1252"

        @staticmethod
        def isatty() -> bool:
            """This method pretends to be a pipe."""
            return False

        def reconfigure(self, encoding: str) -> None:
            """This method takes the new encoding."""
            self.encoding = encoding

    piped = Stream()
    monkeypatch.setattr("eurostat_client.cli.io.TextIOWrapper", Stream)
    monkeypatch.setattr(sys, "__stdout__", piped)
    monkeypatch.setattr(sys, "__stderr__", None)
    es_cli._utf8_pipes()
    assert piped.encoding == "utf-8"


def test_cli_runs_main_and_returns_none(monkeypatch: pytest.MonkeyPatch) -> None:
    """This function checks that the console-script target sets up the pipes, runs main and returns None."""
    calls: list[str] = []
    monkeypatch.setattr(es_cli, "_utf8_pipes", lambda: calls.append("pipes"))
    monkeypatch.setattr(es_cli, "main", lambda: calls.append("main"))
    es_cli.cli()
    assert calls == ["pipes", "main"]


def test_cli_update_csv_status_lines(tmp_path: Path) -> None:
    """This function checks the update-csv status line for a revision and for an empty pull."""
    cli = es_cli._Cli()
    cli._es, session = make_client(PAYLOAD_UNITS)
    csv = tmp_path / "x.csv"
    fire.Fire(cli, command=["update-csv", str(csv), "x"])
    session.payload = revised(PAYLOAD_UNITS)
    msg = fire.Fire(cli, command=["update-csv", str(csv), "x"])
    assert msg == f"Added 1 new and 1 revised rows -> {csv} (6 rows)"
    session.payload = EMPTY_PAYLOAD
    msg = fire.Fire(cli, command=["update-csv", str(csv), "x"])
    assert msg == f"The pull returned no observations; {csv} left as it is"
