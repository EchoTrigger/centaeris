use super::*;

fn candidates() -> Value {
    let candidate = |model: &str, display_name: &str, limits: bool| {
        json!({
            "model":model, "displayName":display_name, "contextTokens":limits.then_some(64000),
            "maxOutputTokens":limits.then_some(4096), "thinkingMode":"low",
            "thinkingModes":["low","high"], "supportsVision":true
        })
    };
    json!({
        "providerId":"test","routeRevision":"r1","configuredModels":["model-a"],
        "models":[candidate("model-a","Alpha",true),candidate("Org/Chat:v2","Beta 2",true),
                  candidate("manual","Manual",false)]
    })
}

fn press(app: &mut App, key: KeyCode) {
    handle_key(KeyEvent::new(key, KeyModifiers::NONE), app);
}

fn click(app: &mut App, index: u16) {
    draw_for_mouse(app, 90, 24);
    let area = app.model_list_area.unwrap();
    send_mouse(
        app,
        MouseEventKind::Down(MouseButton::Left),
        area.x,
        area.y + index,
    );
}

fn screen(app: &mut App) -> String {
    let view = build_transcript_view(app, 90);
    let mut terminal = Terminal::new(ratatui::backend::TestBackend::new(90, 24)).unwrap();
    terminal.draw(|frame| render(frame, app, &view)).unwrap();
    test_buffer_text(terminal.backend().buffer())
}

fn picker() -> App {
    let path = PathBuf::from("D:/workspace");
    let mut app = test_app("unsent draft", path.clone(), path);
    let config = model_picker_config();
    apply_model_display(&mut app, &config);
    open_model_panel(&mut app, &config).unwrap();
    app
}

#[test]
fn model_discovery_fetch_toggle_fill_limits_and_save_retains_the_active_model() {
    for mouse in [false, true] {
        let mut app = picker();
        let (tx, rx) = mpsc::channel();
        let settings = std::sync::Mutex::new(model_picker_config());
        app.runtime = Some(RuntimeClient::from_test_request_handler(move |frame| {
            tx.send(frame.clone()).unwrap();
            let mut settings = settings.lock().unwrap();
            match frame["method"].as_str().unwrap() {
                "agent_runtime_model_discover" => candidates(),
                "agent_runtime_config_set" => {
                    for item in frame["params"]["request"]["modelAdditions"]["models"]
                        .as_array()
                        .unwrap()
                    {
                        settings["modelProviders"][0]["models"].as_array_mut().unwrap().push(json!({
                            "model":item["model"], "displayName":item["displayName"],
                            "modelThinkingMode":item["thinkingMode"],"modelThinkingModes":item["thinkingModes"],
                            "preferredThinkingMode":null
                        }));
                    }
                    settings.clone()
                }
                "agent_runtime_config_get" => settings.clone(),
                method => panic!("unexpected method {method}"),
            }
        }));
        assert!(screen(&mut app).contains("Fetch models"));
        if mouse {
            click(&mut app, 3);
        } else {
            press(&mut app, KeyCode::Up);
            press(&mut app, KeyCode::Enter);
        }
        finish_model_requests(&mut app);
        assert_eq!(
            rx.try_recv().unwrap(),
            json!({"method":"agent_runtime_model_discover","params":{"request":{"providerId":"test"}}})
        );
        assert!(screen(&mut app).contains("[saved] Alpha"));
        if mouse {
            click(&mut app, 1);
            click(&mut app, 2);
            click(&mut app, 3);
        } else {
            press(&mut app, KeyCode::Enter);
            press(&mut app, KeyCode::Down);
            press(&mut app, KeyCode::Enter);
        }
        assert!(screen(&mut app).contains("Context tokens"));
        for ch in "32k".chars() {
            press(&mut app, KeyCode::Char(ch));
        }
        press(&mut app, KeyCode::Enter);
        assert!(screen(&mut app).contains("Max output tokens"));
        for ch in "32k".chars() {
            press(&mut app, KeyCode::Char(ch));
        }
        press(&mut app, KeyCode::Enter);
        assert!(screen(&mut app).contains("below the context limit"));
        for _ in 0..3 {
            press(&mut app, KeyCode::Backspace);
        }
        for ch in "4k".chars() {
            press(&mut app, KeyCode::Char(ch));
        }
        press(&mut app, KeyCode::Enter);
        assert!(screen(&mut app).contains("Save (2)"));
        assert!(rx.try_recv().is_err());
        if mouse {
            click(&mut app, 0);
        } else {
            press(&mut app, KeyCode::Down);
            press(&mut app, KeyCode::Enter);
        }
        finish_model_requests(&mut app);
        let list = candidates();
        let mut manual = list["models"][2].clone();
        manual["contextTokens"] = json!(32768);
        manual["maxOutputTokens"] = json!(4096);
        assert_eq!(
            rx.try_recv().unwrap(),
            json!({
                "method":"agent_runtime_config_set",
                "params":{"request":{"modelAdditions":{"providerId":"test", "routeRevision":"r1",
                    "models":[list["models"][1],manual]}}}
            })
        );
        assert_eq!(rx.try_recv().unwrap()["method"], "agent_runtime_config_get");
        assert!(rx.try_recv().is_err());
        assert_eq!(app.model_display.as_deref(), Some("model-a"));
        assert_eq!(app.model_effort.as_deref(), Some("high"));
        assert_eq!(app.session.input, "unsent draft");
        assert!(screen(&mut app).contains("Selected models saved"));
        assert_eq!(
            model_picker::resolve_choice(&app, "Org/Chat:v2 high").unwrap(),
            ("test".into(), "Org/Chat:v2".into(), Some("high".into()))
        );
    }
}

#[test]
fn model_discovery_escape_empty_and_failure_never_write_or_replace_the_draft() {
    let mut app = picker();
    let writes = attach_model_runtime(&mut app, model_picker_config());
    let (tx, rx) = mpsc::channel();
    app.pending_model_request = Some(PendingModelRequest::Fetching {
        response: RuntimeResponse::from_response_receiver(rx),
    });
    assert!(screen(&mut app).contains("Esc cancel"));
    press(&mut app, KeyCode::Esc);
    assert!(tx.send(Ok(candidates())).is_err());
    assert!(app.pending_model_request.is_none());
    let (tx, rx) = mpsc::channel();
    app.pending_model_request = Some(PendingModelRequest::Fetching {
        response: RuntimeResponse::from_response_receiver(rx),
    });
    drop(tx);
    finish_model_requests(&mut app);
    assert!(screen(&mut app).contains("Could not fetch models"));
    let mut empty = candidates();
    empty["models"] = json!([]);
    model_discovery::open(&mut app, empty).unwrap();
    assert!(screen(&mut app).contains("No models returned"));
    model_discovery::open(&mut app, candidates()).unwrap();
    click(&mut app, 0);
    assert!(screen(&mut app).contains("Select models to save"));
    press(&mut app, KeyCode::Char('u'));
    press(&mut app, KeyCode::Enter);
    assert!(screen(&mut app).contains("Context tokens"));
    press(&mut app, KeyCode::Esc);
    assert!(screen(&mut app).contains("Save (0)"));
    press(&mut app, KeyCode::Backspace);
    click(&mut app, 2);
    assert!(screen(&mut app).contains("Save (1)"));
    press(&mut app, KeyCode::Char('z'));
    assert!(screen(&mut app).contains("No matching options"));
    press(&mut app, KeyCode::Enter);
    assert!(app.pending_model_request.is_none());
    press(&mut app, KeyCode::Esc);
    assert_eq!(
        app.model_panel.as_ref().unwrap().stage,
        model_picker::Stage::Models
    );
    assert!(writes.lock().unwrap().is_empty());
    assert_eq!(app.model_display.as_deref(), Some("model-a"));
    assert_eq!(app.session.input, "unsent draft");
}
