from __future__ import annotations

import importlib.util
from dataclasses import replace
from types import ModuleType

import httpx
import pytest
from fastapi import FastAPI, Request
from fastapi.responses import JSONResponse

from tests._helpers.repo_paths import REPO_ROOT
from zof_neutral.errors import ZofNeutralError
from zof_neutral.extensions import (
    ExtensionManifest,
    ExtensionPluginState,
    check_extension_package,
)
from zof_neutral.extensions.assets import ASSET_SCRIPT, ExtensionAssetError
from zof_neutral.server.routes.extension_assets import create_extension_assets_router
from zof_neutral.server.routes.extensions import create_extensions_router

_REPO_ROOT = REPO_ROOT
_EXAMPLE_ROOT = _REPO_ROOT / "examples" / "extensions" / "hello-page"
_PACKAGE_ROOT = _EXAMPLE_ROOT / "src" / "zof_neutral_hello_extension"


def _load_manifest() -> ExtensionManifest:
    spec = importlib.util.spec_from_file_location(
        "zof_neutral_hello_extension.plugin",
        _PACKAGE_ROOT / "plugin.py",
    )
    assert spec and spec.loader
    module = importlib.util.module_from_spec(spec)
    assert isinstance(module, ModuleType)
    spec.loader.exec_module(module)
    return module.get_manifest()


def test_conformance_checks_project_distribution_identity() -> None:
    manifest = replace(_load_manifest(), distribution="wrong-distribution")

    with pytest.raises(ExtensionAssetError, match="does not match pyproject"):
        check_extension_package(
            manifest,
            package_root=_PACKAGE_ROOT,
            project_root=_EXAMPLE_ROOT,
        )


async def test_reference_extension_package_reaches_catalog_and_asset_route() -> None:
    manifest = _load_manifest()
    bundle = check_extension_package(
        manifest,
        package_root=_PACKAGE_ROOT,
        project_root=_EXAMPLE_ROOT,
    )
    assert bundle is not None
    assert b"zof-neutral-extension" in bundle.assets[ASSET_SCRIPT].content

    app = FastAPI()

    @app.exception_handler(ZofNeutralError)
    async def handle_error(_request: Request, exc: ZofNeutralError) -> JSONResponse:
        return JSONResponse(status_code=exc.http_status, content={"error": exc.message})

    state = ExtensionPluginState(manifests=(manifest,))
    app.include_router(
        create_extensions_router(state, bundles={manifest.id: bundle}),
        prefix="/v1",
    )
    app.include_router(
        create_extension_assets_router({manifest.id: bundle}),
        prefix="/v1",
    )

    async with httpx.AsyncClient(
        transport=httpx.ASGITransport(app=app),
        base_url="http://test",
    ) as client:
        catalog = await client.get("/v1/extensions")
        asset_url = catalog.json()["data"][0]["browser"]["script_url"]
        asset = await client.get(asset_url)

    assert catalog.status_code == 200
    assert catalog.json()["data"][0]["primary_navigation"][0]["label"] == "Hello Extension"
    assert asset.status_code == 200
    assert asset.content == bundle.assets[ASSET_SCRIPT].content
