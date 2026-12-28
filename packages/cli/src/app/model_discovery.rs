use super::*;
use centaeris_cli_runtime::{DiscoveredModel, ModelAdditions, ModelDiscovery};
use model_picker::{Row, Stage};

#[derive(Debug, PartialEq, Eq)]
enum Choice {
    Saved,
    Available,
    Selected,
}

#[derive(Debug, PartialEq, Eq)]
struct Entry {
    model: DiscoveredModel,
    choice: Choice,
}

#[derive(Debug, PartialEq, Eq)]
struct Edit {
    model: DiscoveredModel,
    input: String,
}

#[derive(Debug, PartialEq, Eq)]
pub(super) struct Picker {
    provider_id: String,
    route_revision: String,
    entries: Vec<Entry>,
    pub selected: usize,
    edit: Option<Edit>,
}

pub(super) fn fetch(app: &mut App, provider: &str) -> Result<(), String> {
    let response = app
        .runtime
        .as_mut()
        .ok_or("Runtime is not connected")?
        .request_async(
            "agent_runtime_model_discover",
            json!({"request":{"providerId":provider}}),
        )?;
    app.pending_model_request = Some(PendingModelRequest::Fetching { response });
    app.session.message = None;
    Ok(())
}

pub(super) fn error_message(code: &str) -> &'static str {
    match code {
        "model_discovery_unauthorized" => "Check this provider's API key.",
        "model_discovery_unsupported" => "This provider does not offer a model list.",
        "model_discovery_invalid_provider" => "Check this provider's settings.",
        "model_discovery_invalid_response" => "The provider returned an invalid model list.",
        _ => "Could not fetch models. Try again.",
    }
}

pub(super) fn open(app: &mut App, result: Value) -> Result<(), String> {
    let response: ModelDiscovery =
        serde_json::from_value(result).map_err(|_| "Invalid model list")?;
    let provider = selected_model_provider(app).ok_or("Model picker is closed")?;
    if provider.provider_id != response.provider_id || !provider.configured {
        return Err("Provider changed. Fetch models again.".into());
    }
    if response.models.is_empty() {
        show_message(app, "No models returned.");
        return Ok(());
    }
    let saved: HashSet<_> = response.configured_models.into_iter().collect();
    let entries = response
        .models
        .into_iter()
        .map(|model| {
            let choice = if saved.contains(&model.model) {
                Choice::Saved
            } else {
                Choice::Available
            };
            Entry { model, choice }
        })
        .collect::<Vec<_>>();
    let selected = entries
        .iter()
        .position(|entry| entry.choice == Choice::Available)
        .unwrap_or(0);
    let panel = app.model_panel.as_mut().expect("open picker");
    panel.stage = Stage::Discovery(Box::new(Picker {
        provider_id: response.provider_id,
        route_revision: response.route_revision,
        entries,
        selected,
        edit: None,
    }));
    panel.query.clear();
    app.session.message = None;
    Ok(())
}

impl Picker {
    pub fn rows(&self, query: &str) -> Vec<Row> {
        let query = query.to_lowercase();
        let mut rows = Vec::new();
        if self.edit.is_none() {
            let count = self
                .entries
                .iter()
                .filter(|entry| entry.choice == Choice::Selected)
                .count();
            rows.push(Row {
                index: self.entries.len(),
                label: format!("Save ({count})"),
                description: String::new(),
            });
        }
        for (index, entry) in self.entries.iter().enumerate() {
            if self.edit.is_some() && self.selected != index {
                continue;
            }
            let model = &entry.model;
            if !query.is_empty()
                && !model.model.to_lowercase().contains(&query)
                && !model.display_name.to_lowercase().contains(&query)
            {
                continue;
            }
            let mark = match entry.choice {
                Choice::Saved => "[saved]",
                Choice::Selected => "[x]",
                Choice::Available => "[ ]",
            };
            rows.push(Row {
                index,
                label: format!("{mark} {}", model.display_name),
                description: model.model.clone(),
            });
        }
        if self.edit.is_none() && rows.len() == 1 {
            rows.clear();
        }
        rows
    }

    pub fn prompt(&self) -> Option<String> {
        let edit = self.edit.as_ref()?;
        let limit = if edit.model.context_tokens.is_none() {
            "Context"
        } else {
            "Max output"
        };
        Some(format!("{limit} tokens: {}▏", edit.input))
    }

    pub fn edit(&mut self, ch: Option<char>) -> bool {
        let Some(edit) = &mut self.edit else {
            return false;
        };
        match ch {
            Some(ch) => edit.input.push(ch),
            None => {
                edit.input.pop();
            }
        }
        true
    }

    pub fn cancel_edit(&mut self) -> bool {
        self.edit.take().is_some()
    }

    fn toggle(&mut self) -> Result<(), String> {
        let entry = &mut self.entries[self.selected];
        if let Some(edit) = &mut self.edit {
            let tokens = centaeris_core::model::parse_model_token_quantity(&edit.input)?;
            if tokens == 0 {
                return Err("Enter a positive token limit".into());
            }
            let model = &mut edit.model;
            if model.context_tokens.is_none() {
                if model
                    .max_output_tokens
                    .is_some_and(|output| output >= tokens)
                {
                    return Err("Context must exceed the output limit".into());
                }
                model.context_tokens = Some(tokens);
                if model.max_output_tokens.is_none() {
                    edit.input.clear();
                    return Ok(());
                }
            } else {
                if model
                    .context_tokens
                    .is_some_and(|context| tokens >= context)
                {
                    return Err("Output must be below the context limit".into());
                }
                model.max_output_tokens = Some(tokens);
            }
            entry.model = self.edit.take().expect("editing").model;
        }
        match entry.choice {
            Choice::Saved => return Err("Already saved".into()),
            Choice::Selected => entry.choice = Choice::Available,
            Choice::Available
                if entry.model.context_tokens.is_none()
                    || entry.model.max_output_tokens.is_none() =>
            {
                self.edit = Some(Edit {
                    model: entry.model.clone(),
                    input: String::new(),
                });
            }
            Choice::Available => entry.choice = Choice::Selected,
        }
        Ok(())
    }
}

pub(super) fn activate(app: &mut App) -> Result<(), String> {
    let panel = app.model_panel.as_mut().ok_or("Model picker is closed")?;
    let Stage::Discovery(picker) = &mut panel.stage else {
        return Ok(());
    };
    app.session.message = None;
    if picker.selected < picker.entries.len() {
        return picker.toggle();
    }
    let models = picker
        .entries
        .iter()
        .filter(|entry| entry.choice == Choice::Selected)
        .map(|entry| entry.model.clone())
        .collect::<Vec<_>>();
    if models.is_empty() {
        return Err("Select models to save".into());
    }
    let mutation = ModelMutation::Additions {
        provider_id: picker.provider_id.clone(),
        models: models.iter().map(|model| model.model.clone()).collect(),
    };
    let additions = ModelAdditions {
        provider_id: picker.provider_id.clone(),
        route_revision: picker.route_revision.clone(),
        models,
    };
    let response = app
        .runtime
        .as_mut()
        .ok_or("Runtime is not connected")?
        .request_async(
            "agent_runtime_config_set",
            json!({"request":{"modelAdditions":additions}}),
        )?;
    app.pending_model_request = Some(PendingModelRequest::Setting { response, mutation });
    Ok(())
}

pub(super) fn confirm(
    app: &mut App,
    config: &Value,
    provider_id: &str,
    models: &[String],
) -> Result<(), String> {
    open_model_panel(app, config)?;
    let index = app
        .model_catalog
        .iter()
        .position(|provider| provider.provider_id == provider_id)
        .ok_or("Provider no longer available")?;
    select_model_provider(app, index);
    let saved: HashSet<_> = app.model_catalog[index]
        .models
        .iter()
        .map(|model| &model.model)
        .collect();
    if !models.iter().all(|model| saved.contains(model)) {
        return Err("Could not confirm all selected models".into());
    }
    show_message(app, "Selected models saved");
    Ok(())
}
