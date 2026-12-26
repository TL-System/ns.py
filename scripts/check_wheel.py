"""Import every ns module from an installed wheel, outside the source tree.

Run it as CI does, isolated from the working directory by Python's -I option:
uv run --isolated --no-project --with dist/*.whl python -I scripts/check_wheel.py
"""

import importlib
import importlib.metadata
import pkgutil
from pathlib import Path

import ns


def main() -> None:
    source = Path(__file__).resolve().parents[1]
    location = Path(ns.__file__).resolve()
    if location.is_relative_to(source / "ns"):
        raise SystemExit("This is the source tree. Install the wheel instead.")
    version = importlib.metadata.version("ns.py")
    if ns.__version__ != version:
        raise SystemExit(f"ns says {ns.__version__}, its wheel says {version}.")
    modules = list(pkgutil.walk_packages(ns.__path__, ns.__name__ + "."))
    for module in modules:
        importlib.import_module(module.name)
    print(f"Imported ns.py {version} and {len(modules)} submodules.")


if __name__ == "__main__":
    main()
