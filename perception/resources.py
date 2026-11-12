"""Read-only, project-confined resource resolution shared by all providers."""
from pathlib import Path


def resource_file(root: Path, name: str) -> Path:
    path = (root / name).resolve()
    if not path.is_relative_to(root.resolve()) or not path.is_file():
        raise ValueError("Missing or external page resource: " + name)
    return path
