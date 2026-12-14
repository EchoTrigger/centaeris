use crate::postgres_store::PostgresRuntimeStore;
use centaeris_core::runtime::{DurableTurnControlBinding, TurnControl};
use centaeris_core::session::turn_input::DurableTurnInput;
use centaeris_core::tool::inputs::ResolvedInputState;
use std::sync::Arc;
type InputMaterializer = dyn Fn(&str, &[DurableTurnInput]) -> Result<(), String> + Send + Sync;
pub(crate) fn turn_control(
    store: Arc<PostgresRuntimeStore>,
    binding: DurableTurnControlBinding,
    resolved: Arc<ResolvedInputState>,
    materialize: Arc<InputMaterializer>,
) -> Result<TurnControl, String> {
    let load = {
        let store = store.clone();
        let run = binding.agent_run_id.clone();
        let session = binding.session_id.clone();
        let digest = binding.authorization_digest.clone();
        move || {
            store
                .supplement_inputs(&run, &session, &digest)?
                .iter()
                .map(crate::product_inputs::DeclaredInput::to_core)
                .collect::<Result<Vec<_>, _>>()
        }
    };
    // A recovered request can still reference attachments after queue acknowledgement.
    resolved.admit_declared_inputs(&load()?)?;
    TurnControl::new_durable(
        store,
        binding,
        Arc::new(move |turn, items| {
            if items.iter().any(|item| !item.attachments.is_empty()) {
                let grants = load()?;
                let mut requested = std::collections::BTreeMap::new();
                for attachment in items.iter().flat_map(|item| &item.attachments) {
                    let grant = grants
                        .iter()
                        .find(|grant| {
                            grant.input_ref == attachment.input_ref
                                && grant.display_name == attachment.display_name
                                && grant.content_type == attachment.content_type
                        })
                        .ok_or("supplement_attachment_binding_missing")?;
                    requested.insert(&grant.input_ref, grant.clone());
                }
                let declarations = requested.into_values().collect::<Vec<_>>();
                resolved.admit_declared_inputs(&declarations)?;
                crate::postgres_store::run_postgres_blocking(|| {
                    for declaration in &declarations {
                        resolved
                            .resolve_input(&declaration.input_ref)
                            .map_err(|_| "supplement_attachment_unavailable")?;
                    }
                    Ok(())
                })?;
            }
            let inputs = items
                .iter()
                .cloned()
                .map(DurableTurnInput::from)
                .collect::<Vec<_>>();
            materialize(turn, &inputs)
        }),
    )
}
