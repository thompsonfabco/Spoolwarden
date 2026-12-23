"""Runs a command and passes its output on, cutting any line too long for a CI runner to read.

    line_guard.py COMMAND [ARG...]

GitHub's runner works on every output line. One line of 3,000,000 characters (a test id holding a whole test value) kept it
busy on one core long after the tests had ended, so the step never ended and no log was kept. A line over LINE_MAX bytes is
shown cut and fails the run; otherwise the command's own exit code is returned.
"""
import os
import subprocess
import sys

LINE_MAX = 8000  # bytes; far above any line a healthy run prints, far below what stalls the runner
SHOWN = 300      # bytes of a cut line that are still shown, enough to tell which test printed it


def main(command: list) -> int:
    cut = []  # the number, in the output, of each line that was cut
    env = dict(os.environ, PYTHONUNBUFFERED="1")  # a Python command's lines arrive as it writes them
    out = sys.stdout.buffer  # bytes pass through unchanged, whatever the command's encoding
    with subprocess.Popen(command, stdout=subprocess.PIPE, stderr=subprocess.STDOUT, env=env) as child:
        for number, line in enumerate(child.stdout, 1):
            if len(line.rstrip(b"\r\n")) > LINE_MAX:
                cut.append(number)
                line = line[:SHOWN] + b" ...[cut: %d bytes]\n" % len(line)
            out.write(line)
            out.flush()
    if cut:
        out.write(b"::error::output line(s) %s longer than %d bytes\n" % (", ".join(map(str, cut[:10])).encode(), LINE_MAX))
        out.flush()
        return child.returncode or 1
    return child.returncode


if __name__ == "__main__":
    if len(sys.argv) < 2:
        sys.exit(__doc__)
    sys.exit(main(sys.argv[1:]))
