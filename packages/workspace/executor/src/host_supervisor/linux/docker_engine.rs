//! Host-owned read-only Docker queries. Reuse the transport, never attestation data.
use super::{probe::ProbeBudget, MAX_RESPONSE};
use reqwest::{redirect::Policy, Client, StatusCode};
use serde_json::Value;
use std::time::{Duration, Instant};
use tokio::runtime::{Builder, Runtime};

const TIMEOUT: Duration = Duration::from_secs(5);

pub(super) struct Engine {
    client: Client,
    runtime: Runtime,
}

impl Engine {
    pub(super) fn new(socket: &str) -> Result<Self, String> {
        let runtime = Builder::new_multi_thread()
            .worker_threads(1)
            .enable_all()
            .build()
            .map_err(|_| "host_docker_unavailable")?;
        let client = Client::builder()
            .unix_socket(socket.to_owned())
            .no_proxy()
            .redirect(Policy::none())
            .build()
            .map_err(|_| "host_docker_unavailable")?;
        Ok(Self { client, runtime })
    }

    pub(super) fn inspect(
        &self,
        id: &str,
        budget: Option<&ProbeBudget<'_>>,
    ) -> Result<Value, String> {
        self.get(&format!("containers/{id}/json"), budget)
    }

    pub(super) fn info(&self, budget: &ProbeBudget<'_>) -> Result<Value, String> {
        self.get("info", Some(budget))
    }

    pub(super) fn volume(
        &self,
        name: &str,
        budget: Option<&ProbeBudget<'_>>,
    ) -> Result<Value, String> {
        self.get(&format!("volumes/{name}"), budget)
    }

    fn get(&self, path: &str, budget: Option<&ProbeBudget<'_>>) -> Result<Value, String> {
        let deadline = Instant::now() + TIMEOUT;
        self.runtime.block_on(async {
            let mut query = std::pin::pin!(self.request(path));
            loop {
                let remaining = deadline
                    .checked_duration_since(Instant::now())
                    .ok_or("host_command_timeout")?;
                let wait = match budget {
                    Some(budget) => remaining
                        .min(budget.remaining()?)
                        .min(Duration::from_millis(5)),
                    None => remaining,
                };
                if let Ok(result) = tokio::time::timeout(wait, &mut query).await {
                    if let Some(budget) = budget {
                        budget.check()?;
                    }
                    if Instant::now() >= deadline {
                        return Err("host_command_timeout".into());
                    }
                    return result;
                }
            }
        })
    }

    async fn request(&self, path: &str) -> Result<Value, String> {
        // API 1.45 is the first with VolumeOptions.Subpath for workspace mounts.
        let mut response = self
            .client
            .get(format!("http://localhost/v1.45/{path}"))
            .send()
            .await
            .map_err(|_| "host_command_failed")?;
        if response.status() != StatusCode::OK
            || response
                .content_length()
                .is_some_and(|size| size > MAX_RESPONSE as u64)
        {
            return Err("host_command_failed".into());
        }
        let mut bytes = Vec::new();
        while let Some(chunk) = response.chunk().await.map_err(|_| "host_command_failed")? {
            if chunk.len() > MAX_RESPONSE - bytes.len() {
                return Err("host_command_failed".into());
            }
            bytes.extend_from_slice(&chunk);
        }
        serde_json::from_slice(&bytes).map_err(|_| "host_command_response_invalid".into())
    }
}
