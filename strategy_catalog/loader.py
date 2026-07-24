"""importlib loader restricted to one reviewed local strategy package root."""

from __future__ import annotations

import importlib
import inspect
import sys
from contextlib import contextmanager
from pathlib import Path
from types import ModuleType

from strategy_api.v1 import STRATEGY_PLUGIN_API_VERSION, StrategyPlugin
from strategy_catalog.errors import CatalogErrorCode, StrategyCatalogError
from strategy_catalog.model import StrategyManifest


class TrustedStrategyLoader:
    """Loads trusted local code; this allowlist is not a Python sandbox."""

    def __init__(self, trusted_root: Path) -> None:
        self.trusted_root = trusted_root.resolve()
        if not self.trusted_root.is_dir() or not (self.trusted_root / "__init__.py").is_file():
            raise StrategyCatalogError(
                CatalogErrorCode.CATALOG_NOT_FOUND,
                "trusted strategy root must be a local Python package",
            )

    def load(self, manifest: StrategyManifest) -> StrategyPlugin:
        package_dir = manifest.source_path.parent.resolve()
        _require_within(package_dir, self.trusted_root, "strategy package leaves trusted root")
        if not (package_dir / "__init__.py").is_file():
            raise StrategyCatalogError(
                CatalogErrorCode.UNTRUSTED_ENTRYPOINT,
                "strategy manifest directory must be a Python package",
            )

        module_name, attribute_name = manifest.entrypoint.split(":", 1)
        relative_package = package_dir.relative_to(self.trusted_root)
        trusted_prefix = ".".join((self.trusted_root.name, *relative_package.parts))
        if module_name != trusted_prefix and not module_name.startswith(f"{trusted_prefix}."):
            raise StrategyCatalogError(
                CatalogErrorCode.UNTRUSTED_ENTRYPOINT,
                "entrypoint module is outside its trusted local strategy package",
            )

        try:
            with _import_path(self.trusted_root.parent):
                importlib.invalidate_caches()
                module = importlib.import_module(module_name)
        except Exception as exc:
            raise StrategyCatalogError(
                CatalogErrorCode.ENTRYPOINT_LOAD_FAILED,
                f"entrypoint module raised {type(exc).__name__} while importing",
            ) from exc
        _require_module_within(module, package_dir)

        try:
            entrypoint = getattr(module, attribute_name)
        except AttributeError as exc:
            raise StrategyCatalogError(
                CatalogErrorCode.ENTRYPOINT_LOAD_FAILED,
                "entrypoint class does not exist",
            ) from exc
        if not inspect.isclass(entrypoint):
            raise StrategyCatalogError(
                CatalogErrorCode.ENTRYPOINT_LOAD_FAILED,
                "entrypoint attribute must be a class",
            )
        defining_module = inspect.getmodule(entrypoint)
        if defining_module is None:
            raise StrategyCatalogError(
                CatalogErrorCode.UNTRUSTED_ENTRYPOINT,
                "entrypoint class origin cannot be verified",
            )
        _require_module_within(defining_module, package_dir)

        try:
            plugin = entrypoint()
        except Exception as exc:
            raise StrategyCatalogError(
                CatalogErrorCode.ENTRYPOINT_LOAD_FAILED,
                f"entrypoint constructor raised {type(exc).__name__}",
            ) from exc
        try:
            conforms = isinstance(plugin, StrategyPlugin)
            plugin_api_version = plugin.api_version
        except Exception as exc:
            raise StrategyCatalogError(
                CatalogErrorCode.PLUGIN_CONTRACT_INVALID,
                "entrypoint object cannot be inspected as StrategyPlugin",
            ) from exc
        if not conforms or type(plugin_api_version) is not int:
            raise StrategyCatalogError(
                CatalogErrorCode.PLUGIN_CONTRACT_INVALID,
                "entrypoint object does not implement StrategyPlugin",
            )
        if plugin_api_version != manifest.api_version \
                or plugin_api_version != STRATEGY_PLUGIN_API_VERSION:
            raise StrategyCatalogError(
                CatalogErrorCode.UNSUPPORTED_API_VERSION,
                "entrypoint API version does not match its manifest",
            )
        return plugin


def _require_module_within(module: ModuleType, package_dir: Path) -> None:
    source = getattr(module, "__file__", None)
    if not isinstance(source, str):
        raise StrategyCatalogError(
            CatalogErrorCode.UNTRUSTED_ENTRYPOINT,
            "entrypoint must come from a file-backed local module",
        )
    _require_within(Path(source).resolve(), package_dir, "entrypoint origin is not trusted")


def _require_within(path: Path, root: Path, message: str) -> None:
    try:
        path.relative_to(root)
    except ValueError as exc:
        raise StrategyCatalogError(CatalogErrorCode.UNTRUSTED_ENTRYPOINT, message) from exc


@contextmanager
def _import_path(path: Path):
    value = str(path)
    inserted = value not in sys.path
    if inserted:
        sys.path.insert(0, value)
    try:
        yield
    finally:
        if inserted:
            try:
                sys.path.remove(value)
            except ValueError:
                pass
