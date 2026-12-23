import pytest

from report import error


def test_error_without_exception(capsys: pytest.CaptureFixture[str]) -> None:
    error("something went wrong")
    out, err = capsys.readouterr()
    assert out == "** Error something went wrong\n"
    assert err == "** Error something went wrong\n"


def test_error_with_exception(capsys: pytest.CaptureFixture[str]) -> None:
    error("doing a thing", ValueError("oops"))
    out, err = capsys.readouterr()
    assert out == "** Error doing a thing: ValueError: oops\n"
    # The last line is from the traceback.
    assert err.endswith("\nValueError: oops\n")
