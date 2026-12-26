//! Continuation formats shared by input budgeting and provider encoding.
use serde_json::Value;

pub fn is_minimax_provider(provider_id: &str) -> bool {
    matches!(provider_id, "minimax.default" | "minimax-cn.default")
}

/// Only the thinking text in saved MiniMax blocks counts towards replayed
/// reasoning. The other blocks are already included in the prompt.
pub fn replayed_text_bytes(provider_id: &str, raw: &str) -> Result<usize, String> {
    if !is_minimax_provider(provider_id) {
        return Ok(raw.len());
    }
    parse_minimax_content_blocks(raw)?
        .iter()
        .filter(|block| block.get("type").and_then(Value::as_str) == Some("thinking"))
        .try_fold(0usize, |bytes, block| {
            block
                .get("thinking")
                .and_then(Value::as_str)
                .map(|text| bytes.saturating_add(text.len()))
                .ok_or_else(|| "anthropic response field thinking is not a string".to_string())
        })
}

pub fn parse_minimax_content_blocks(raw: &str) -> Result<Vec<Value>, String> {
    let blocks = serde_json::from_str::<Vec<Value>>(raw)
        .map_err(|_| "MiniMax continuation requires saved content blocks".to_string())?;
    if blocks.is_empty()
        || blocks.iter().any(|block| {
            !matches!(
                block.get("type").and_then(Value::as_str),
                Some("thinking" | "text" | "tool_use")
            )
        })
    {
        return Err("MiniMax continuation has invalid content blocks".to_string());
    }
    Ok(blocks)
}
