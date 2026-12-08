"""Copy test output to the runner and its log across pipes of differing capacity."""
import sys


def main(path):
    with open(path, "wb") as log:
        while chunk := sys.stdin.buffer.read1(65536):
            log.write(chunk)
            log.flush()
            sys.stdout.buffer.write(chunk)
            sys.stdout.buffer.flush()


if __name__ == "__main__":
    main(sys.argv[1])
