"""Blender-side JSON protocol worker."""

import argparse
import json
import os
import sys
from pathlib import Path

sys.dont_write_bytecode = True
sys.path.insert(0, str(Path(__file__).resolve().parent))

from scene_ops import execute


def _reject_constant(value):
    raise ValueError("Non-standard JSON constant: {}".format(value))


def _reject_duplicate_pairs(pairs):
    result = {}
    for key, value in pairs:
        if key in result:
            raise ValueError("Duplicate JSON key: {}".format(key))
        result[key] = value
    return result


def _parse_arguments():
    try:
        separator = sys.argv.index("--")
    except ValueError as error:
        raise ValueError("Missing Blender argument separator '--'.") from error

    parser = argparse.ArgumentParser()
    parser.add_argument("--request", required=True)
    parser.add_argument("--response", required=True)
    return parser.parse_args(sys.argv[separator + 1 :])


def _read_request(path):
    with Path(path).open("r", encoding="utf-8") as request_file:
        request = json.load(
            request_file,
            parse_constant=_reject_constant,
            object_pairs_hook=_reject_duplicate_pairs,
        )
    if type(request) is not dict:
        raise ValueError("Request JSON must contain an object.")
    return request


def _write_response(path, response):
    payload = (
        json.dumps(
            response,
            sort_keys=True,
            separators=(",", ":"),
            ensure_ascii=False,
            allow_nan=False,
        )
        + "\n"
    ).encode("utf-8", errors="strict")
    descriptor = os.open(
        str(path),
        os.O_CREAT | os.O_EXCL | os.O_WRONLY,
        0o600,
    )
    with os.fdopen(descriptor, "wb") as response_file:
        response_file.write(payload)
        response_file.flush()
        os.fsync(response_file.fileno())


def main():
    arguments = _parse_arguments()
    request = None
    try:
        request = _read_request(arguments.request)
        operation = request.get("operation")
        result = execute(operation, request)
        response = {
            "ok": True,
            "operation": operation,
            "result": result,
        }
    except Exception as error:
        response = {
            "ok": False,
            "operation": request.get("operation") if request else None,
            "error": {
                "type": type(error).__name__,
                "message": str(error),
            },
        }

    _write_response(arguments.response, response)
    if not response["ok"]:
        raise RuntimeError(response["error"]["message"])


if __name__ == "__main__":
    main()
