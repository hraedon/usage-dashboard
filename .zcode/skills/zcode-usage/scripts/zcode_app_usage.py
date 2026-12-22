"""Read local ZCode App Usage through its stdio App Server."""

from __future__ import annotations

import argparse
import json
import os
import shutil
import subprocess
import sys
import tempfile
from pathlib import Path

APP_SERVER_ARGS = ("app-server", "--stdio", "--surface", "desktop")
RANGES = ("7d", "30d", "all")


class UsageError(Exception):
    """A diagnostic that can be printed without exposing child output."""


def app_server_command(env: dict[str, str]) -> list[str]:
    if zcode := shutil.which("zcode"):
        return [zcode, *APP_SERVER_ARGS]

    # The Windows desktop installer ships the CLI as a Node bundle, off PATH.
    local_app_data = env.get("LOCALAPPDATA")
    node = shutil.which("node")
    if not local_app_data or not node:
        raise UsageError("requires zcode on PATH or the Windows ZCode desktop bundle and Node.js")
    resources = Path(local_app_data) / "Programs" / "ZCode" / "resources"
    bundle = resources / "glm" / "zcode.cjs"
    builtin_config = resources / "config" / "provider" / "zcode-builtin.json"
    if not bundle.is_file() or not builtin_config.is_file():
        raise UsageError("could not find the ZCode desktop CLI bundle in the default install")
    data_base = Path(env.get("ZCODE_DATA_BASE_DIR") or Path.home())
    env.setdefault("ZCODE_BUILTIN_PROVIDER_CONFIG_FILE", str(builtin_config))
    personal_config = data_base / ".zcode" / "v2" / "provider_config.json"
    env.setdefault("ZCODE_PERSONAL_PROVIDER_CONFIG_FILE", str(personal_config))
    return [node, str(bundle), *APP_SERVER_ARGS]


def read_app_usage(usage_range: str) -> dict[str, object]:
    env = os.environ.copy()
    env.pop("USAGE_DASHBOARD_AGENT_TOKEN", None)
    command = app_server_command(env)
    request = {"id": 1, "method": "v4/usage/stats", "params": {"range": usage_range}}
    try:
        with tempfile.TemporaryDirectory(prefix="zcode-app-usage-") as cwd:
            response = subprocess.run(
                command,
                input=json.dumps(request) + "\n",
                stdout=subprocess.PIPE,
                stderr=subprocess.DEVNULL,
                encoding="utf-8",
                cwd=cwd,
                env=env,
                timeout=20,
                check=True,
            )
    except (OSError, subprocess.SubprocessError, UnicodeError) as exc:
        raise UsageError("ZCode App Server query failed") from exc

    for line in response.stdout.splitlines():
        try:
            frame = json.loads(line)
        except ValueError:
            continue
        if not isinstance(frame, dict) or frame.get("id") != request["id"]:
            continue
        result = frame.get("result")
        if (
            isinstance(result, dict)
            and result.get("range") == usage_range
            and isinstance(result.get("summary"), dict)
        ):
            return result
        raise UsageError("ZCode App Server did not return a supported usage snapshot")
    raise UsageError("ZCode App Server returned no usage response")


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--range", choices=RANGES, default="7d", dest="usage_range")
    args = parser.parse_args()
    try:
        result = json.dumps(read_app_usage(args.usage_range), allow_nan=False)
    except UsageError as exc:
        print(f"zcode-app-usage: {exc}", file=sys.stderr)
        return 1
    except ValueError:
        print("zcode-app-usage: ZCode returned invalid usage values", file=sys.stderr)
        return 1
    print(result)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
