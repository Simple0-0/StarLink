//! No test flags or synthetic identity source in the service. This test links
//! the same application with a recording of one driver boundary. Permissions,
//! workspace selection, activation, publication and replay all use the real DB.
use super::{
    App, Service, approval, auth, cli, projects,
    registry::{environments, maintenance, native, sessions},
    store::Store,
};
use clap::Parser;
use serde_json::{Value, json};
use starlink_domain::{
    Code, Result,
    wire::{Kind, SessionId, fingerprint},
};
use starlink_runtime::{native::*, *};
use std::{
    collections::{BTreeSet, HashMap},
    path::Path,
    sync::Arc,
    time::Duration,
};
use tokio_util::{sync::CancellationToken, task::TaskTracker};

struct DirectoryRecording {
    caps: Capabilities,
    workspace: String,
}
impl Driver for DirectoryRecording {
    fn kind(&self) -> DriverKind {
        DriverKind::Codex
    }
    fn capabilities(&self) -> &Capabilities {
        &self.caps
    }
    fn submit_input<'a>(
        &'a self,
        _: Submission<'a>,
        _: Target<'a>,
        _: Arc<dyn DispatchCallbacks>,
    ) -> Call<'a, std::result::Result<SubmitAck, SubmitError>> {
        panic!("Admission must never launch a native input")
    }
}
impl NativeDriver for DirectoryRecording {
    fn check_ownership<'a>(&'a self, _: Environment<'a>, _: &'a str, _: &'a str) -> Call<'a, Result<()>> {
        panic!("Inspection must not attempt to acquire runtime ownership")
    }
    fn probe_directories<'a>(
        &'a self,
        _: Environment<'a>,
        dirs: &'a [String],
    ) -> Call<'a, Result<Vec<Check>>> {
        Box::pin(async move {
            Ok(dirs
                .iter()
                .map(|d| Check {
                    path: Some(d.clone()),
                    role: None,
                    step: "directory".into(),
                    ok: Path::new(d).is_dir(),
                    detail: String::new(),
                })
                .collect())
        })
    }
    fn resolve_conversation_workspace<'a>(
        &'a self,
        _: Environment<'a>,
        id: &'a str,
    ) -> Call<'a, Result<Conversation>> {
        Box::pin(async move {
            Ok(Conversation {
                native_id: id.to_owned(),
                title: "fixture".into(),
                updated_at_ms: 1799000000000,
                workspace: WorkspaceEvidence::collect([self.workspace.as_str()], false),
            })
        })
    }
    fn list_models<'a>(&'a self, _: Environment<'a>) -> Call<'a, Result<Models>> {
        panic!("No probe on admission")
    }
    fn list_conversations<'a>(
        &'a self,
        _: Environment<'a>,
        _: Option<&'a str>,
    ) -> Call<'a, Result<Vec<Conversation>>> {
        panic!("Exact lookup only")
    }
    fn read_private_history<'a>(
        &'a self,
        _: Environment<'a>,
        _: &'a str,
        _: Option<&'a str>,
        _: usize,
    ) -> Call<'a, Result<Vec<HistoryMessage>>> {
        panic!("No private content in admission")
    }
    fn observe_execution<'a>(
        &'a self,
        _: Environment<'a>,
        _: &'a [Observation<'a>],
    ) -> Call<'a, Result<HashMap<String, Activity>>> {
        panic!("No live probe")
    }
    fn snapshots(&self, _: Option<i64>) -> Vec<Snapshot> {
        Vec::new()
    }
    fn active_runtime(&self, _: SessionId) -> Option<Snapshot> {
        None
    }
    fn close_runtime<'a>(&'a self, _: &'a RuntimeIdentity, _: &'a str) -> Call<'a, Result<()>> {
        panic!("No runtime opened")
    }
    fn close_environment<'a>(&'a self, _: i64, _: &'a str) -> Call<'a, Result<()>> {
        panic!("No runtime opened")
    }
    fn reap_idle<'a>(&'a self, _: Duration) -> Call<'a, Result<usize>> {
        Box::pin(async { Ok(0) })
    }
    fn close(&self) -> Call<'_, Result<()>> {
        Box::pin(async { Ok(()) })
    }
}

async fn application(dir: &Path) -> (Store, App, auth::Actor, auth::Actor, Value) {
    let cli::Action::Serve(options) =
        cli::Cli::parse_from(["starlink-server", "serve", "--pull-only"]).command
    else {
        unreachable!()
    };
    let mut settings = cli::Settings::new(*options, "127.0.0.1:10001".parse().unwrap(), None).unwrap();
    settings.options.allowed_workspace_root = vec![dir.to_string_lossy().into_owned()];
    let store = Store::open(&dir.join("records.sqlite")).unwrap();
    let caps = Capabilities {
        supports_mid_turn_input: true,
        supports_warm_process: true,
        max_in_flight_inputs: 16,
        supports_concurrent_executors: false,
        delivery_guarantee: Guarantee::ProcessStdinDispatched,
        supports_model_listing: true,
        supports_managed_execution: true,
        interaction_kinds: BTreeSet::from([InteractionKind::Permission, InteractionKind::UserInput]),
    };
    let record = DirectoryRecording {
        caps,
        workspace: dir.to_string_lossy().into_owned(),
    };
    let drivers = Registry::assemble([Registration::Native(Arc::new(record))]).unwrap();
    let app = Service::assemble(
        store.db.clone(),
        settings,
        drivers,
        CancellationToken::new(),
        TaskTracker::new(),
    )
    .unwrap();
    let admin = maintenance::bootstrap(&app.db, "test-control").await.unwrap();
    let control = auth::control(&app.db, admin["operator_token"].as_str().unwrap(), None)
        .await
        .unwrap();
    let e = environments::create(&app, &control, json!({ "name": "host", "operation_id": "host" }))
        .await
        .unwrap();
    let me = sessions::create(
        &app,
        &control,
        &json!({
            "name": "source",
            "operation_id": "me",
            "agent": e["agent_detail"]["agent"],
            "discoverable": true
        }),
    )
    .await
    .unwrap();
    let t = maintenance::manual_ticket(
        &app.db,
        &control,
        "ticket",
        &me["session_detail"]["session"],
        None,
    )
    .await
    .unwrap();
    let actor = auth::collaboration(&app.db, t["bearer_token"].as_str().unwrap())
        .await
        .unwrap();
    let target = environments::create(
        &app,
        &control,
        json!({
            "name": "codex",
            "operation_id": "code",
            "driver_kind": "codex",
            "wakeup_mode": "sdk_driver",
            "launch_spec": {"command":["codex"]},
            "transport": {"kind":"local_process"},
            "workspaces": [{"name":"primary","path":dir}]
        }),
    )
    .await
    .unwrap();
    let env = target["agent_detail"]["agent"].clone();
    (store, app, control, actor, env)
}
fn external_ref(env: &Value) -> Value {
    Kind::Environment.reference(Kind::Agent.parse(env["id"].as_str().unwrap()).unwrap(), "codex")
}
#[tokio::test]
async fn session_intent_is_atomic_and_cannot_be_edited() {
    let d = tempfile::tempdir().unwrap();
    let (store, app, admin, actor, env) = application(d.path()).await;
    let project = projects::control(
        &app,
        &admin,
        "post",
        "control/projects",
        &Value::Null,
        &json!({ "name": "One", "operation_id": "p1" }),
    )
    .await
    .unwrap();
    let selection = json!({
        "environment": external_ref(&env),
        "action": "create",
        "operation_id": "join",
        "workspace": {"kind":"name","value":"primary"},
        "additional_workspaces": [{"kind":"path","value":d.path().join("subdir")}],
        "model": "custom",
        "sandbox": true,
        "name": "Agent",
        "project_ids": [project["project_id"]],
        "initial_prompt": "First only",
        "expected_workspaces_version": 0
    });
    let req = approval::add_agent(&app, &actor, &selection).await.unwrap();
    assert_eq!(req["status"], "pending_approval");
    let id = req["request_id"].as_str().unwrap();
    let p = approval::detail(&app, &admin, id).await.unwrap();
    let original = &p["approval"]["original_payload"];
    let version = p["approval"]["target_agent_version_at_submit"].clone();
    assert_eq!(
        original["session_creation"]["runtime_config"]["sandbox_mode"],
        "read-only"
    );
    assert_eq!(original["session_creation"]["workspaces"][1]["add"], true);
    let mut data = json!({
        "operation_id": "authorize",
        "expected_original_sha256": fingerprint(original),
        "expected_target_agent_version": version,
        "final_payload": original,
        "expected_final_sha256": fingerprint(original)
    });
    data["final_payload"]["session_creation"]["model"] = "x".into();
    data["expected_final_sha256"] = fingerprint(&data["final_payload"]).into();
    assert_eq!(
        approval::control_decision(&app, &admin, id, &data, true)
            .await
            .unwrap_err()
            .code,
        Code::ApprovalDigestMismatch
    );
    let before = app
        .db
        .read(|db| Ok(db.query_row("SELECT count(*) FROM agent_session", [], |r| r.get::<_, i64>(0))?))
        .await
        .unwrap();
    assert_eq!(before, 1);
    data["final_payload"] = original.clone();
    data["expected_final_sha256"] = fingerprint(original).into();
    let receipt = approval::control_decision(&app, &admin, id, &data, true)
        .await
        .unwrap();
    assert_eq!(
        approval::control_decision(&app, &admin, id, &data, true)
            .await
            .unwrap(),
        receipt
    );
    assert_eq!(receipt["agent_detail"]["workspaces_version"], 1);
    assert_eq!(
        receipt["approval"]["resulting_session"],
        original["session_creation"]["session"]
    );
    let mine = approval::mine(&app, &actor, &json!({ "action": "get", "request_id": id }))
        .await
        .unwrap();
    assert_eq!(mine["request"]["applied_project_ids"][0], project["project_id"]);
    assert!(!mine.to_string().contains("First only"));
    let mut next = selection;
    next["operation_id"] = "new-op".into();
    assert_eq!(
        approval::add_agent(&app, &actor, &next).await.unwrap_err().code,
        Code::TargetAgentVersionConflict
    );
    next["expected_workspaces_version"] = 1.into();
    let created = approval::add_agent(&app, &actor, &next).await.unwrap();
    assert_eq!(created["status"], "created");
    assert_eq!(created["additional_workspaces"][0], "subdir");
    next["operation_id"] = "third".into();
    next["additional_workspaces"][0]["value"] = json!(d.path().join("another"));
    let blocked = approval::add_agent(&app, &actor, &next).await.unwrap();
    let bid = blocked["request_id"].as_str().unwrap();
    let pending = approval::detail(&app, &admin, bid).await.unwrap();
    let v = &pending["approval"]["original_payload"];
    let verify = json!({
        "operation_id": "approve-3",
        "expected_original_sha256": fingerprint(v),
        "final_payload": v,
        "expected_final_sha256": fingerprint(v)
    });
    projects::control(
        &app,
        &admin,
        "delete",
        "control/projects/{project_id}",
        &project,
        &json!({ "operation_id": "remove", "expected_version": 0 }),
    )
    .await
    .unwrap();
    assert_eq!(
        approval::control_decision(&app, &admin, bid, &verify, true)
            .await
            .unwrap_err()
            .code,
        Code::Conflict
    );
    let e = approval::detail(&app, &admin, bid).await.unwrap();
    assert_eq!(e["target_agent"]["workspaces_version"], 1);
    assert_eq!(e["approval"]["status"], "pending");
    store.finish().unwrap();
}

#[tokio::test]
async fn import_exact_id_no_probe_under_writer() {
    let d = tempfile::tempdir().unwrap();
    let (store, app, admin, actor, env) = application(d.path()).await;
    let reference = external_ref(&env);
    let native_id = "7b4f0095-6279-47c8-8b17-01624675487f";
    let v = json!({
        "agent": env,
        "operation_id": "import",
        "name": "Existing",
        "external_session_id": native_id,
        "discoverable": true
    });
    let mut mismatch = v.clone();
    mismatch["workspace_revision"] = "0".repeat(64).into();
    assert_eq!(
        native::direct_import(&app, &admin, &mismatch)
            .await
            .unwrap_err()
            .code,
        Code::Conflict
    );
    let r = native::direct_import(&app, &admin, &v).await.unwrap();
    assert_eq!(r["result"], "imported");
    assert_eq!(r["session_detail"]["external_session_id"], native_id);
    assert_eq!(r["session_detail"]["workspace_root"], json!(d.path()));
    assert_eq!(native::direct_import(&app, &admin, &v).await.unwrap(), r);
    let found = approval::add_agent(
        &app,
        &actor,
        &json!({
            "environment": reference,
            "action": "import",
            "operation_id": "again",
            "name": "Other",
            "reason": "test",
            "external_session_id": native_id.to_uppercase()
        }),
    )
    .await
    .unwrap();
    assert_eq!(found["status"], "existing");
    assert_eq!(found["agent"]["name"], "Existing");
    store.finish().unwrap();
}

#[tokio::test]
async fn two_transport_surfaces_share_identity_but_not_control_routes() {
    use tokio::io::{AsyncReadExt, AsyncWriteExt};
    async fn exchange(addr: std::net::SocketAddr, path: &str, bearer: &str) -> String {
        let body = r#"{"jsonrpc":"2.0","method":"tools/list","id":42,"params":{}}"#;
        let mut conn = tokio::net::TcpStream::connect(addr).await.unwrap();
        let head = format!(
            "POST {path} HTTP/1.1\r\nHost: {addr}\r\nAccept: application/json\r\nContent-Type: application/json\r\nAuthorization: Bearer {bearer}\r\nContent-Length: {}\r\nConnection: close\r\n\r\n{body}",
            body.len()
        );
        conn.write_all(head.as_bytes()).await.unwrap();
        let mut reply = String::new();
        conn.read_to_string(&mut reply).await.unwrap();
        reply
    }
    let d = tempfile::tempdir().unwrap();
    let (store, app, admin, actor, _) = application(d.path()).await;
    let id = actor.session().unwrap();
    let t = maintenance::manual_ticket(
        &app.db,
        &admin,
        "common-ports",
        &json!({ "name": "source", "id": id.internal() }),
        None,
    )
    .await
    .unwrap();
    let key = t["bearer_token"].as_str().unwrap();
    let mut listeners = vec![];
    let mut servers = vec![];
    for routes in [
        crate::http::router(app.clone()),
        crate::http::mcp_routes().with_state(app.clone()),
    ] {
        let socket = crate::listen("127.0.0.1", 0).await.unwrap();
        listeners.push(socket.local_addr().unwrap());
        let stop = app.stop.clone();
        servers.push(tokio::spawn(async move {
            axum::serve(socket, routes)
                .with_graceful_shutdown(async move { stop.cancelled().await })
                .await
                .unwrap()
        }));
    }
    let (main, callback) = tokio::join!(
        exchange(listeners[0], "/mcp/", key),
        exchange(listeners[1], "/mcp/", key)
    );
    let data = |raw: &str| serde_json::from_str::<Value>(raw.split_once("\r\n\r\n").unwrap().1).unwrap();
    assert_eq!(data(&main), data(&callback));
    assert_eq!(data(&main)["result"]["tools"].as_array().unwrap().len(), 9);
    for path in [
        "/api/v1/agents",
        "/api/v1/agent-auth/lease-stream",
        "/api/v1/control/projects",
        "/docs",
        "/healthz",
    ] {
        assert!(
            exchange(listeners[1], path, key)
                .await
                .starts_with("HTTP/1.1 404")
        );
    }
    let invalid = exchange(listeners[1], "/mcp/", "invalid").await;
    assert_eq!(data(&invalid)["result"]["tools"], json!([]));
    app.stop.cancel();
    for server in servers {
        server.await.unwrap();
    }
    store.finish().unwrap();
}

#[tokio::test]
async fn import_review_consumes_only_exact_readonly_evidence() {
    let dir = tempfile::tempdir().unwrap();
    let (store, app, admin, actor, env) = application(dir.path()).await;
    let args = json!({
        "action": "import",
        "external_session_id": "native-005",
        "name": "Reviewer",
        "reason": "evaluate",
        "operation_id": "plan",
        "environment": external_ref(&env)
    });
    let req = approval::add_agent(&app, &actor, &args).await.unwrap();
    let id = req["request_id"].as_str().unwrap();
    let path = json!({ "request_id": id });
    let checked = crate::inspection::inspect(
        &app,
        &admin,
        "post",
        "control/approvals/{request_id}/probe-draft",
        path,
        json!({}),
        json!({ "draft_payload": {} }),
    )
    .await
    .unwrap();
    let proposal = approval::detail(&app, &admin, id).await.unwrap();
    let origin = &proposal["approval"];
    let body = json!({
        "name": "Reviewer",
        "discoverable": true,
        "workspace_root": dir.path(),
        "workspace_revision": checked["draft_sha256"]
    });
    let mut decision = json!({
        "operation_id": "approved",
        "final_payload": body,
        "expected_original_sha256": origin["original_payload_sha256"],
        "expected_final_sha256": fingerprint(&body),
        "expected_target_agent_version": origin["target_agent_version_at_submit"]
    });
    decision["final_payload"]["external_session_id"] = "another".into();
    decision["expected_final_sha256"] = fingerprint(&decision["final_payload"]).into();
    assert_eq!(
        approval::control_decision(&app, &admin, id, &decision, true)
            .await
            .unwrap_err()
            .code,
        Code::InvalidArgument
    );
    decision["final_payload"] = body.clone();
    decision["expected_final_sha256"] = fingerprint(&body).into();
    let approved = approval::control_decision(&app, &admin, id, &decision, true)
        .await
        .unwrap();
    assert_eq!(approved["approval"]["status"], "approved");
    assert_eq!(
        approval::control_decision(&app, &admin, id, &decision, true)
            .await
            .unwrap(),
        approved
    );
    assert_eq!(approval::add_agent(&app, &actor, &args).await.unwrap(), req);
    let mut again = args;
    again["operation_id"] = "again".into();
    assert_eq!(
        approval::add_agent(&app, &actor, &again).await.unwrap()["status"],
        "existing"
    );
    store.finish().unwrap();
}
