"""Entry point for `python -m cribl_cli` and the `cribl` console script."""

from cribl_cli.cli import cli


def main() -> None:
    # Name the program "cribl" in usage and help, however it was started.
    cli(standalone_mode=True, prog_name="cribl")


if __name__ == "__main__":
    main()
