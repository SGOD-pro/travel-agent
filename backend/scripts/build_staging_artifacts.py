"""Repeatable staging artifact builder and handler smoke-tester from uv.lock.

Builds Lambda-compatible Python 3.12 x86_64 artifacts into backend/build/ for:
  - api
  - orchestrator
  - evidence_collector
  - browser
  - route_optimizer

Then imports every declared SAM handler from its built artifact root and
invokes the FastAPI Mangum handler with a synthetic API Gateway v2 /health event.
"""

from __future__ import annotations

import hashlib
import json
import os
import shutil
import subprocess
import zipfile
from pathlib import Path

BACKEND_ROOT = Path(__file__).resolve().parent.parent
SRC_ROOT = BACKEND_ROOT / "src"
BUILD_ROOT = BACKEND_ROOT / "build"

ARTIFACTS: dict[str, list[str]] = {
    "api": ["functions.api.handler:handler"],
    "orchestrator": [
        "functions.orchestrator.execution.consumer:lambda_handler",
        "functions.orchestrator.execution.completion_consumer:lambda_handler",
        "functions.orchestrator.execution.scheduled:relay_handler",
        "functions.orchestrator.execution.scheduled:recovery_handler",
        "functions.orchestrator.execution.scheduled:reconciliation_handler",
    ],
    "evidence_collector": ["functions.evidence_collector.consumer:lambda_handler"],
    "browser": ["functions.browser.consumer:lambda_handler"],
    "route_optimizer": ["functions.route_optimizer.consumer:handler"],
}


def _dir_size_bytes(path: Path) -> int:
    return sum(p.stat().st_size for p in path.rglob("*") if p.is_file())


def _zip_artifact(src_dir: Path, zip_path: Path) -> tuple[int, str]:
    if zip_path.exists():
        zip_path.unlink()
    with zipfile.ZipFile(zip_path, "w", compression=zipfile.ZIP_DEFLATED) as zf:
        for file_path in sorted(src_dir.rglob("*")):
            if file_path.is_file():
                zf.write(file_path, file_path.relative_to(src_dir))
    digest = hashlib.sha256(zip_path.read_bytes()).hexdigest()
    return zip_path.stat().st_size, digest


def _smoke_test_artifact(name: str, artifact_dir: Path, handlers: list[str]) -> None:
    imports_code = []
    for spec in handlers:
        mod, attr = spec.split(":", 1)
        imports_code.append(
            f"m = importlib.import_module('{mod}'); assert callable(getattr(m, '{attr}'))"
        )
    extra = ""
    if name == "api":
        extra = """
from functions.api.handler import handler
event = {
    "version": "2.0",
    "routeKey": "GET /health",
    "rawPath": "/health",
    "rawQueryString": "",
    "headers": {"host": "staging.example.internal"},
    "requestContext": {
        "http": {"method": "GET", "path": "/health", "sourceIp": "127.0.0.1", "protocol": "HTTP/1.1"},
        "stage": "$default",
        "requestId": "smoke-req-1",
    },
    "isBase64Encoded": False,
}
resp = handler(event, None)
assert resp["statusCode"] == 200, f"Unexpected health response: {resp}"
"""
    script = (
        "import importlib\n"
        + "\n".join(imports_code)
        + "\n"
        + extra
        + f"\nprint('SMOKE_OK:{name}')\n"
    )
    env = dict(os.environ)
    env["PYTHONPATH"] = str(artifact_dir)
    env.setdefault("ENVIRONMENT", "staging")
    env.setdefault("DATABASE_URL", "postgresql+asyncpg://postgres:postgres@127.0.0.1:5432/travel_planning")
    env.setdefault("LAYA_ENDPOINT_URL", "")
    proc = subprocess.run(
        ["uv", "run", "--no-project", "--python", "3.12", "python", "-c", script],
        cwd=str(artifact_dir),
        env=env,
        capture_output=True,
        text=True,
        check=False,
    )
    if proc.returncode != 0:
        raise RuntimeError(
            f"Smoke test failed for {name}:\nSTDOUT:\n{proc.stdout}\nSTDERR:\n{proc.stderr}"
        )


def main() -> int:
    BUILD_ROOT.mkdir(parents=True, exist_ok=True)
    req_file = BUILD_ROOT / "requirements.lock.txt"
    subprocess.run(
        [
            "uv",
            "export",
            "--frozen",
            "--no-dev",
            "--no-hashes",
            "--no-emit-project",
            "--format",
            "requirements-txt",
            "-o",
            str(req_file),
        ],
        cwd=str(BACKEND_ROOT),
        check=True,
    )

    deps_cache = BUILD_ROOT / "_lambda_deps_py312"
    if deps_cache.exists():
        shutil.rmtree(deps_cache)
    deps_cache.mkdir(parents=True, exist_ok=True)

    subprocess.run(
        [
            "uv",
            "pip",
            "install",
            "--python-version",
            "3.12",
            "--python-platform",
            "x86_64-manylinux_2_28",
            "--target",
            str(deps_cache),
            "-r",
            str(req_file),
        ],
        cwd=str(BACKEND_ROOT),
        check=True,
    )

    report: list[dict[str, object]] = []
    for name, handlers in ARTIFACTS.items():
        art_dir = BUILD_ROOT / name
        if art_dir.exists():
            shutil.rmtree(art_dir)
        shutil.copytree(deps_cache, art_dir)
        for pkg in ("config", "contracts", "functions", "middleware"):
            shutil.copytree(
                SRC_ROOT / pkg,
                art_dir / pkg,
                dirs_exist_ok=True,
                ignore=shutil.ignore_patterns("__pycache__", "*.pyc", ".aws-sam"),
            )

        _smoke_test_artifact(name, art_dir, handlers)
        unpacked_bytes = _dir_size_bytes(art_dir)
        zip_bytes, sha256 = _zip_artifact(art_dir, BUILD_ROOT / f"{name}.zip")
        report.append(
            {
                "artifact": name,
                "path": str(art_dir),
                "zip_path": str(BUILD_ROOT / f"{name}.zip"),
                "unpacked_bytes": unpacked_bytes,
                "zip_bytes": zip_bytes,
                "sha256": sha256,
                "handlers_verified": handlers,
            }
        )

    print(json.dumps(report, indent=2))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
