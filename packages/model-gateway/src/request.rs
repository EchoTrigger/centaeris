//! The caller selects the route, authenticates it and supplies the transport.
//! Gateway inputs borrow prepared content for the lifetime of one attempt.
use centaeris_model_catalog::{ModelApi, ModelProviderKind};
use serde_json::Value;
use std::collections::HashMap;

// Omit Debug on requests, which can contain credentials and private content.
pub struct Request<'a> {
    pub api: ModelApi,
    pub provider_id: &'a str,
    pub provider_kind: ModelProviderKind,
    pub model: &'a str,
    pub api_base: String,
    pub headers: HashMap<String, String>,
    pub timeout_ms: u64,
    pub sse_idle_timeout_ms: u64,
    pub thinking_mode: Option<&'a str>,
    pub authorized_effort: Option<&'a str>,
    pub provider_prompt_cache_key: Option<&'a str>,
    pub provider_prompt_cache_retention: Option<&'a str>,
    pub prompt: Prompt<'a>,
}

pub struct Prompt<'a> {
    pub system_prompt: Option<&'a str>,
    pub messages: Vec<Message<'a>>,
    pub input_images: Vec<Image<'a>>,
    pub tool_definitions: Vec<Tool<'a>>,
    pub tool_choice: ToolChoice<'a>,
    pub max_output_tokens: u32,
}

pub struct Message<'a> {
    pub message_id: &'a str,
    pub role: Role,
    pub content: &'a str,
    pub tool_calls: Vec<InputToolCall<'a>>,
    pub tool_call_id: Option<&'a str>,
    pub reasoning_content: Option<&'a str>,
}

#[derive(Debug, Clone, Copy, PartialEq, Eq)]
pub enum Role {
    System,
    User,
    Assistant,
    Tool,
}

pub struct InputToolCall<'a> {
    pub id: &'a str,
    pub name: &'a str,
    pub args_json: &'a str,
}

impl<'a> From<&'a crate::ToolCall> for InputToolCall<'a> {
    fn from(call: &'a crate::ToolCall) -> Self {
        Self {
            id: &call.id,
            name: &call.name,
            args_json: &call.args_json,
        }
    }
}

pub struct Image<'a> {
    pub message_id: &'a str,
    pub content_type: &'a str,
    pub placeholder: &'a str,
    pub data_base64: &'a str,
}

pub struct Tool<'a> {
    pub name: &'a str,
    pub description: &'a str,
    pub input_schema: &'a Value,
}

#[derive(Debug, Clone, Copy, PartialEq, Eq)]
pub enum ToolChoice<'a> {
    None,
    Auto,
    Required,
    Specific { name: &'a str },
}
