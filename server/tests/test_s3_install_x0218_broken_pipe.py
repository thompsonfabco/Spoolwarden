"""RTA-X0218: output whose reader went away (`spoolwarden status | head -1`) ends the command quietly, with no
BrokenPipeError traceback, and what is written after it goes nowhere."""
from __future__ import annotations

import io
import os

import pytest

from spoolwarden import output


@pytest.mark.skipif(not hasattr(os, "pipe"), reason="needs a pipe")
def test_x0218_a_reader_that_went_away_ends_the_command_without_a_traceback():
    r, w = os.pipe()
    os.close(r)
    stream = io.TextIOWrapper(io.FileIO(w, "w"), encoding="utf-8")
    try:
        with pytest.raises(SystemExit) as ended:
            output._write(stream, ["a line nobody reads"] * 4096)
        assert ended.value.code == output.FAILED
        stream.write("more")        # what is still written after it goes nowhere, and raises nothing
        stream.flush()
    finally:
        try:
            stream.close()
        except OSError:
            pass
