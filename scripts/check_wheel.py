"""Import every ns module from an installed wheel, outside the source tree.

A wheel is the built package that `pip install` installs. Importing all of it
finds a module that the build left out, or that needs a package which is not
listed as a dependency. The source tree would hide both.

Run it as CI does, isolated from the working directory by Python's -I option:
uv run --isolated --no-project --with dist/*.whl python -I scripts/check_wheel.py
"""

import importlib
import importlib.metadata
import pkgutil
from pathlib import Path

import ns


def main() -> None:
    """Check where `ns` comes from and its version, then import every module."""

    # An `ns` from the repository would prove nothing about the wheel.
    source = Path(__file__).resolve().parents[1]
    location = Path(ns.__file__).resolve()
    if location.is_relative_to(source / "ns"):
        raise SystemExit("This is the source tree. Install the wheel instead.")

    # The version of the installed package comes from pyproject.toml, and must
    # match the one written in ns/__init__.py.
    version = importlib.metadata.version("ns.py")
    if ns.__version__ != version:
        raise SystemExit(f"ns says {ns.__version__}, its wheel says {version}.")

    # `walk_packages` finds the modules of all subpackages too.
    modules = list(pkgutil.walk_packages(ns.__path__, ns.__name__ + "."))
    for module in modules:
        importlib.import_module(module.name)

    print(f"Imported ns.py {version} and {len(modules)} submodules.")


if __name__ == "__main__":
    main()
