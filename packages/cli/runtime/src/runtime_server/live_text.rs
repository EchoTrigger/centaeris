use crate::atomic_file::{publish_open_temporary, OpenFilePublication};
use serde::{Deserialize, Serialize};
use std::fs::{self, File, OpenOptions};
use std::io::{self, ErrorKind, Write};
use std::path::{Path, PathBuf};
use tempfile::NamedTempFile;

const LIVE_TEXT_SCHEMA: &str = "runtime.live_text.v1";
const STAGE_PREFIX: &str = ".live-text-";
const STAGE_SUFFIX: &str = ".stage";
const MAX_LIVE_TEXT_DIAGNOSTICS: usize = 128;

#[derive(Clone, Debug, PartialEq, Eq)]
pub struct LiveTextJournalKey {
    pub session_id: String,
    pub turn_id: String,
    pub agent_run_id: String,
}

#[derive(Clone, Debug, PartialEq, Eq)]
pub enum LiveTextOperation {
    Revision { text: String },
    Reasoning { text: String },
    Append { text: String },
    Replace { text: String },
}

#[derive(Debug)]
pub struct LiveTextJournal {
    key: LiveTextJournalKey,
    path: PathBuf,
    file: File,
    reasoning: Option<serde_json::Value>,
}

#[derive(Clone, Debug, PartialEq, Eq)]
pub struct RecoveredLiveText {
    pub revision: u64,
    pub key: LiveTextJournalKey,
    pub content: String,
    pub reasoning: Option<serde_json::Value>,
    path: PathBuf,
}

#[derive(Clone, Debug, PartialEq, Eq)]
pub struct LiveTextJournalDiagnostic {
    pub code: &'static str,
    pub path: String,
    pub agent_run_id: Option<String>,
    pub message: String,
}

#[derive(Deserialize, Serialize)]
#[serde(rename_all = "camelCase")]
struct JournalHeader {
    schema: String,
    kind: String,
    session_id: String,
    turn_id: String,
    agent_run_id: String,
}

impl LiveTextJournal {
    pub fn read_snapshot(
        root: &Path,
        agent_run_id: &str,
    ) -> Result<Option<RecoveredLiveText>, String> {
        let id = required_file_identifier(agent_run_id, "agentRunId")?;
        let path = root.join(format!("{id}.live"));
        match fs::read(&path) {
            Ok(bytes) => decode_journal(path, &bytes, true).map(Some),
            Err(error) if error.kind() == ErrorKind::NotFound => Ok(None),
            Err(error) => Err(journal_read_error(&path, error)),
        }
    }

    pub fn create(root: &Path, key: LiveTextJournalKey) -> Result<Self, String> {
        Self::create_staged(root, key, None)
    }

    pub(crate) fn create_seeded(
        root: &Path,
        key: LiveTextJournalKey,
        initial_content: &str,
        revision: u64,
    ) -> Result<Self, String> {
        Self::create_staged(root, key, Some((initial_content, revision)))
    }

    fn create_staged(
        root: &Path,
        key: LiveTextJournalKey,
        seed: Option<(&str, u64)>,
    ) -> Result<Self, String> {
        let key = normalize_key(key)?;
        fs::create_dir_all(root).map_err(|error| {
            format!(
                "create live text journal directory {} failed: {error}",
                root.display()
            )
        })?;
        let path = root.join(format!("{}.live", key.agent_run_id));
        let temporary = stage_journal(root, &key, seed)?;
        let file = publish_journal(temporary, &path, OpenFilePublication::Create)?;
        Ok(Self {
            key,
            path,
            file,
            reasoning: None,
        })
    }

    pub(crate) fn rollover(
        &mut self,
        turn_id: &str,
        initial_content: &str,
        revision: u64,
    ) -> Result<(), String> {
        let key = LiveTextJournalKey {
            turn_id: required_identifier(turn_id, "turnId")?,
            ..self.key.clone()
        };
        let root = self
            .path
            .parent()
            .expect("live text journal is inside its root");
        let temporary = stage_journal(root, &key, Some((initial_content, revision)))?;
        self.file = publish_journal(temporary, &self.path, OpenFilePublication::Replace)?;
        self.key = key;
        self.reasoning = None;
        Ok(())
    }

    pub fn append(&mut self, operations: &[LiveTextOperation]) -> Result<(), String> {
        if operations.is_empty() {
            return Ok(());
        }
        for operation in operations {
            if let LiveTextOperation::Reasoning { text } = operation {
                let next: serde_json::Value =
                    serde_json::from_str(text).map_err(|error| error.to_string())?;
                let suffix = self.reasoning.as_ref().and_then(|previous| {
                    if previous["blockId"] != next["blockId"]
                        || previous["requestId"] != next["requestId"]
                    {
                        return None;
                    }
                    next["text"]
                        .as_str()?
                        .strip_prefix(previous["text"].as_str()?)
                });
                if let Some(suffix) = suffix {
                    if !suffix.is_empty() {
                        write_frame(&mut self.file, b't', suffix)?;
                    }
                } else {
                    write_operation(&mut self.file, operation)?;
                }
                self.reasoning = (!next.is_null()).then_some(next);
            } else {
                write_operation(&mut self.file, operation)?;
            }
        }
        self.file.sync_data().map_err(|error| {
            format!(
                "sync live text journal {} failed: {error}",
                self.path.display()
            )
        })
    }

    pub fn seal(self) -> Result<(), String> {
        let path = self.path.clone();
        drop(self.file);
        fs::remove_file(path.as_path()).map_err(|error| {
            format!(
                "remove sealed live text journal {} failed: {error}",
                path.display()
            )
        })
    }

    #[cfg(test)]
    pub fn recover(root: &Path) -> Result<Vec<RecoveredLiveText>, String> {
        if !root.exists() {
            return Ok(Vec::new());
        }
        let mut recovered = Vec::new();
        for entry in fs::read_dir(root).map_err(|error| {
            format!(
                "read live text journal directory {} failed: {error}",
                root.display()
            )
        })? {
            let entry =
                entry.map_err(|error| format!("read live text journal entry failed: {error}"))?;
            let path = entry.path();
            if is_journal_stage(&path) {
                continue;
            }
            if !path.is_file() {
                return Err(format!(
                    "live text journal entry is not a file: {}",
                    path.display()
                ));
            }
            if path.extension().and_then(|value| value.to_str()) != Some("live") {
                return Err(format!(
                    "live text journal has unsupported file name: {}",
                    path.display()
                ));
            }
            recovered.push(read_journal(path)?);
        }
        recovered.sort_by(|left, right| left.key.agent_run_id.cmp(&right.key.agent_run_id));
        Ok(recovered)
    }

    pub fn recover_isolated(
        root: &Path,
    ) -> Result<(Vec<RecoveredLiveText>, Vec<LiveTextJournalDiagnostic>), String> {
        if !root.exists() {
            return Ok((Vec::new(), Vec::new()));
        }
        let mut recovered = Vec::new();
        let mut diagnostics = Vec::new();
        for entry in fs::read_dir(root).map_err(|error| {
            format!(
                "read live text journal directory {} failed: {error}",
                root.display()
            )
        })? {
            let entry = match entry {
                Ok(entry) => entry,
                Err(error) => {
                    push_journal_diagnostic(
                        &mut diagnostics,
                        "live_text_entry_unreadable",
                        root,
                        None,
                        error.to_string(),
                    );
                    continue;
                }
            };
            let path = entry.path();
            if is_journal_stage(&path) {
                continue;
            }
            let agent_run_id = path
                .file_stem()
                .and_then(|value| value.to_str())
                .map(ToOwned::to_owned);
            let result = if !path.is_file() {
                Err(format!(
                    "live text journal entry is not a file: {}",
                    path.display()
                ))
            } else if path.extension().and_then(|value| value.to_str()) != Some("live") {
                Err(format!(
                    "live text journal has unsupported file name: {}",
                    path.display()
                ))
            } else {
                read_journal(path.clone())
            };
            match result {
                Ok(item) => recovered.push(item),
                Err(error) => push_journal_diagnostic(
                    &mut diagnostics,
                    "live_text_journal_invalid",
                    path.as_path(),
                    agent_run_id,
                    error,
                ),
            }
        }
        recovered.sort_by(|left, right| left.key.agent_run_id.cmp(&right.key.agent_run_id));
        Ok((recovered, diagnostics))
    }
}

fn stage_journal(
    root: &Path,
    key: &LiveTextJournalKey,
    seed: Option<(&str, u64)>,
) -> Result<NamedTempFile, String> {
    let mut temporary = tempfile::Builder::new()
        .prefix(STAGE_PREFIX)
        .suffix(STAGE_SUFFIX)
        .make_in(root, |path| {
            OpenOptions::new().write(true).create_new(true).open(path)
        })
        .map_err(|error| {
            format!(
                "create staging file for live text journal {} failed: {error}",
                key.agent_run_id
            )
        })?;
    write_record(
        temporary.as_file_mut(),
        &JournalHeader {
            schema: LIVE_TEXT_SCHEMA.to_string(),
            kind: "header".to_string(),
            session_id: key.session_id.clone(),
            turn_id: key.turn_id.clone(),
            agent_run_id: key.agent_run_id.clone(),
        },
    )?;
    if let Some((content, revision)) = seed {
        write_frame(temporary.as_file_mut(), b'R', content)?;
        write_frame(temporary.as_file_mut(), b'V', &revision.to_string())?;
    }
    Ok(temporary)
}

fn publish_journal(
    temporary: NamedTempFile,
    path: &Path,
    mode: OpenFilePublication,
) -> Result<File, String> {
    temporary.as_file().sync_all().map_err(|error| {
        format!(
            "sync staged live text journal {} failed: {error}",
            path.display()
        )
    })?;
    publish_open_temporary(temporary, path, mode).map_err(|error| {
        format!(
            "publish live text journal {} failed: {error}",
            path.display()
        )
    })
}

// A stopped process can leave a staging file behind. Only the final .live name is
// committed, and recovery must leave ownership of staging files with their writers.
fn is_journal_stage(path: &Path) -> bool {
    path.file_name()
        .and_then(|name| name.to_str())
        .is_some_and(|name| name.starts_with(STAGE_PREFIX) && name.ends_with(STAGE_SUFFIX))
}

fn push_journal_diagnostic(
    diagnostics: &mut Vec<LiveTextJournalDiagnostic>,
    code: &'static str,
    path: &Path,
    agent_run_id: Option<String>,
    message: String,
) {
    if diagnostics.len() >= MAX_LIVE_TEXT_DIAGNOSTICS {
        return;
    }
    diagnostics.push(LiveTextJournalDiagnostic {
        code,
        path: path.to_string_lossy().chars().take(1024).collect(),
        agent_run_id,
        message: message.chars().take(1024).collect(),
    });
}

impl RecoveredLiveText {
    pub fn seal(self) -> Result<(), String> {
        fs::remove_file(self.path.as_path()).map_err(|error| {
            format!(
                "remove recovered live text journal {} failed: {error}",
                self.path.display()
            )
        })
    }
}

fn write_record<TValue: Serialize>(file: &mut File, value: &TValue) -> Result<(), String> {
    let encoded = serde_json::to_string(value)
        .map_err(|error| format!("serialize live text journal record failed: {error}"))?;
    file.write_all(encoded.as_bytes())
        .and_then(|_| file.write_all(b"\n"))
        .map_err(|error| format!("write live text journal record failed: {error}"))
}

fn write_operation(file: &mut File, operation: &LiveTextOperation) -> Result<(), String> {
    let (kind, text) = match operation {
        LiveTextOperation::Revision { text } => (b'V', text),
        LiveTextOperation::Reasoning { text } => (b'T', text),
        LiveTextOperation::Append { text } => (b'A', text),
        LiveTextOperation::Replace { text } => (b'R', text),
    };
    write_frame(file, kind, text)
}

fn write_frame(file: &mut File, kind: u8, text: &str) -> Result<(), String> {
    let byte_length =
        u32::try_from(text.len()).map_err(|_| "live text operation exceeds 4 GiB".to_string())?;
    file.write_all(&[kind])
        .and_then(|_| file.write_all(byte_length.to_be_bytes().as_slice()))
        .and_then(|_| file.write_all(text.as_bytes()))
        .map_err(|error| format!("write live text journal operation failed: {error}"))
}

fn read_journal(path: PathBuf) -> Result<RecoveredLiveText, String> {
    let bytes = fs::read(&path).map_err(|error| journal_read_error(&path, error))?;
    decode_journal(path, &bytes, false)
}

fn journal_read_error(path: &Path, error: io::Error) -> String {
    format!("read live text journal {} failed: {error}", path.display())
}

fn decode_journal(
    path: PathBuf,
    bytes: &[u8],
    committed_only: bool,
) -> Result<RecoveredLiveText, String> {
    let header_end = bytes
        .iter()
        .position(|byte| *byte == b'\n')
        .ok_or_else(|| {
            format!(
                "live text journal has an incomplete header: {}",
                path.display()
            )
        })?;
    let header_line = std::str::from_utf8(&bytes[..header_end]).map_err(|error| {
        format!(
            "decode live text journal header {} failed: {error}",
            path.display()
        )
    })?;
    let header: JournalHeader = serde_json::from_str(header_line).map_err(|error| {
        format!(
            "decode live text journal header {} failed: {error}",
            path.display()
        )
    })?;
    if header.schema != LIVE_TEXT_SCHEMA || header.kind != "header" {
        return Err(format!(
            "live text journal header is invalid: {}",
            path.display()
        ));
    }
    let key = normalize_key(LiveTextJournalKey {
        session_id: header.session_id,
        turn_id: header.turn_id,
        agent_run_id: header.agent_run_id,
    })?;
    if path.file_stem().and_then(|value| value.to_str()) != Some(key.agent_run_id.as_str()) {
        return Err(format!(
            "live text journal file identity mismatch: {}",
            path.display()
        ));
    }
    let mut content = String::new();
    let mut revision = 0;
    let mut reasoning: Option<serde_json::Value> = None;
    let mut committed = (0, String::new(), None);
    let mut offset = header_end + 1;
    while bytes.len().saturating_sub(offset) >= 5 {
        let kind = bytes[offset];
        let byte_length = u32::from_be_bytes(
            bytes[offset + 1..offset + 5]
                .try_into()
                .expect("live text operation length has four bytes"),
        ) as usize;
        let text_start = offset + 5;
        let Some(text_end) = text_start.checked_add(byte_length) else {
            return Err(format!(
                "live text journal operation length overflows: {}",
                path.display()
            ));
        };
        if text_end > bytes.len() {
            break;
        }
        let text = std::str::from_utf8(&bytes[text_start..text_end]).map_err(|error| {
            format!(
                "decode live text journal operation {} failed: {error}",
                path.display()
            )
        })?;
        match kind {
            b'V' => {
                revision = text
                    .parse::<u64>()
                    .map_err(|error| format!("invalid live revision: {error}"))?;
                if committed_only {
                    committed = (revision, content.clone(), reasoning.clone());
                }
            }
            b't' => {
                let value = reasoning
                    .as_mut()
                    .ok_or_else(|| "reasoning delta without snapshot".to_string())?;
                let previous = value["text"]
                    .as_str()
                    .ok_or_else(|| "reasoning snapshot text is invalid".to_string())?;
                value["text"] = serde_json::Value::String(format!("{previous}{text}"));
            }
            b'T' => {
                let value: serde_json::Value = serde_json::from_str(text)
                    .map_err(|error| format!("invalid reasoning journal: {error}"))?;
                reasoning = (!value.is_null()).then_some(value);
            }
            b'A' => content.push_str(text),
            b'R' => content = text.to_string(),
            _ => {
                return Err(format!(
                    "live text journal has unsupported operation kind: {}",
                    path.display()
                ));
            }
        }
        offset = text_end;
    }
    if committed_only {
        (revision, content, reasoning) = committed;
    }
    Ok(RecoveredLiveText {
        revision,
        key,
        content,
        reasoning,
        path,
    })
}

fn normalize_key(key: LiveTextJournalKey) -> Result<LiveTextJournalKey, String> {
    Ok(LiveTextJournalKey {
        session_id: required_identifier(key.session_id.as_str(), "sessionId")?,
        turn_id: required_identifier(key.turn_id.as_str(), "turnId")?,
        agent_run_id: required_file_identifier(key.agent_run_id.as_str(), "agentRunId")?,
    })
}

fn required_identifier(value: &str, field: &str) -> Result<String, String> {
    let value = value.trim();
    if value.is_empty() {
        return Err(format!("{field} must not be empty"));
    }
    Ok(value.to_string())
}

fn required_file_identifier(value: &str, field: &str) -> Result<String, String> {
    let value = required_identifier(value, field)?;
    if value.contains(['/', '\\', ':']) {
        return Err(format!("{field} contains an unsupported path character"));
    }
    Ok(value)
}

#[cfg(test)]
mod tests {
    use super::*;
    use std::time::{SystemTime, UNIX_EPOCH};

    fn test_root(label: &str) -> PathBuf {
        let nonce = SystemTime::now()
            .duration_since(UNIX_EPOCH)
            .expect("clock")
            .as_nanos();
        std::env::temp_dir().join(format!("centaeris-live-text-{label}-{nonce}"))
    }

    fn key() -> LiveTextJournalKey {
        LiveTextJournalKey {
            session_id: "chat-1".to_string(),
            turn_id: "turn-1".to_string(),
            agent_run_id: "agent-run-1".to_string(),
        }
    }

    #[test]
    fn read_snapshot_distinguishes_absent_corrupt_and_unreadable_journals() {
        let root = tempfile::tempdir().unwrap();
        let path = root.path().join("agent-run-1.live");
        assert!(LiveTextJournal::read_snapshot(root.path(), "agent-run-1")
            .unwrap()
            .is_none());

        fs::create_dir(&path).unwrap();
        assert!(LiveTextJournal::read_snapshot(root.path(), "agent-run-1")
            .unwrap_err()
            .contains("read live text journal"));
        fs::remove_dir(&path).unwrap();

        fs::write(&path, b"incomplete header").unwrap();
        assert!(LiveTextJournal::read_snapshot(root.path(), "agent-run-1")
            .unwrap_err()
            .contains("incomplete header"));
    }

    #[test]
    fn staged_journal_is_hidden_and_first_publication_does_not_clobber() {
        let root = tempfile::tempdir().unwrap();
        let path = root.path().join("agent-run-1.live");
        let stage = stage_journal(root.path(), &key(), None).unwrap();
        assert!(LiveTextJournal::read_snapshot(root.path(), "agent-run-1")
            .unwrap()
            .is_none());
        assert_eq!(
            LiveTextJournal::recover_isolated(root.path()).unwrap(),
            (Vec::new(), Vec::new())
        );

        let file = publish_journal(stage, &path, OpenFilePublication::Create).unwrap();
        let first = LiveTextJournal::read_snapshot(root.path(), "agent-run-1")
            .unwrap()
            .unwrap();
        assert_eq!(first.key, key());
        assert_eq!(first.revision, 0);
        let other_key = LiveTextJournalKey {
            turn_id: "other-turn".to_string(),
            ..key()
        };
        assert!(LiveTextJournal::create(root.path(), other_key).is_err());
        assert_eq!(
            LiveTextJournal::read_snapshot(root.path(), "agent-run-1")
                .unwrap()
                .unwrap(),
            first
        );
        assert_eq!(fs::read_dir(root.path()).unwrap().count(), 1);
        drop(file);
    }

    #[test]
    fn rollover_commits_reopened_prefix_and_keeps_old_reader_valid() {
        use std::io::Read;

        let root = tempfile::tempdir().unwrap();
        let mut journal = LiveTextJournal::create(root.path(), key()).unwrap();
        journal
            .append(&[
                LiveTextOperation::Append {
                    text: "旧🦀".into(),
                },
                LiveTextOperation::Revision { text: "7".into() },
            ])
            .unwrap();
        let path = journal.path.clone();
        let mut old_reader = File::open(&path).unwrap();

        journal.rollover("turn-2", "保留é", 8).unwrap();
        let current = LiveTextJournal::read_snapshot(root.path(), "agent-run-1")
            .unwrap()
            .unwrap();
        assert_eq!(current.key.turn_id, "turn-2");
        assert_eq!(current.revision, 8);
        assert_eq!(current.content, "保留é");
        let mut old_bytes = Vec::new();
        old_reader.read_to_end(&mut old_bytes).unwrap();
        let old = decode_journal(path.clone(), &old_bytes, true).unwrap();
        assert_eq!(old.key.turn_id, "turn-1");
        assert_eq!(old.revision, 7);
        assert_eq!(old.content, "旧🦀");

        journal
            .append(&[
                LiveTextOperation::Append {
                    text: "续写".into(),
                },
                LiveTextOperation::Revision { text: "9".into() },
            ])
            .unwrap();
        let mut sealed_reader = File::open(&path).unwrap();
        journal.seal().unwrap();
        assert!(LiveTextJournal::read_snapshot(root.path(), "agent-run-1")
            .unwrap()
            .is_none());
        let mut sealed_bytes = Vec::new();
        sealed_reader.read_to_end(&mut sealed_bytes).unwrap();
        let sealed = decode_journal(path, &sealed_bytes, false).unwrap();
        assert_eq!(sealed.key.turn_id, "turn-2");
        assert_eq!(sealed.revision, 9);
        assert_eq!(sealed.content, "保留é续写");
    }

    #[test]
    fn interrupted_rollover_recovers_the_committed_journal() {
        const CHILD_ROOT: &str = "CENTAERIS_TEST_INTERRUPTED_LIVE_TEXT_ROOT";
        const CHILD_PHASE: &str = "CENTAERIS_TEST_INTERRUPTED_LIVE_TEXT_PHASE";
        const SIMULATED_CRASH: i32 = 73;

        if let Some(root) = std::env::var_os(CHILD_ROOT) {
            let root = PathBuf::from(root);
            let mut journal = LiveTextJournal::create(&root, key()).unwrap();
            journal
                .append(&[
                    LiveTextOperation::Append { text: "old".into() },
                    LiveTextOperation::Revision { text: "7".into() },
                ])
                .unwrap();
            match std::env::var(CHILD_PHASE).as_deref() {
                Ok("before") => {
                    let replacement = LiveTextJournalKey {
                        turn_id: "turn-2".into(),
                        ..key()
                    };
                    let staged = stage_journal(&root, &replacement, Some(("保留🦀", 8))).unwrap();
                    staged.as_file().sync_all().unwrap();
                    std::process::exit(SIMULATED_CRASH);
                }
                Ok("after") => {
                    journal.rollover("turn-2", "保留🦀", 8).unwrap();
                    std::process::exit(SIMULATED_CRASH);
                }
                phase => panic!("unexpected child rollover phase {phase:?}"),
            }
        }

        let (_, module) = module_path!().split_once("::").unwrap();
        let test = format!("{module}::interrupted_rollover_recovers_the_committed_journal");
        for (phase, turn, revision, text) in [
            ("before", "turn-1", 7, "old"),
            ("after", "turn-2", 8, "保留🦀"),
        ] {
            let root = tempfile::tempdir().unwrap();
            let child = std::process::Command::new(std::env::current_exe().unwrap())
                .args(["--exact", &test, "--nocapture"])
                .env(CHILD_ROOT, root.path())
                .env(CHILD_PHASE, phase)
                .output()
                .unwrap();
            assert_eq!(
                child.status.code(),
                Some(SIMULATED_CRASH),
                "child output: {}{}",
                String::from_utf8_lossy(&child.stdout),
                String::from_utf8_lossy(&child.stderr)
            );
            let (recovered, diagnostics) = LiveTextJournal::recover_isolated(root.path()).unwrap();
            assert!(diagnostics.is_empty());
            let [journal] = recovered.as_slice() else {
                panic!("expected one committed journal in {phase} phase");
            };
            assert_eq!(journal.key.turn_id, turn);
            assert_eq!(journal.revision, revision);
            assert_eq!(journal.content, text);
        }
    }

    #[cfg(windows)]
    #[test]
    fn failed_rollover_keeps_the_original_path_and_writer() {
        let root = tempfile::tempdir().unwrap();
        let mut journal = LiveTextJournal::create(root.path(), key()).unwrap();
        journal
            .append(&[
                LiveTextOperation::Append {
                    text: "original".into(),
                },
                LiveTextOperation::Revision { text: "7".into() },
            ])
            .unwrap();
        let writable = fs::metadata(&journal.path).unwrap().permissions();
        let mut readonly = writable.clone();
        readonly.set_readonly(true);
        fs::set_permissions(&journal.path, readonly).unwrap();

        let failure = journal.rollover("turn-2", "new prefix", 8);
        fs::set_permissions(&journal.path, writable).unwrap();
        assert!(failure.unwrap_err().contains("publish live text journal"));
        assert_eq!(fs::read_dir(root.path()).unwrap().count(), 1);

        journal
            .append(&[
                LiveTextOperation::Append {
                    text: " + tail".into(),
                },
                LiveTextOperation::Revision { text: "8".into() },
            ])
            .unwrap();
        drop(journal);
        let recovered = LiveTextJournal::recover(root.path()).unwrap();
        assert_eq!(recovered[0].key, key());
        assert_eq!(recovered[0].revision, 8);
        assert_eq!(recovered[0].content, "original + tail");
    }

    #[test]
    fn reasoning_snapshots_recover_atomically_and_grow_linearly() {
        let root = test_root("reasoning");
        let mut journal = LiveTextJournal::create(&root, key()).unwrap();
        let mut reasoning: serde_json::Value = serde_json::from_str(include_str!(
            "../../../../core/tests/fixtures/live_reasoning.json"
        ))
        .unwrap();
        for revision in 1..=128 {
            reasoning["text"] = serde_json::Value::String("x".repeat(revision * 1024));
            journal
                .append(&[
                    LiveTextOperation::Reasoning {
                        text: reasoning.to_string(),
                    },
                    LiveTextOperation::Replace {
                        text: format!("answer {revision}"),
                    },
                    LiveTextOperation::Revision {
                        text: revision.to_string(),
                    },
                ])
                .unwrap();
        }
        let snapshot = LiveTextJournal::read_snapshot(&root, "agent-run-1")
            .unwrap()
            .unwrap();
        assert_eq!(snapshot.revision, 128);
        assert_eq!(snapshot.content, "answer 128");
        assert_eq!(snapshot.reasoning, Some(reasoning));
        journal
            .append(&[LiveTextOperation::Replace {
                text: "uncommitted answer".into(),
            }])
            .unwrap();
        assert_eq!(
            LiveTextJournal::read_snapshot(&root, "agent-run-1")
                .unwrap()
                .unwrap()
                .content,
            "answer 128"
        );
        assert!(
            fs::metadata(&journal.path).unwrap().len() < 150_000,
            "reasoning journal must retain deltas rather than every full snapshot"
        );
        journal.seal().unwrap();
        assert!(LiveTextJournal::read_snapshot(&root, "agent-run-1")
            .unwrap()
            .is_none());
        fs::remove_dir_all(root).unwrap();
    }

    #[test]
    fn recovers_append_and_replace_without_writing_session_history() {
        let root = test_root("recover");
        let mut journal = LiveTextJournal::create(root.as_path(), key()).expect("create journal");
        journal
            .append(&[
                LiveTextOperation::Append {
                    text: "old".to_string(),
                },
                LiveTextOperation::Replace {
                    text: "new".to_string(),
                },
                LiveTextOperation::Append {
                    text: " text".to_string(),
                },
            ])
            .expect("append operations");
        drop(journal);

        let recovered = LiveTextJournal::recover(root.as_path()).expect("recover journal");
        assert_eq!(recovered.len(), 1);
        assert_eq!(recovered[0].key, key());
        assert_eq!(recovered[0].content, "new text");
        recovered
            .into_iter()
            .next()
            .expect("recovered journal")
            .seal()
            .expect("seal");
        assert!(LiveTextJournal::recover(root.as_path())
            .expect("recover sealed")
            .is_empty());
        fs::remove_dir_all(root).expect("remove test root");
    }

    #[test]
    fn framed_one_kib_batches_have_near_unity_retained_bytes() {
        let root = test_root("amplification");
        let text = "x".repeat(1024);
        let operations = vec![LiveTextOperation::Append { text: text.clone() }; 1024];
        let logical_bytes = text.len() * operations.len();
        let mut journal = LiveTextJournal::create(root.as_path(), key()).expect("create journal");
        journal.append(operations.as_slice()).expect("append text");
        let physical_bytes = fs::metadata(journal.path.as_path())
            .expect("journal metadata")
            .len();
        let amplification = physical_bytes as f64 / logical_bytes as f64;
        println!(
            "live journal retained bytes: logical={}, physical={}, amplification={amplification:.6}",
            logical_bytes, physical_bytes
        );
        assert!(
            amplification <= 1.01,
            "framed journal amplification is too high"
        );
        journal.seal().expect("seal journal");
        fs::remove_dir_all(root).expect("remove test root");
    }

    #[test]
    fn ignores_uncommitted_journal_tail() {
        let root = test_root("tail");
        let mut journal = LiveTextJournal::create(root.as_path(), key()).expect("create journal");
        journal
            .append(&[LiveTextOperation::Append {
                text: "confirmed".to_string(),
            }])
            .expect("append confirmed text");
        drop(journal);
        OpenOptions::new()
            .append(true)
            .open(root.join("agent-run-1.live"))
            .expect("open journal")
            .write_all(b"\x41\x00\x00")
            .expect("write uncommitted tail");

        let recovered = LiveTextJournal::recover(root.as_path()).expect("recover journal");
        assert_eq!(recovered[0].content, "confirmed");
        recovered
            .into_iter()
            .next()
            .expect("recovered journal")
            .seal()
            .expect("seal");
        fs::remove_dir_all(root).expect("remove test root");
    }

    #[test]
    fn complete_unknown_operation_fails_loudly() {
        let root = test_root("unknown-operation");
        let journal = LiveTextJournal::create(root.as_path(), key()).expect("create journal");
        drop(journal);
        OpenOptions::new()
            .append(true)
            .open(root.join("agent-run-1.live"))
            .expect("open journal")
            .write_all(b"\x58\x00\x00\x00\x01x")
            .expect("write unknown operation");

        assert!(LiveTextJournal::recover(root.as_path())
            .expect_err("unknown operation must fail")
            .contains("unsupported operation kind"));
        fs::remove_dir_all(root).expect("remove test root");
    }

    #[test]
    fn isolated_recovery_keeps_corrupt_journal_and_recovers_healthy_one() {
        let root = test_root("isolated");
        let journal = LiveTextJournal::create(root.as_path(), key()).expect("create journal");
        drop(journal);
        let corrupt = root.join("broken.live");
        fs::write(corrupt.as_path(), b"future schema\n").expect("write corrupt journal");

        let (recovered, diagnostics) =
            LiveTextJournal::recover_isolated(root.as_path()).expect("isolated recovery");
        assert_eq!(recovered.len(), 1);
        assert_eq!(recovered[0].key.agent_run_id, "agent-run-1");
        assert_eq!(diagnostics.len(), 1);
        assert_eq!(diagnostics[0].code, "live_text_journal_invalid");
        assert_eq!(diagnostics[0].agent_run_id.as_deref(), Some("broken"));
        assert!(corrupt.is_file());
        fs::remove_dir_all(root).expect("remove test root");
    }
}
