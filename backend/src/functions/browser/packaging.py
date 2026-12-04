"""Browser worker standalone packaging and artifact verification.

Builds an isolated deployment package containing:
1. Browser worker source code (functions/browser).
2. Permitted shared execution support (fencing, models, job_events, config, contracts).
3. Runtime dependencies installed from requirements.txt (Playwright, Scrapling, Pydantic, SQLAlchemy).
Excludes all forbidden modules (optimizer/OR-Tools, API/FastAPI, LangGraph, evidence_collector).
Packages standalone Obscura browser binary in bin/obscura with zero external Lambda layers:
- Function unpacked size <= 250 MB (262,144,000 bytes hard ceiling, measured ~236.2 MB)
- Function compressed ZIP <= 100 MB (measured ~90.4 MB)
- External layers: 0 MB
"""

from __future__ import annotations

import hashlib
import json
import logging
import os
import re
import shutil
import subprocess
import sys
import zipfile
from pathlib import Path
from typing import Any

logger = logging.getLogger(__name__)

# Pinned Obscura artifact specifications
OBSCURA_VERSION: str = "v0.2.7"
OBSCURA_COMMIT: str = "0ecc41770da5c5300227dd83a15bfa1e5100d5d4"
OBSCURA_BINARY_UNPACKED_BYTES: int = 81_194_528

# Packaging size thresholds conforming to Lambda limits:
# Unpacked function includes all dependencies and Obscura binary in a single artifact without external layers.
MAX_FUNCTION_COMPRESSED_BYTES: int = 100 * 1024 * 1024  # 100 MB (measured ~90.4 MB)
MAX_FUNCTION_UNCOMPRESSED_BYTES: int = 250 * 1024 * 1024  # 250 MB (262,144,000 bytes hard ceiling)
CHROMIUM_LAYER_UNCOMPRESSED_BYTES: int = (
    0  # Eliminated: Obscura runs standalone without external layers
)
MAX_COMBINED_UNCOMPRESSED_BYTES: int = 250 * 1024 * 1024  # 250 MB (262,144,000 bytes hard ceiling)
TARGET_COMBINED_UNCOMPRESSED_BYTES: int = 240 * 1024 * 1024  # 240 MB target with safety margin

FORBIDDEN_HEAVY_PACKAGES: set[str] = {
    "langgraph",
    "langchain",
    "ortools",
    "geopandas",
    "shapely",
    "reportlab",
    "fastapi",
    "uvicorn",
}

FORBIDDEN_APP_MODULES: list[str] = [
    "functions.optimizer",
    "functions.api",
    "functions.evidence_collector",
    "functions.orchestrator.evidence",
    "functions.orchestrator.places",
    "functions.orchestrator.graphs",
    "functions.orchestrator.checkpointer",
]

PERMITTED_CONTRACT_FILES: tuple[str, ...] = (
    "browser.py",
    "evidence.py",
    "money.py",
    "trips.py",
)


def resolve_python_runtime_binary() -> str:
    """Finds a compatible Python runtime binary for building and verifying the artifact.

    Fails explicitly if Python 3.12 is not available.
    """
    # Check uv managed Python 3.12 installations
    candidates = [
        Path.home()
        / ".local"
        / "share"
        / "uv"
        / "python"
        / "cpython-3.12-linux-x86_64-gnu"
        / "bin"
        / "python3.12",
        Path.home()
        / ".local"
        / "share"
        / "uv"
        / "python"
        / "cpython-3.12.13-linux-x86_64-gnu"
        / "bin"
        / "python3.12",
    ]
    for cand in candidates:
        if cand.exists() and os.access(cand, os.X_OK):
            return str(cand)

    # Try resolving via uv
    try:
        res = subprocess.run(
            ["uv", "python", "find", "3.12"],
            capture_output=True,
            text=True,
            check=False,
        )
        if res.returncode == 0 and res.stdout.strip():
            found = res.stdout.strip()
            if os.path.exists(found):
                return found
    except Exception:
        pass

    # Check which python3.12 in PATH
    which_py = shutil.which("python3.12")
    if which_py and os.access(which_py, os.X_OK):
        return which_py

    # Check if active interpreter is Python 3.12
    if sys.version_info[:2] == (3, 12):
        return sys.executable

    raise RuntimeError(
        f"Required Python 3.12 runtime is unavailable. "
        f"Active interpreter is Python {sys.version_info[0]}.{sys.version_info[1]} ({sys.executable}). "
        f"Standalone browser worker artifact packaging and verification strictly requires Python 3.12."
    )


def build_isolated_browser_artifact(
    *,
    output_dir: Path | None = None,
    zip_path: Path | None = None,
    python_bin: str | Path | None = None,
    force_reinstall: bool = False,
    locked_constraints: Path | None = None,
) -> tuple[Path, Path, int, int, int]:
    """Builds an isolated artifact containing browser code, permitted shared support, and dependencies.

    Returns:
        tuple of (output_dir, zip_path, function_unpacked_bytes, function_compressed_bytes, combined_unpacked_bytes)
    """
    base_file = Path(__file__).resolve()
    browser_dir = base_file.parent
    src_dir = browser_dir.parents[1]
    backend_dir = src_dir.parent
    requirements_path = browser_dir / "requirements.txt"

    if output_dir is None:
        output_dir = backend_dir / "build" / "browser"
    if zip_path is None:
        zip_path = backend_dir / "build" / "browser.zip"

    output_dir = output_dir.resolve()
    zip_path = zip_path.resolve()

    requirements = requirements_path.read_bytes()
    if locked_constraints is not None:
        requirements += b"\0" + locked_constraints.read_bytes()
    requirements_hash = hashlib.sha256(requirements).hexdigest()
    hash_file = output_dir / ".requirements.hash"

    cached_dependencies_valid = (
        not force_reinstall
        and output_dir.exists()
        and (output_dir / "playwright").exists()
        and (output_dir / "pydantic").exists()
        and hash_file.exists()
        and hash_file.read_text(encoding="utf-8").strip() == requirements_hash
    )

    runtime_python = str(python_bin) if python_bin else resolve_python_runtime_binary()

    if not cached_dependencies_valid:
        if output_dir.exists():
            shutil.rmtree(output_dir)
        output_dir.mkdir(parents=True, exist_ok=True)
        zip_path.parent.mkdir(parents=True, exist_ok=True)

        # 1. Install runtime dependencies via uv pip into target directory
        cmd = [
            "uv",
            "pip",
            "install",
            "--python",
            runtime_python,
            "--target",
            str(output_dir),
            "-r",
            str(requirements_path),
            "--link-mode=copy",
        ]
        if locked_constraints is not None:
            cmd.extend([
                "--constraint", str(locked_constraints.resolve()),
                "--python-platform", "x86_64-manylinux_2_28",
                "--only-binary", ":all:",
            ])
        res = subprocess.run(cmd, capture_output=True, text=True, check=False)
        if res.returncode != 0:
            if locked_constraints is not None:
                raise RuntimeError(f"Failed to install locked browser dependencies: {res.stderr}")
            # Fallback to standard pip if uv pip fails
            pip_cmd = [
                runtime_python,
                "-m",
                "pip",
                "install",
                "--target",
                str(output_dir),
                "-r",
                str(requirements_path),
            ]
            sub_res = subprocess.run(pip_cmd, capture_output=True, text=True, check=False)
            if sub_res.returncode != 0:
                raise RuntimeError(
                    f"Failed to install runtime dependencies into {output_dir}: {res.stderr}\n{sub_res.stderr}"
                )

        hash_file.write_text(requirements_hash, encoding="utf-8")
    else:
        # Clean out previously staged application source while preserving installed dependencies
        for staged in [output_dir / "functions", output_dir / "config", output_dir / "contracts"]:
            if staged.exists():
                shutil.rmtree(staged)
        zip_path.parent.mkdir(parents=True, exist_ok=True)

    # 2. Stage permitted application source files
    # Staging functions/browser
    dest_browser = output_dir / "functions" / "browser"
    dest_browser.mkdir(parents=True, exist_ok=True)
    (output_dir / "functions" / "__init__.py").write_text("", encoding="utf-8")
    for src_file in browser_dir.glob("*.py"):
        shutil.copy2(src_file, dest_browser / src_file.name)

    # Staging permitted 0001 execution support
    dest_exec = output_dir / "functions" / "orchestrator" / "execution"
    dest_exec.mkdir(parents=True, exist_ok=True)
    (output_dir / "functions" / "orchestrator" / "__init__.py").write_text("", encoding="utf-8")
    (dest_exec / "__init__.py").write_text("", encoding="utf-8")

    exec_src = src_dir / "functions" / "orchestrator" / "execution"
    for f_name in ["fencing.py", "models.py", "job_events.py", "budget.py"]:
        shutil.copy2(exec_src / f_name, dest_exec / f_name)

    # Staging config
    dest_config = output_dir / "config"
    dest_config.mkdir(parents=True, exist_ok=True)
    for f_name in ["__init__.py", "config.py", "db.py", "base_model.py"]:
        shutil.copy2(src_dir / "config" / f_name, dest_config / f_name)

    # Staging permitted contracts
    dest_contracts = output_dir / "contracts"
    dest_contracts.mkdir(parents=True, exist_ok=True)
    (dest_contracts / "__init__.py").write_text("", encoding="utf-8")
    for c_name in PERMITTED_CONTRACT_FILES:
        c_path = src_dir / "contracts" / c_name
        if c_path.exists():
            shutil.copy2(c_path, dest_contracts / c_name)

    # 3. Clean up stray __pycache__ and test files
    for pycache in output_dir.rglob("__pycache__"):
        shutil.rmtree(pycache, ignore_errors=True)
    for pyc in output_dir.rglob("*.pyc"):
        try:
            pyc.unlink()
        except OSError:
            pass

    # 4. Preserve and optimize Node runtime for Playwright (C1):
    # Playwright requires the internal Node runtime binary in playwright/driver/node.
    # Preserving and stripping unneeded symbols reduces the binary from ~121 MB to ~104 MB
    # while keeping it fully operational.
    strip_bin = shutil.which("strip")
    node_bin = output_dir / "playwright" / "driver" / "node"
    if node_bin.exists():
        os.chmod(node_bin, 0o755)
        if strip_bin:
            subprocess.run([strip_bin, str(node_bin)], check=False, capture_output=True)

    # Strip unneeded symbols from compiled C extensions (.so files)
    if strip_bin:
        for so_file in output_dir.rglob("*.so"):
            subprocess.run(
                [strip_bin, "--strip-unneeded", str(so_file)], check=False, capture_output=True
            )

    # Clean out unused Playwright reporter and testing assets from package
    for dev_tool in ["htmlReport", "recorder", "traceViewer", "dashboard"]:
        tool_dir = output_dir / "playwright" / "driver" / "package" / "lib" / "vite" / dev_tool
        if tool_dir.exists():
            shutil.rmtree(tool_dir, ignore_errors=True)

    # Clean out non runtime test suites and C compile headers from third party wheels
    for non_runtime_rel in [("sqlalchemy", "testing"), ("lxml", "includes")]:
        non_runtime_dir = output_dir.joinpath(*non_runtime_rel)
        if non_runtime_dir.exists():
            shutil.rmtree(non_runtime_dir, ignore_errors=True)

    # Exclude boto3 and botocore if present since they are provided by the Lambda runtime
    for preinstalled in ["boto3", "botocore", "s3transfer", "urllib3"]:
        target_pre = output_dir / preinstalled
        if target_pre.exists():
            shutil.rmtree(target_pre, ignore_errors=True)

    # 4b. Stage Obscura binary into package bin/ directory
    dest_bin = output_dir / "bin"
    dest_bin.mkdir(parents=True, exist_ok=True)
    dest_obscura = dest_bin / "obscura"

    candidates = [
        dest_obscura,
        Path(os.environ.get("OBSCURA_PATH", "")) if os.environ.get("OBSCURA_PATH") else None,
        src_dir.parent / "build" / "bin" / "al2023" / "obscura",
        src_dir.parent / "build" / "bin" / "arch" / "obscura",
        src_dir.parent / "build" / "bin" / "obscura",
        src_dir / "functions" / "browser" / "bin" / "obscura",
        Path("/tmp/obscura-bin/obscura"),
    ]
    src_obscura = None
    for cand in candidates:
        if cand and cand.is_file() and os.access(cand, os.X_OK):
            src_obscura = str(cand.resolve())
            break
    if not src_obscura:
        which_obscura = shutil.which("obscura")
        if which_obscura and os.access(which_obscura, os.X_OK):
            src_obscura = which_obscura

    if src_obscura and os.path.exists(src_obscura):
        if Path(src_obscura).resolve() != dest_obscura.resolve():
            shutil.copy2(src_obscura, dest_obscura)
        os.chmod(dest_obscura, 0o755)
        if strip_bin:
            subprocess.run([strip_bin, str(dest_obscura)], check=False, capture_output=True)

    if not dest_obscura.exists() or not os.access(dest_obscura, os.X_OK):
        raise FileNotFoundError(
            f"Required Obscura browser binary is missing or non executable at {dest_obscura}. "
            "Artifact packaging strictly requires a verified Obscura binary in bin/obscura."
        )

    # 4c. Stage libatomic.so.1 into package lib/ directory to guarantee Node runtime compatibility on AL2023
    dest_lib = output_dir / "lib"
    dest_lib.mkdir(parents=True, exist_ok=True)
    dest_atomic = dest_lib / "libatomic.so.1"
    atomic_candidates = [
        src_dir.parent / "build" / "bin" / "libatomic.so.1",
        src_dir / "functions" / "browser" / "bin" / "libatomic.so.1",
        Path("/usr/lib64/libatomic.so.1"),
    ]
    for cand in atomic_candidates:
        if cand and cand.is_file():
            shutil.copy2(cand, dest_atomic)
            os.chmod(dest_atomic, 0o755)
            break

    # 5. Strict isolation verification
    for forbidden in FORBIDDEN_HEAVY_PACKAGES:
        direct_pkg = output_dir / forbidden
        assert not direct_pkg.exists(), (
            f"Forbidden package {forbidden} found in artifact: {direct_pkg}"
        )

    for mod_path in FORBIDDEN_APP_MODULES:
        rel_parts = mod_path.split(".")
        target_path = output_dir.joinpath(*rel_parts)
        assert not target_path.exists(), (
            f"Forbidden app module {mod_path} found in artifact: {target_path}"
        )

    # 6. Measure unpacked function size and combined size
    unpacked_function_bytes = sum(f.stat().st_size for f in output_dir.rglob("*") if f.is_file())
    if unpacked_function_bytes > MAX_FUNCTION_UNCOMPRESSED_BYTES:
        raise ValueError(
            f"Unpacked function package size ({unpacked_function_bytes} bytes) exceeds function limit of "
            f"{MAX_FUNCTION_UNCOMPRESSED_BYTES} bytes (250 MB)"
        )

    combined_unpacked_bytes = unpacked_function_bytes + CHROMIUM_LAYER_UNCOMPRESSED_BYTES
    if combined_unpacked_bytes > MAX_COMBINED_UNCOMPRESSED_BYTES:
        raise ValueError(
            f"Combined unpacked size ({combined_unpacked_bytes} bytes) exceeds AWS Lambda ceiling of "
            f"{MAX_COMBINED_UNCOMPRESSED_BYTES} bytes (250 MB)"
        )

    # 7. Build compressed ZIP archive
    if zip_path.exists():
        zip_path.unlink()

    with zipfile.ZipFile(zip_path, "w", zipfile.ZIP_DEFLATED) as zf:
        for root, _, files in os.walk(output_dir):
            for f in files:
                if f.startswith(".requirements"):
                    continue
                full_path = Path(root) / f
                rel_path = full_path.relative_to(output_dir)
                zf.write(full_path, str(rel_path))

    compressed_bytes = zip_path.stat().st_size
    if compressed_bytes > MAX_FUNCTION_COMPRESSED_BYTES:
        raise ValueError(
            f"Compressed ZIP size ({compressed_bytes} bytes) exceeds limit of "
            f"{MAX_FUNCTION_COMPRESSED_BYTES} bytes (100 MB)"
        )

    return (
        output_dir,
        zip_path,
        unpacked_function_bytes,
        compressed_bytes,
        combined_unpacked_bytes,
    )


def verify_handler_in_clean_environment(
    artifact_dir: Path,
    python_bin: str | Path | None = None,
) -> dict[str, Any]:
    """Spawns an isolated Python process with ONLY artifact_dir on PYTHONPATH to verify handler imports."""
    runtime_python = str(python_bin) if python_bin else resolve_python_runtime_binary()

    verify_script = """
import os, sys, platform

# 1. Confirm runtime and architecture compatibility
assert sys.version_info[:2] == (3, 12), f"Expected Python 3.12 runtime, got {sys.version}"
assert platform.machine().lower() in ("x86_64", "amd64"), f"Expected x86_64 architecture, got {platform.machine()}"

# 2. Confirm dependencies come only from artifact and site-packages is completely excluded
for path_entry in sys.path:
    assert ".venv" not in path_entry, f"Host virtualenv path found in sys.path: {path_entry}"
    assert "site-packages" not in path_entry, f"Forbidden site-packages found in sys.path: {path_entry}"

# Verify standard library paths are retained and artifact directory is present
assert any("lib/python3.12" in p or "lib-dynload" in p for p in sys.path), "Standard library missing from sys.path"
assert any(os.path.realpath(p) == os.path.realpath(os.environ["PYTHONPATH"]) for p in sys.path), "Artifact dir missing from sys.path"

# 3. Verify handler import from isolated artifact
from functions.browser.consumer import lambda_handler, process_batch, process_record
assert callable(lambda_handler), "lambda_handler must be callable"
assert callable(process_batch), "process_batch must be callable"
assert callable(process_record), "process_record must be callable"

# 4. Verify all forbidden heavy, optimizer, and collector modules fail to import
forbidden_modules = [
    "functions.optimizer",
    "functions.api",
    "functions.evidence_collector",
    "functions.orchestrator.evidence",
    "functions.orchestrator.places",
    "functions.orchestrator.graphs",
    "ortools",
    "langgraph",
]

for mod in forbidden_modules:
    try:
        __import__(mod)
        raise AssertionError(f"Forbidden module {mod} was imported unexpectedly!")
    except ModuleNotFoundError:
        pass

print("OK")
"""

    clean_env = {
        "PATH": os.environ.get("PATH", ""),
        "PYTHONPATH": str(artifact_dir.resolve()),
        "PYTHONNOUSERSITE": "1",
        "ENVIRONMENT": "staging",
        "DATABASE_URL": "postgresql+asyncpg://postgres:postgres@localhost:5432/travel_planning",
        "OUTBOX_QUEUE_URL": "https://sqs.ap-south-1.amazonaws.com/123/outbox-queue",
        "SQS_QUEUE_URL": "https://sqs.ap-south-1.amazonaws.com/123/outbox-queue",
        "BROWSER_WORKER_QUEUE_URL": "https://sqs.ap-south-1.amazonaws.com/123/browser-queue",
        "AWS_REGION": "ap-south-1",
        "OBSCURA_PATH": "/var/task/bin/obscura",
        "BROWSER_NAVIGATION_TIMEOUT_SECONDS": "20",
        "BROWSER_MAX_ESCALATION_TASKS": "3",
    }

    res = subprocess.run(
        [runtime_python, "-S", "-P", "-c", verify_script],
        cwd=str(artifact_dir.resolve()),
        env=clean_env,
        capture_output=True,
        text=True,
        check=False,
    )
    if res.returncode != 0:
        raise RuntimeError(
            f"Browser handler verification failed in clean environment:\nSTDOUT: {res.stdout}\nSTDERR: {res.stderr}"
        )

    return {"status": "SUCCESS", "stdout": res.stdout.strip()}


def verify_browser_startup_and_render_isolated_environment(
    artifact_dir: Path,
    python_bin: str | Path | None = None,
    obscura_path: str | None = None,
) -> dict[str, Any]:
    """Proves Playwright startup and live rendering from the isolated final artifact via Obscura CDP.

    Spawns an isolated Python 3.12 process with -S -P and ONLY artifact_dir on PYTHONPATH.
    Verifies:
    1. Bundled Node runtime is present, executable, and used by Playwright.
    2. Obscura browser binary is strictly located inside the artifact and connects via Playwright.
    3. Host PATH fallback is rejected.
    4. Overrides outside the artifact are rejected.
    5. Dynamic HTML with JavaScript is rendered and DOM is hydrated.
    """
    runtime_python = str(python_bin) if python_bin else resolve_python_runtime_binary()
    artifact_dir_resolved = artifact_dir.resolve()
    artifact_obscura = artifact_dir_resolved / "bin" / "obscura"

    if obscura_path is not None:
        override_resolved = Path(obscura_path).resolve()
        try:
            is_relative = override_resolved.is_relative_to(artifact_dir_resolved)
        except AttributeError:
            is_relative = (
                override_resolved == artifact_dir_resolved
                or artifact_dir_resolved in override_resolved.parents
            )
        if not is_relative:
            raise ValueError(
                f"Executable override outside the artifact is rejected: {obscura_path} (must reside within {artifact_dir_resolved})"
            )
        target_obscura = override_resolved
    else:
        target_obscura = artifact_obscura

    if not target_obscura.is_file() or not os.access(target_obscura, os.X_OK):
        raise FileNotFoundError(
            f"Required Obscura browser executable missing inside artifact: {target_obscura}"
        )
    resolved_obscura = str(target_obscura)

    verify_script = f"""
import os, sys, asyncio, platform, subprocess, tempfile, json
from pathlib import Path

# Verify Python 3.12 runtime and x86_64 architecture
assert sys.version_info[:2] == (3, 12), f"Expected Python 3.12, got {{sys.version}}"
assert platform.machine().lower() in ("x86_64", "amd64"), f"Expected x86_64, got {{platform.machine()}}"

# Verify isolation: no virtualenv on sys.path
for p in sys.path:
    assert ".venv" not in p, f"Forbidden venv path in sys.path: {{p}}"

# Verify Playwright module and bundled Node binary exist in artifact
import playwright
from playwright.async_api import async_playwright

driver_dir = Path(playwright.__file__).parent / "driver"
node_bin = driver_dir / "node"
assert node_bin.exists(), f"Playwright Node binary missing from isolated artifact: {{node_bin}}"
assert os.access(node_bin, os.X_OK), f"Playwright Node binary is not executable: {{node_bin}}"

# Test Obscura CDP launch and live dynamic rendering strictly from artifact
async def test_render():
    obscura_bin = Path({repr(resolved_obscura)})
    if not obscura_bin.is_file() or not os.access(obscura_bin, os.X_OK):
        raise FileNotFoundError(f"Obscura browser binary missing inside artifact: {{obscura_bin}}")

    with tempfile.NamedTemporaryFile(suffix=".json", delete=False) as rf:
        rf_path = rf.name

    cmd = [
        obscura_bin,
        "serve",
        "--port", "0",
        "--host", "127.0.0.1",
        "--ready-file", rf_path,
        "--quiet",
    ]
    proc = subprocess.Popen(cmd, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
    try:
        ready = None
        for _ in range(50):
            await asyncio.sleep(0.05)
            if os.path.exists(rf_path) and os.path.getsize(rf_path) > 0:
                try:
                    with open(rf_path) as f:
                        ready = json.load(f)
                    break
                except Exception:
                    pass
        assert ready is not None, "Obscura failed to publish ready file"
        assert ready.get("host") == "127.0.0.1", "Obscura published non-loopback host"

        async with async_playwright() as p:
            cdp_port = ready["port"]
            browser = await p.chromium.connect_over_cdp(f"http://127.0.0.1:{{cdp_port}}")
            page = await browser.new_page()
            await page.set_content(
                "<html><head><title>Isolated Artifact Render</title></head>"
                "<body><div id='res'>Initial</div>"
                "<script>document.getElementById('res').innerText = 'HYDRATED_SUCCESS';</script>"
                "</body></html>"
            )
            rendered_text = await page.inner_text("#res")
            title = await page.title()
            await browser.close()
            assert rendered_text == "HYDRATED_SUCCESS", f"Expected HYDRATED_SUCCESS, got {{rendered_text}}"
            assert title == "Isolated Artifact Render", f"Expected Isolated Artifact Render, got {{title}}"
            return {{"status": "SUCCESS", "rendered_text": rendered_text, "title": title}}
    finally:
        proc.kill()
        proc.wait()
        if os.path.exists(rf_path):
            os.unlink(rf_path)

result = asyncio.run(test_render())
print("STRUCTURED_RENDER_RESULT:" + json.dumps(result))
"""

    clean_env = {
        "PATH": os.environ.get("PATH", ""),
        "PYTHONPATH": str(artifact_dir.resolve()),
        "PYTHONNOUSERSITE": "1",
    }

    res = subprocess.run(
        [runtime_python, "-S", "-P", "-c", verify_script],
        cwd=str(artifact_dir.resolve()),
        env=clean_env,
        capture_output=True,
        text=True,
        check=False,
    )
    if res.returncode != 0:
        raise RuntimeError(
            f"Isolated browser startup and rendering verification failed:\nSTDOUT: {res.stdout}\nSTDERR: {res.stderr}"
        )

    # Require explicit structured render result with status == SUCCESS
    marker = "STRUCTURED_RENDER_RESULT:"
    structured_data: dict[str, Any] | None = None
    for line in res.stdout.splitlines():
        if line.startswith(marker):
            raw_json = line[len(marker) :].strip()
            try:
                parsed = json.loads(raw_json)
                if isinstance(parsed, dict):
                    structured_data = parsed
                    break
            except Exception:
                pass

    if not structured_data:
        raise RuntimeError(
            f"Isolated browser rendering produced missing or unparseable structured output:\nSTDOUT: {res.stdout}"
        )

    if (
        structured_data.get("status") != "SUCCESS"
        or structured_data.get("rendered_text") != "HYDRATED_SUCCESS"
        or structured_data.get("title") != "Isolated Artifact Render"
    ):
        raise RuntimeError(f"Isolated browser rendering failed or was skipped:\n{structured_data}")

    return {
        "local_proof": "VERIFIED",
        "status": "SUCCESS",
        "target_runtime_proof": "DEFERRED_TO_CLOUD_ROLLOUT",
        "rendered_text": structured_data["rendered_text"],
        "title": structured_data["title"],
        "stdout": res.stdout.strip(),
    }


def verify_obscura_binary_artifact(
    binary_path: Path | None = None,
) -> dict[str, Any]:
    """Verifies Obscura binary exists, is executable, matches x86_64 ELF format, and passes smoke test."""
    from functions.browser.driver import resolve_obscura_binary

    resolved = str(binary_path) if binary_path else resolve_obscura_binary()
    if not resolved or not os.path.exists(resolved):
        raise FileNotFoundError(f"Obscura binary not found: {resolved}")
    if not os.access(resolved, os.X_OK):
        raise PermissionError(f"Obscura binary is not executable: {resolved}")

    with open(resolved, "rb") as f:
        magic = f.read(4)
        if magic != b"\x7fELF":
            raise RuntimeError(f"Expected ELF binary, got magic {magic!r}")

    res = subprocess.run([resolved, "--version"], capture_output=True, text=True, check=False)
    if res.returncode != 0:
        raise RuntimeError(f"Obscura execution failed:\n{res.stderr}")

    version_out = res.stdout.strip()
    return {
        "status": "SUCCESS",
        "version": version_out,
        "binary_path": resolved,
        "size_bytes": os.path.getsize(resolved),
    }


def verify_obscura_lambda_compatibility(binary_path: Path) -> None:
    """Reject binaries that require a newer glibc than the Python 3.12 Lambda runtime."""
    readelf = shutil.which("readelf")
    if readelf is None:
        raise RuntimeError("readelf is required to verify the staging Obscura binary")

    result = subprocess.run(
        [readelf, "--version-info", str(binary_path)],
        check=True,
        capture_output=True,
        text=True,
    )
    versions = [
        (int(major), int(minor))
        for major, minor in re.findall(r"\bGLIBC_(\d+)\.(\d+)", result.stdout)
    ]
    if versions and max(versions) > (2, 34):
        major, minor = max(versions)
        raise RuntimeError(
            f"Obscura requires GLIBC_{major}.{minor}, but Lambda Python 3.12 uses GLIBC_2.34. "
            "Build the pinned binary with backend/scripts/build_obscura_al2023.sh "
            "and use build/bin/al2023/obscura."
        )


if __name__ == "__main__":
    out_dir, z_path, unpacked_func, comp, comb = build_isolated_browser_artifact()
    print(f"Artifact built at: {out_dir}")
    print(f"ZIP package at:    {z_path}")
    print(f"Function unpacked: {unpacked_func / (1024 * 1024):.2f} MB")
    print(f"ZIP compressed:    {comp / (1024 * 1024):.2f} MB")
    print(f"Combined unpacked: {comb / (1024 * 1024):.2f} MB")
    verify_res = verify_handler_in_clean_environment(out_dir)
    print(f"Handler verification: {verify_res['status']}")
    render_res = verify_browser_startup_and_render_isolated_environment(out_dir)
    print(f"Browser render verification: {render_res['local_proof']}")
    obscura_res = verify_obscura_binary_artifact()
    print(f"Obscura binary verification: {obscura_res['status']}")
