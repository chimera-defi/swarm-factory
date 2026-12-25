"""Console entry point for the extensionless `swarm` script (used by `uv run swarm`)."""
import importlib.machinery, importlib.util, pathlib, sys


def script():
    """The extensionless `swarm` script as a module."""
    root = pathlib.Path(__file__).resolve().parent
    sys.path.insert(0, str(root))
    loader = importlib.machinery.SourceFileLoader("swarm", str(root / "swarm"))
    mod = importlib.util.module_from_spec(importlib.util.spec_from_loader("swarm", loader))
    loader.exec_module(mod)
    return mod


def main():
    script().main()


if __name__ == "__main__":
    main()
