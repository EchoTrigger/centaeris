pub mod system;

/// Escape plain text before inserting it into an XML prompt element.
pub fn xml_escape(value: &str) -> String {
    let mut escaped = String::with_capacity(value.len());
    for character in value.chars() {
        match character {
            '&' => escaped.push_str("&amp;"),
            '<' => escaped.push_str("&lt;"),
            '>' => escaped.push_str("&gt;"),
            '"' => escaped.push_str("&quot;"),
            '\'' => escaped.push_str("&apos;"),
            _ => escaped.push(character),
        }
    }
    escaped
}

pub(crate) mod compaction;

pub use compaction::{
    run_one_turn_model_compaction, run_one_turn_model_compaction_and_pre_hook,
    run_one_turn_model_compaction_async, run_one_turn_model_compaction_async_and_pre_hook,
    AsyncModelCompactionSummaryCandidateProducer, ModelCompactionSummaryCandidateProducer,
    ModelCompactionSummaryCandidateRequest, ModelCompactionSummaryFuture, PromptCompactionCommit,
    PromptCompactionConfig, PromptCompactionDecisionBoundaryV1, PromptCompactionDecisionPressureV1,
    PromptCompactionDecisionV1, PromptCompactionError, PromptCompactionOutcome,
    PromptCompactionPlanV1, PromptCompactionPreCompactHookDecision, PromptCompactionScopeV1,
    PromptCompactionStats,
};
