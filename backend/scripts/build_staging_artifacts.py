"""Repeatable staging artifact builder and handler smoke-tester from uv.lock.

Splits locked runtime dependencies per artifact (keeping all versions pinned
to uv.lock), enforces the 250 MB AWS Lambda unpacked size limit, imports every
declared SAM handler in Python 3.12, exercises the API and optimizer with smoke
fixtures, and renders a local page using the packaged Obscura runtime.
"""

from __future__ import annotations

import hashlib
import json
import os
import re
import shutil
import subprocess
import zipfile
from pathlib import Path

BACKEND_ROOT = Path(__file__).resolve().parent.parent
SRC_ROOT = BACKEND_ROOT / "src"
BUILD_ROOT = BACKEND_ROOT / "build"
MAX_UNPACKED_BYTES = 250 * 1024 * 1024  # 262,144,000 bytes (AWS Lambda unpacked limit)

ARTIFACTS: dict[str, list[str]] = {
    "api": ["functions.api.handler:handler"],
    "orchestrator": [
        "functions.orchestrator.execution.consumer:lambda_handler",
        "functions.orchestrator.execution.completion_consumer:lambda_handler",
        "functions.orchestrator.execution.worker_consumer:lambda_handler",
        "functions.orchestrator.execution.scheduled:relay_handler",
        "functions.orchestrator.execution.scheduled:recovery_handler",
        "functions.orchestrator.execution.scheduled:reconciliation_handler",
    ],
    "evidence_collector": ["functions.evidence_collector.consumer:lambda_handler"],
    "browser": ["functions.browser.consumer:lambda_handler"],
    "route_optimizer": ["functions.route_optimizer.consumer:handler"],
}

# Packages excluded per artifact (all remaining locked packages stay pinned to uv.lock)
EXCLUDED_PACKAGES: dict[str, set[str]] = {
    "api": {
        "playwright",
        "patchright",
        "scrapling",
        "curl-cffi",
        "browserforge",
        "apify-fingerprint-datapoints",
        "ipython",
        "jedi",
        "parso",
        "lxml",
        "cssselect",
        "protego",
        "tld",
        "w3lib",
        "markdownify",
        "beautifulsoup4",
        "soupsieve",
        "psycopg",
        "psycopg-binary",
        "psycopg-pool",
        "langgraph-checkpoint-postgres",
        "ortools",
        "pandas",
        "absl-py",
        "protobuf",
        "immutabledict",
    },
    "orchestrator": {
        "playwright",
        "patchright",
        "scrapling",
        "curl-cffi",
        "browserforge",
        "apify-fingerprint-datapoints",
        "ipython",
        "jedi",
        "parso",
        "lxml",
        "cssselect",
        "protego",
        "tld",
        "w3lib",
        "markdownify",
        "beautifulsoup4",
        "soupsieve",
        "psycopg",
        "psycopg-binary",
        "psycopg-pool",
        "langgraph-checkpoint-postgres",
        "ortools",
        "pandas",
        "absl-py",
        "protobuf",
        "immutabledict",
        "fastapi",
        "mangum",
        "uvicorn",
        "uvloop",
        "watchfiles",
        "httptools",
    },
    "evidence_collector": {
        "playwright",
        "patchright",
        "ipython",
        "jedi",
        "parso",
        "psycopg",
        "psycopg-binary",
        "psycopg-pool",
        "langgraph-checkpoint-postgres",
        "ortools",
        "pandas",
        "absl-py",
        "protobuf",
        "immutabledict",
        "fastapi",
        "mangum",
        "uvicorn",
        "uvloop",
        "watchfiles",
        "httptools",
        "langgraph",
        "langchain-core",
        "langchain-protocol",
        "langgraph-checkpoint",
        "langgraph-prebuilt",
        "langgraph-sdk",
        "langsmith",
        "reportlab",
        "pillow",
        "shapely",
        "geoalchemy2",
    },
    "route_optimizer": {
        "playwright",
        "patchright",
        "scrapling",
        "curl-cffi",
        "browserforge",
        "apify-fingerprint-datapoints",
        "ipython",
        "jedi",
        "parso",
        "lxml",
        "cssselect",
        "protego",
        "tld",
        "w3lib",
        "markdownify",
        "beautifulsoup4",
        "soupsieve",
        "psycopg",
        "psycopg-binary",
        "psycopg-pool",
        "langgraph-checkpoint-postgres",
        "pandas",
        "pygments",
        "zstandard",
        "fastapi",
        "mangum",
        "uvicorn",
        "uvloop",
        "watchfiles",
        "httptools",
        "reportlab",
        "pillow",
    },
}


def _dir_size_bytes(path: Path) -> int:
    return sum(p.stat().st_size for p in path.rglob("*") if p.is_file())


def _filter_requirements(lock_req_path: Path, excluded: set[str], out_path: Path) -> None:
    lines: list[str] = []
    for raw in lock_req_path.read_text().splitlines():
        s = raw.strip()
        if not s or s.startswith("#"):
            continue
        pkg_name = re.split(r"[=<>!;\[ ]", s, maxsplit=1)[0].strip().lower().replace("_", "-")
        if pkg_name in excluded:
            continue
        lines.append(s)
    out_path.write_text("\n".join(lines) + "\n")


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
    imports_code = [
        f"m = importlib.import_module('{mod}'); assert callable(getattr(m, '{attr}'))"
        for mod, attr in (spec.split(":", 1) for spec in handlers)
    ]
    extra = ""
    if name == "api":
        extra = """
from functions.api.handler import handler
resp = handler({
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
}, None)
assert resp["statusCode"] == 200, f"Unexpected health response: {resp}"
"""
    elif name == "route_optimizer":
        extra = """
import asyncio
from functions.route_optimizer.fixtures import MockValhallaClient, create_fixed_5x5_request
from functions.route_optimizer.solver import OrToolsRoutingSolver
req = create_fixed_5x5_request()
client = MockValhallaClient()
locs = [s.location for s in req.stops]
mat = asyncio.run(client.sources_to_targets(locs, locs))
solver = OrToolsRoutingSolver()
sol = solver.solve(req, mat.durations_s, mat.distances_m)
assert sol.status.value in ("OPTIMAL", "FEASIBLE")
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
    env.setdefault(
        "DATABASE_URL", "postgresql+asyncpg://postgres:postgres@127.0.0.1:5432/travel_planning"
    )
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


def _build_browser_artifact(
    artifact_dir: Path, zip_path: Path, locked_requirements: Path
) -> tuple[int, int, str]:
    from functions.browser.packaging import (
        build_isolated_browser_artifact,
        verify_browser_startup_and_render_isolated_environment,
        verify_handler_in_clean_environment,
        verify_obscura_lambda_compatibility,
    )

    _, _, unpacked_bytes, zip_bytes, _ = build_isolated_browser_artifact(
        output_dir=artifact_dir,
        zip_path=zip_path,
        force_reinstall=True,
        locked_constraints=locked_requirements,
    )
    verify_obscura_lambda_compatibility(artifact_dir / "bin" / "obscura")
    verify_handler_in_clean_environment(artifact_dir)
    verify_browser_startup_and_render_isolated_environment(artifact_dir)
    with zip_path.open("rb") as artifact:
        digest = hashlib.file_digest(artifact, "sha256").hexdigest()
    return unpacked_bytes, zip_bytes, digest


def main() -> int:
    BUILD_ROOT.mkdir(parents=True, exist_ok=True)
    lock_req = BUILD_ROOT / "requirements.lock.txt"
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
            str(lock_req),
        ],
        cwd=str(BACKEND_ROOT),
        check=True,
    )

    report: list[dict[str, object]] = []
    any_failed = False
    for name, handlers in ARTIFACTS.items():
        art_dir = BUILD_ROOT / name
        zip_path = BUILD_ROOT / f"{name}.zip"
        zip_path.unlink(missing_ok=True)
        unpacked_bytes = zip_bytes = 0
        sha256 = ""
        error_msg: str | None = None

        try:
            if name == "browser":
                unpacked_bytes, zip_bytes, sha256 = _build_browser_artifact(
                    art_dir, zip_path, lock_req
                )
            else:
                if art_dir.exists():
                    shutil.rmtree(art_dir)
                art_dir.mkdir(parents=True, exist_ok=True)

                req_file = BUILD_ROOT / f"requirements.{name}.txt"
                _filter_requirements(lock_req, EXCLUDED_PACKAGES[name], req_file)
                subprocess.run(
                    [
                        "uv",
                        "pip",
                        "install",
                        "--no-deps",
                        "--python-version",
                        "3.12",
                        "--python-platform",
                        "x86_64-manylinux_2_28",
                        "--target",
                        str(art_dir),
                        "-r",
                        str(req_file),
                    ],
                    cwd=str(BACKEND_ROOT),
                    check=True,
                )

                for pkg in ("config", "contracts", "functions", "middleware"):
                    shutil.copytree(
                        SRC_ROOT / pkg,
                        art_dir / pkg,
                        dirs_exist_ok=True,
                        ignore=shutil.ignore_patterns("__pycache__", "*.pyc", ".aws-sam"),
                    )
                unpacked_bytes = _dir_size_bytes(art_dir)
                if unpacked_bytes > MAX_UNPACKED_BYTES:
                    raise RuntimeError(
                        f"Artifact {name} exceeds 250 MB Lambda unpacked limit: "
                        f"{unpacked_bytes} > {MAX_UNPACKED_BYTES}"
                    )
                _smoke_test_artifact(name, art_dir, handlers)
                zip_bytes, sha256 = _zip_artifact(art_dir, zip_path)
        except Exception as exc:
            zip_path.unlink(missing_ok=True)
            unpacked_bytes = _dir_size_bytes(art_dir)
            any_failed = True
            error_msg = str(exc)

        report.append(
            {
                "artifact": name,
                "status": "PASS" if error_msg is None else "FAIL",
                "path": str(art_dir),
                "zip_path": str(BUILD_ROOT / f"{name}.zip") if sha256 else None,
                "unpacked_bytes": unpacked_bytes,
                "zip_bytes": zip_bytes,
                "sha256": sha256 or None,
                "within_250mb_limit": 0 < unpacked_bytes <= MAX_UNPACKED_BYTES,
                "handlers_verified": handlers if error_msg is None else [],
                "error": error_msg,
            }
        )

    print(json.dumps(report, indent=2))
    return 1 if any_failed else 0


if __name__ == "__main__":
    raise SystemExit(main())
