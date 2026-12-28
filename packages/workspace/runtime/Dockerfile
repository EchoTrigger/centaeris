FROM rust:1.95.0-bookworm@sha256:6258907abe69656e41cd992e0b705cdcfabcbbe3db374f92ed2d47121282d4a1 AS build

WORKDIR /src
COPY Cargo.toml Cargo.lock rust-toolchain.toml ./
COPY packages/agent/Cargo.toml packages/agent/Cargo.toml
COPY packages/agent/src/lib.rs packages/agent/src/lib.rs
COPY packages/cli/Cargo.toml packages/cli/Cargo.toml
COPY packages/cli/runtime/Cargo.toml packages/cli/runtime/Cargo.toml
COPY packages/cli/runtime/src/lib.rs packages/cli/runtime/src/lib.rs
COPY packages/core packages/core
COPY packages/model-catalog packages/model-catalog
COPY packages/model-client packages/model-client
COPY packages/model-gateway packages/model-gateway
COPY packages/model-http packages/model-http
COPY packages/mcp packages/mcp
COPY packages/sqlite packages/sqlite
COPY packages/workspace/executor packages/workspace/executor
COPY packages/workspace/runtime packages/workspace/runtime
COPY packages/workspace/api/app_core/contracts packages/workspace/api/app_core/contracts
COPY packages/workspace/api/app_core/native_model_authority.sql packages/workspace/api/app_core/native_model_authority.sql
COPY packages/workspace/api/app_core/model_quota_admission.sql packages/workspace/api/app_core/model_quota_admission.sql
COPY packages/workspace/api/app_core/model_quota_window.sql packages/workspace/api/app_core/model_quota_window.sql
COPY packages/workspace/api/app_core/material_rerank_authority.sql packages/workspace/api/app_core/material_rerank_authority.sql
COPY packages/workspace/api/app_core/model_adapter/material_probe.json packages/workspace/api/app_core/model_adapter/material_probe.json
COPY packages/workspace/api/app_core/model_execution_authority.sql packages/workspace/api/app_core/model_execution_authority.sql
COPY packages/workspace/api/app_core/native_projected_input_authority.sql packages/workspace/api/app_core/native_projected_input_authority.sql
COPY packages/workspace/api/app_core/native_run_execution_authority.sql packages/workspace/api/app_core/native_run_execution_authority.sql
COPY packages/workspace/api/app_core/native_session_workspace_resolution.sql packages/workspace/api/app_core/native_session_workspace_resolution.sql
COPY packages/workspace/api/app_core/native_mcp_dispatch_authority.sql packages/workspace/api/app_core/native_mcp_dispatch_authority.sql
COPY packages/workspace/api/app_core/workspace_snapshot_gc_witness.sql packages/workspace/api/app_core/workspace_snapshot_gc_witness.sql
RUN --mount=type=cache,target=/usr/local/cargo/registry,sharing=locked cargo build --release --locked -p runtime_server

FROM debian:12.11-slim@sha256:b1a741487078b369e78119849663d7f1a5341ef2768798f7b7406c4240f86aef

RUN apt-get update \
    && apt-get install -y --no-install-recommends ca-certificates \
    && rm -rf /var/lib/apt/lists/* \
    && mkdir -p /var/lib/centaeris-runtime

COPY --from=build /src/target/release/runtime_server /usr/local/bin/runtime_server
COPY LICENSE LICENSING.md COPYRIGHT /usr/share/licenses/centaeris-workspace/
COPY packages/model-catalog/centaeris_model_catalog/logos/LICENSE /usr/share/licenses/centaeris-workspace/packages/model-catalog/centaeris_model_catalog/logos/LICENSE
COPY skills/system /opt/centaeris/system-skills
COPY system-skills/inline-visualizations /opt/centaeris/system-skills/inline-visualizations

CMD ["runtime_server"]
