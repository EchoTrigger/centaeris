use super::*;
use crate::tool::list_tool_contracts_with_dynamic;
use std::collections::HashSet;

use crate::tool::AGENT_CONTROL_TOOL_NAMES;
const WORKSPACE_CODING_TOOL_NAMES: &[&str] = &["read", "bash", "edit", "write"];

pub(super) fn build_generate_tool_projection(
    _session: &SessionStateSnapshot,
    dynamic_registry: &DynamicToolRegistry,
    allowed_tools: Option<&[String]>,
    host_file_read: Option<&ToolContract>,
) -> Result<(Vec<ModelToolDefinition>, String), String> {
    let definitions =
        build_generate_tool_contracts(dynamic_registry, allowed_tools, host_file_read)?
            .into_iter()
            .map(|contract| ModelToolDefinition {
                name: contract.name,
                description: contract.summary,
                input_schema: contract.input_schema,
            })
            .collect();
    Ok((definitions, String::new()))
}

pub(super) fn build_generate_tool_contracts(
    dynamic_registry: &DynamicToolRegistry,
    allowed_tools: Option<&[String]>,
    host_file_read: Option<&ToolContract>,
) -> Result<Vec<ToolContract>, String> {
    let mut all_contracts = list_tool_contracts_with_dynamic(dynamic_registry);
    if let Some(read) = host_file_read {
        if let Some(contract) = all_contracts
            .iter_mut()
            .find(|contract| contract.name == "read")
        {
            *contract = read.clone();
        }
    }
    let mut names = match allowed_tools {
        Some(allowed) => {
            let mut names = Vec::with_capacity(allowed.len());
            let mut seen = HashSet::with_capacity(allowed.len());
            for name in allowed {
                if AGENT_CONTROL_TOOL_NAMES.contains(&name.as_str()) {
                    return Err(format!("tool is not delegatable: {name}"));
                }
                if !seen.insert(name.as_str()) {
                    return Err(format!("allowed tools contains duplicate tool: {name}"));
                }
                if !all_contracts.iter().any(|contract| contract.name == *name) {
                    return Err(format!("allowed tools contains unknown tool: {name}"));
                }
                names.push(name.clone());
            }
            names
        }
        None => WORKSPACE_CODING_TOOL_NAMES
            .iter()
            .copied()
            .chain(AGENT_CONTROL_TOOL_NAMES.iter().copied())
            .map(str::to_string)
            .collect::<Vec<_>>(),
    };
    if allowed_tools.is_none() {
        names.extend(
            dynamic_registry
                .list_contracts()
                .into_iter()
                .map(|contract| contract.name),
        );
    }
    let contracts = all_contracts
        .into_iter()
        .filter(|contract| names.contains(&contract.name))
        .collect::<Vec<_>>();
    if contracts.len() > 64 {
        return Err(format!(
            "model tool projection exceeds contract limit: {}",
            contracts.len()
        ));
    }
    Ok(contracts)
}

#[cfg(test)]
mod tests {
    use super::*;
    use crate::tool::{DynamicToolContract, ToolTurnBehavior};

    #[test]
    fn model_and_execution_use_the_same_host_file_read_contract() {
        struct UnusedImageResolver;
        impl crate::model::prepared_prompt::ModelInputImageResolverPort for UnusedImageResolver {
            fn resolve(&self, _: &str, _: &str) -> Result<Vec<u8>, String> {
                unreachable!("projection does not fetch image bytes")
            }
        }
        let layer = ToolLayer::new()
            .with_host_file_reads(Some(("read_material", Arc::new(UnusedImageResolver))));
        let path_only = ToolLayer::new()
            .with_host_file_reads(None)
            .tool_contract("read")
            .unwrap();
        assert!(path_only.input_schema["properties"]
            .get("input_ref")
            .is_none());
        assert_eq!(
            path_only.input_schema["required"],
            serde_json::json!(["path"])
        );
        let projected = build_generate_tool_contracts(
            &DynamicToolRegistry::empty(),
            None,
            layer.host_file_read_contract(),
        )
        .unwrap()
        .into_iter()
        .find(|contract| contract.name == "read")
        .unwrap();
        assert_eq!(projected, layer.tool_contract("read").unwrap());
        assert_ne!(
            projected.contract_digest().unwrap(),
            ToolLayer::new()
                .tool_contract("read")
                .unwrap()
                .contract_digest()
                .unwrap()
        );
        assert!(projected.summary.contains("read_material"));
        assert!(projected.input_schema["properties"]
            .get("input_refs")
            .is_none());
    }

    #[test]
    fn default_projection_uses_runtime_catalog_and_dynamic_tools() {
        let registry = DynamicToolRegistry::from_contracts(vec![DynamicToolContract {
            name: "weather_lookup".to_string(),
            category: "weather.read".to_string(),
            summary: "Look up weather.".to_string(),
            input_schema: serde_json::json!({"type": "object"}),
            provider_id: "example.weather".to_string(),
            scopes: vec![],
            concurrency_safe: true,
            turn_behavior: ToolTurnBehavior::ContinueTurn,
        }])
        .expect("dynamic registry");
        let (definitions, guidance) = build_generate_tool_projection(
            &SessionStateSnapshot::new("chat-tools".to_string(), 0),
            &registry,
            None,
            None,
        )
        .expect("tool projection");

        assert_eq!(
            definitions
                .iter()
                .map(|definition| definition.name.as_str())
                .collect::<Vec<_>>(),
            vec![
                "read",
                "bash",
                "edit",
                "write",
                "spawn_agent",
                "followup_task",
                "wait_agent",
                "interrupt_agent",
                "list_agents",
                "update_plan",
                "weather_lookup"
            ]
        );
        assert!(guidance.is_empty());
    }

    #[test]
    fn root_projection_exposes_agent_lifecycle() {
        let registry = DynamicToolRegistry::empty();
        let session = SessionStateSnapshot::new("chat-task-output".to_string(), 0);
        let (definitions, _) = build_generate_tool_projection(&session, &registry, None, None)
            .expect("root projection");
        for name in AGENT_CONTROL_TOOL_NAMES {
            assert!(definitions
                .iter()
                .any(|definition| definition.name == *name));
        }
    }

    #[test]
    fn explicit_empty_host_policy_exposes_no_tools() {
        let registry = DynamicToolRegistry::empty();
        let session = SessionStateSnapshot::new("chat-only".to_string(), 0);
        let (definitions, guidance) =
            build_generate_tool_projection(&session, &registry, Some(&[]), None)
                .expect("an explicitly tool-free host");
        assert!(definitions.is_empty());
        assert!(guidance.is_empty());
    }

    #[test]
    fn child_projection_is_the_exact_allowed_parent_tool_subset() {
        let registry = DynamicToolRegistry::from_contracts(vec![DynamicToolContract {
            name: "weather_lookup".to_string(),
            category: "weather.read".to_string(),
            summary: "Look up weather.".to_string(),
            input_schema: serde_json::json!({"type": "object"}),
            provider_id: "example.weather".to_string(),
            scopes: vec![],
            concurrency_safe: true,
            turn_behavior: ToolTurnBehavior::ContinueTurn,
        }])
        .expect("dynamic registry");
        let session = SessionStateSnapshot::new("chat-child".to_string(), 0);
        let allowed = vec!["read".to_string(), "weather_lookup".to_string()];
        let (definitions, _) =
            build_generate_tool_projection(&session, &registry, Some(allowed.as_slice()), None)
                .expect("child projection");
        assert_eq!(
            definitions
                .iter()
                .map(|definition| definition.name.as_str())
                .collect::<Vec<_>>(),
            vec!["read", "weather_lookup"]
        );

        let error = build_generate_tool_projection(
            &session,
            &registry,
            Some(&["banana".to_string()]),
            None,
        )
        .expect_err("unknown child tool must fail");
        assert!(error.contains("banana"));

        let error = build_generate_tool_projection(
            &session,
            &registry,
            Some(&["spawn_agent".to_string()]),
            None,
        )
        .expect_err("recursive delegation must fail");
        assert!(error.contains("not delegatable"));
    }

    #[test]
    fn root_projection_keeps_the_sixty_four_tool_limit_with_ten_core_tools() {
        let dynamic_contracts = |count: usize| {
            (0..count)
                .map(|index| DynamicToolContract {
                    name: format!("plugin_tool_{index}"),
                    category: "plugin.read".to_string(),
                    summary: format!("Plugin tool {index}."),
                    input_schema: serde_json::json!({"type": "object"}),
                    provider_id: "example.plugin".to_string(),
                    scopes: vec![],
                    concurrency_safe: true,
                    turn_behavior: ToolTurnBehavior::ContinueTurn,
                })
                .collect::<Vec<_>>()
        };
        let session = SessionStateSnapshot::new("chat-tool-limit".to_string(), 0);
        let registry =
            DynamicToolRegistry::from_contracts(dynamic_contracts(54)).expect("54 dynamic tools");
        let (definitions, _) = build_generate_tool_projection(&session, &registry, None, None)
            .expect("ten Core plus 54 dynamic tools");
        assert_eq!(definitions.len(), 64);

        let registry =
            DynamicToolRegistry::from_contracts(dynamic_contracts(55)).expect("55 dynamic tools");
        assert_eq!(
            build_generate_tool_projection(&session, &registry, None, None)
                .expect_err("ten Core plus 55 dynamic tools must exceed the limit"),
            "model tool projection exceeds contract limit: 65"
        );
    }

    #[test]
    fn host_process_projection_exposes_bash_without_claiming_a_sandbox() {
        let registry = DynamicToolRegistry::empty();
        let session = SessionStateSnapshot::new("chat-host-process".to_string(), 0);
        let (definitions, _) = build_generate_tool_projection(&session, &registry, None, None)
            .expect("host process projection");

        assert!(definitions
            .iter()
            .any(|definition| definition.name == "bash"));
        let (explicit, _) =
            build_generate_tool_projection(&session, &registry, Some(&["bash".to_string()]), None)
                .expect("explicit Bash projection on a host process");
        assert_eq!(
            explicit
                .iter()
                .map(|definition| definition.name.as_str())
                .collect::<Vec<_>>(),
            vec!["bash"]
        );
    }
}
