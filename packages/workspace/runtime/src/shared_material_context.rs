use centaeris_core::runtime::RunUserMessageContext;
use serde::{Deserialize, Deserializer, Serialize};
use sha2::{Digest, Sha256};

use crate::contract::AgentRunStart;

const MAX_SOURCES: usize = 16;
const MAX_SOURCE_NAME_CHARS: usize = 255;
const GUIDANCE: &str = "已有原文足以回答所问时，直接在证据支持的范围内作答并给出处。只有尚未解决的问题会改变答案时，才继续查证。";

#[derive(Debug, Clone, Serialize, Deserialize)]
#[serde(rename_all = "camelCase", deny_unknown_fields)]
struct SharedMaterialSource {
    source_id: String,
    name: String,
}

#[derive(Debug, Clone, Deserialize)]
#[serde(rename_all = "camelCase", deny_unknown_fields)]
pub(crate) struct SharedMaterialContext {
    sources: Vec<SharedMaterialSource>,
}

pub(crate) fn deserialize_shared_material_context<'de, D>(
    deserializer: D,
) -> Result<Option<SharedMaterialContext>, D::Error>
where
    D: Deserializer<'de>,
{
    let context = SharedMaterialContext::deserialize(deserializer)?;
    let valid_source = |source: &SharedMaterialSource| {
        source.source_id.strip_prefix("src_").is_some_and(|id| {
            id.len() == 32
                && id
                    .bytes()
                    .all(|byte| matches!(byte, b'0'..=b'9' | b'a'..=b'f'))
        }) && !source.name.is_empty()
            && source.name.chars().count() <= MAX_SOURCE_NAME_CHARS
    };
    if context.sources.is_empty()
        || context.sources.len() > MAX_SOURCES
        || !context.sources.iter().all(valid_source)
        || !context
            .sources
            .windows(2)
            .all(|pair| pair[0].source_id < pair[1].source_id)
    {
        return Err(serde::de::Error::custom(
            "shared material context sources are invalid",
        ));
    }
    Ok(Some(context))
}

impl SharedMaterialContext {
    pub(crate) fn digest(&self) -> String {
        // The API hashes the compact UTF-8 JSON source array in the same field order.
        let encoded =
            serde_json::to_vec(&self.sources).expect("shared sources contain only strings");
        format!("sha256:{:x}", Sha256::digest(encoded))
    }

    pub(crate) fn for_run(&self, start: &AgentRunStart) -> RunUserMessageContext {
        let names: Vec<&str> = self
            .sources
            .iter()
            .map(|source| source.name.as_str())
            .collect();
        let names = serde_json::to_string(&names).expect("shared source names are strings");
        RunUserMessageContext::new(
            start.authorization.session_id.clone(),
            start.agent_run_id.clone(),
            start.turn_id.clone(),
            format!(
                "本条消息选中的共享资料来源，以下 JSON 字符串为名称数据：\n{names}\n\n{GUIDANCE}"
            ),
        )
    }
}
