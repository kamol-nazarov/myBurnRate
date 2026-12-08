# Install BURNRATE Python deps for CI. No provider keys. Repo-local only.
# Dependencies come from the hash-locked exports of uv.lock; the project itself
# is installed with --no-deps so nothing resolves outside the lock.
$ErrorActionPreference = "Stop"

if (-not (Test-Path -LiteralPath "requirements-dev.txt")) {
    Write-Error "requirements-dev.txt is missing; run: uv lock then uv export --frozen --extra dev"
    exit 1
}

$python = (Get-Command python).Source
if (Get-Command uv -ErrorAction SilentlyContinue) {
    # --no-config prevents uv from reading [tool.uv] constraint-dependencies in pyproject.toml,
    # whose unpinned range (opentelemetry-api>=1.44,<1.46) violates --require-hashes.
    uv pip install --system --python $python --no-config --require-hashes -r requirements-dev.txt
    if ($LASTEXITCODE -ne 0) { exit $LASTEXITCODE }

    uv pip install --system --python $python --no-config --no-deps --no-build-isolation -e .
    exit $LASTEXITCODE
}

python -m pip install --require-hashes -r requirements-dev.txt
if ($LASTEXITCODE -ne 0) { exit $LASTEXITCODE }

python -m pip install --no-deps --no-build-isolation -e .
exit $LASTEXITCODE
