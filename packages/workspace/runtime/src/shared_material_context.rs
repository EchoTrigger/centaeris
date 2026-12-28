use centaeris_core::model::prepared_prompt::{ModelMessageRoleV1, ModelMessageV1};
use centaeris_core::model::prompt::xml_escape;
use centaeris_core::session::stable_session_event_id;
use serde::{Deserialize, Deserializer, Serialize};
use sha2::{Digest, Sha256};

const MAX_SOURCES: usize = 16;
const MAX_SOURCE_NAME_CHARS: usize = 255;
const GUIDANCE: &str =
    "When the available source text is sufficient to answer the question, answer directly within \
     the limits of the evidence and cite your sources. Continue investigating only when an \
     unresolved issue could change the answer.";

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

pub(crate) fn model_message_id(session_id: &str, run_id: &str) -> String {
    stable_session_event_id("workspace-material-message", &[session_id, run_id])
}

impl SharedMaterialContext {
    pub(crate) fn digest(&self) -> String {
        // The API hashes the compact UTF-8 JSON source array in the same field order.
        let encoded =
            serde_json::to_vec(&self.sources).expect("shared sources contain only strings");
        format!("sha256:{:x}", Sha256::digest(encoded))
    }

    pub(crate) fn model_message(&self, session_id: &str, run_id: &str) -> ModelMessageV1 {
        ModelMessageV1 {
            message_id: model_message_id(session_id, run_id),
            role: ModelMessageRoleV1::User,
            content: self.render_model_context(),
            tool_calls: Vec::new(),
            tool_call_id: None,
            reasoning_content: None,
        }
    }

    fn render_model_context(&self) -> String {
        let mut message = String::from(
            "These libraries are available for search. Search only when relevant to the request. \
             Do not describe them as attachments or mention them in greetings.\n<shared_sources>\n",
        );
        for source in &self.sources {
            // Source names may contain characters outside the XML 1.0 character set.
            let name = source.name.replace(
                |c| matches!(c, '\0'..='\u{8}' | '\u{b}' | '\u{c}' | '\u{e}'..='\u{1f}' | '\u{fffe}' | '\u{ffff}'),
                "\u{fffd}",
            );
            message.push_str("  <source>");
            message.push_str(&xml_escape(&name).replace('\r', "&#13;"));
            message.push_str("</source>\n");
        }
        message.push_str("</shared_sources>\n\n");
        message.push_str(GUIDANCE);
        message
    }
}

#[cfg(test)]
mod tests {
    use super::*;

    #[test]
    fn renders_only_escaped_source_names_in_xml_with_unchanged_guidance() {
        let context = SharedMaterialContext {
            sources: vec![
                SharedMaterialSource {
                    source_id: "src_aaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaa".into(),
                    name: "规章制度".into(),
                },
                SharedMaterialSource {
                    source_id: "src_bbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbb".into(),
                    name: "A & B\n</source>\"Q\"'\u{1}\r".into(),
                },
            ],
        };

        assert_eq!(
            context.render_model_context(),
            concat!(
                "These libraries are available for search. Search only when relevant to the request. ",
                "Do not describe them as attachments or mention them in greetings.\n",
                "<shared_sources>\n",
                "  <source>规章制度</source>\n",
                "  <source>A &amp; B\n&lt;/source&gt;&quot;Q&quot;&apos;�&#13;</source>\n",
                "</shared_sources>",
                "\n\nWhen the available source text is sufficient to answer the question, ",
                "answer directly within the limits of the evidence and cite your sources. ",
                "Continue investigating only when an unresolved issue could change the answer.",
            ),
        );
    }
}
