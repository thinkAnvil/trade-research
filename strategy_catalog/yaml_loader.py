"""Strict YAML loading that rejects duplicate keys and non-mapping roots."""

from __future__ import annotations

from pathlib import Path

import yaml
from yaml.constructor import ConstructorError
from yaml.nodes import MappingNode
from yaml.resolver import BaseResolver

from strategy_catalog.errors import CatalogErrorCode, StrategyCatalogError


class _UniqueKeySafeLoader(yaml.SafeLoader):
    pass


def _construct_unique_mapping(
    loader: _UniqueKeySafeLoader,
    node: MappingNode,
    deep: bool = False,
) -> dict[object, object]:
    loader.flatten_mapping(node)
    mapping: dict[object, object] = {}
    for key_node, value_node in node.value:
        key = loader.construct_object(key_node, deep=deep)
        try:
            duplicate = key in mapping
        except TypeError as exc:
            raise ConstructorError(
                "while constructing a mapping",
                node.start_mark,
                "mapping keys must be scalar and hashable",
                key_node.start_mark,
            ) from exc
        if duplicate:
            raise ConstructorError(
                "while constructing a mapping",
                node.start_mark,
                f"duplicate key: {key!r}",
                key_node.start_mark,
            )
        mapping[key] = loader.construct_object(value_node, deep=deep)
    return mapping


_UniqueKeySafeLoader.add_constructor(
    BaseResolver.DEFAULT_MAPPING_TAG,
    _construct_unique_mapping,
)


def load_yaml_mapping(
    path: Path,
    *,
    missing_code: CatalogErrorCode,
    description: str,
) -> dict[str, object]:
    resolved = path.resolve()
    if not resolved.is_file():
        raise StrategyCatalogError(missing_code, f"{description} file is missing")
    try:
        with resolved.open(encoding="utf-8") as stream:
            value = yaml.load(stream, Loader=_UniqueKeySafeLoader)
    except ConstructorError as exc:
        if "duplicate key" in str(exc):
            raise StrategyCatalogError(
                CatalogErrorCode.YAML_DUPLICATE_KEY,
                f"{description} contains a duplicate key",
            ) from exc
        raise StrategyCatalogError(
            CatalogErrorCode.YAML_INVALID,
            f"{description} YAML mapping is invalid",
        ) from exc
    except (OSError, UnicodeError, yaml.YAMLError) as exc:
        raise StrategyCatalogError(
            CatalogErrorCode.YAML_INVALID,
            f"{description} YAML cannot be read",
        ) from exc
    if not isinstance(value, dict) or any(not isinstance(key, str) for key in value):
        raise StrategyCatalogError(
            CatalogErrorCode.YAML_INVALID,
            f"{description} must be a string-keyed mapping",
        )
    return value
