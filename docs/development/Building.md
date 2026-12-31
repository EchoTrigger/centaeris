# Build from source

For a packaged installation, follow [Self-hosting](../workspace/operations/SelfHosting.md).
The commands below run from a clean source checkout.

Use the versions in [package.json](../../package.json),
[.python-version](../../.python-version), [rust-toolchain.toml](../../rust-toolchain.toml)
and the [CI workflow](../../.github/workflows/ci.yml). The JavaScript projects
use pnpm. Python projects use uv. The installer builds from its own Cargo
manifest. Docker Compose builds images from the repository root.

## Build a component

~~~sh
python3 scripts/products.py build agent-worker
python3 scripts/products.py build web
python3 scripts/products.py build api
python3 scripts/products.py build document-processor
python3 scripts/products.py build installer --release
~~~

The Python targets synchronize locked dependencies. The Agent Worker and
Web targets compile their TypeScript packages. Pass `--dry-run` to inspect
the commands for one target.

## Build images

~~~sh
python3 scripts/products.py build workspace-images
~~~

To build only one image, use `python3 scripts/workspace/build.py api`.
The supported roles are `api`, `web`, `postgres` and `document-processor`.
The helper checks the Git revision, uses the release template for build
inputs and runs Compose serially. The chat worker uses the API image.
Choose deployment secrets and capacity limits before starting any services.

Run the [affected checks](Testing.md) and use the [candidate procedure](ReleaseProcess.md)
for a signed bundle.
