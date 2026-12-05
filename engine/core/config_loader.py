"""Strict JSON configuration loading."""

import json
from pathlib import Path
from typing import Type, TypeVar, Union, cast

from engine.core.error_handler import ConfigurationError

T = TypeVar("T")
PathInput = Union[str, Path]


def _reject_non_finite_constant(value: str) -> None:
    raise ValueError("Non-standard JSON numeric constant: {}".format(value))


def load_json(path: PathInput, expected_type: Type[T]) -> T:
    """Load UTF-8 JSON and require its top-level value to match expected_type."""
    config_path = Path(path)
    try:
        with config_path.open("r", encoding="utf-8") as config_file:
            data = json.load(
                config_file,
                parse_constant=_reject_non_finite_constant,
            )
    except FileNotFoundError as error:
        raise ConfigurationError(
            "Configuration file does not exist: {}".format(config_path)
        ) from error
    except UnicodeDecodeError as error:
        raise ConfigurationError(
            "Configuration file is not valid UTF-8: {}".format(config_path)
        ) from error
    except json.JSONDecodeError as error:
        raise ConfigurationError(
            "Invalid JSON in {} at line {}, column {}: {}".format(
                config_path, error.lineno, error.colno, error.msg
            )
        ) from error
    except ValueError as error:
        raise ConfigurationError(
            "Invalid JSON in {}: {}".format(config_path, error)
        ) from error
    except OSError as error:
        raise ConfigurationError(
            "Could not read configuration file {}: {}".format(config_path, error)
        ) from error

    if not isinstance(data, expected_type):
        raise ConfigurationError(
            "Configuration file {} must contain {}; found {}.".format(
                config_path, expected_type.__name__, type(data).__name__
            )
        )
    return cast(T, data)
