from .cli import app as app  # re-export Typer app for script entrypoint


def main() -> None:  # pragma: no cover - legacy entrypoint
    from .cli import main as _main

    _main()
