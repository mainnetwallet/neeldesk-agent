import pytest


@pytest.fixture(scope="session")
def web_built():
    from pathlib import Path

    dist = Path(__file__).resolve().parents[2] / "web" / "dist" / "index.html"
    if not dist.exists():
        pytest.skip("the dashboard is not built (cd web && npm ci && npm run build)")
