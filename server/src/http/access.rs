use crate::{App, auth, error::Result, registry::maintenance, store::records::Ticket};
use serde_json::{Value, json};
use starlink_domain::wire::now;

pub fn info(app: &App) -> Value {
    let settings = &app.settings;
    let opts = &settings.options;
    let mut secrets = settings.secrets.keys().collect::<Vec<_>>();
    secrets.sort_unstable();
    let mut drivers = json!({});
    let mut registered = vec![];
    for kind in app.drivers.kinds() {
        if let Some(driver) = app.drivers.get(kind)
            && let Some(name) = json!(kind).as_str()
        {
            drivers[name] = driver.capabilities().public();
            registered.push(name.to_owned());
        }
    }
    registered.sort();
    json!({
        "driver_capabilities": drivers,
        "mcp_only_port": settings.callback_port,
        "public_mcp_url": settings.mcp_url,
        "registered_drivers": registered,
        "runtime_interaction_channel_available": app.interactions.available(),
        "secret_reference_names": secrets,
        "service_modes": {"delivery_orchestrator_enabled":!opts.pull_only,"managed_runtime_enabled":opts.managed()},
        "policy_summary": {"allow_control_plane_direct_chat_audit":!opts.hide_direct_chats_in_control_plane,"allow_remote_operator_runtime_interactions":opts.allow_remote_operator_runtime_interactions,
        "allowed_http_callback_hosts":[],"allowed_launch_executables":opts.allowed_launch_executable,"allowed_mcp_callback_urls":opts.allowed_mcp_callback_url,
        "allowed_ssh_hosts":opts.allowed_ssh_host,"allowed_workspace_roots":opts.allowed_workspace_root,"approval_request_ttl_hours":opts.approval_ttl_hours,
        "delivery_lease_ms":60000,"delivery_page_max_chars":200000,"max_agent_wakeups_per_window":opts.max_agent_wakeups,"max_in_flight_inputs_per_session":16,
        "require_https_for_non_loopback_direct_url":true,"runtime_idle_ttl_seconds":opts.runtime_idle_ttl_seconds,"runtime_interaction_wait_timeout_seconds":900,
        "runtime_ticket_refresh_margin_seconds":600,"runtime_ticket_ttl_seconds":3600,"wakeup_cooldown_seconds":opts.wakeup_cooldown_seconds,
        "wakeup_guard_enabled":!opts.disable_wakeup_guard,"wakeup_window_seconds":opts.wakeup_window_seconds}
    })
}
pub async fn me(app: &App, token: &str) -> Result<Value> {
    let ctrl = token.starts_with("mac1.") || token.starts_with("mao1.");
    let actor = if ctrl {
        auth::control(&app.db, token, app.settings.console.as_deref()).await?
    } else {
        auth::collaboration(&app.db, token).await?
    };
    let visible = ctrl && !app.settings.options.hide_direct_chats_in_control_plane;
    let channel = ctrl && app.interactions.available();
    let capabilities = json!({
        "can_inspect_conversations": ctrl,
        "can_inspect_private_history": ctrl,
        "can_list_agents": ctrl,
        "can_manage_agents": ctrl,
        "can_manage_approvals": ctrl,
        "can_manage_operators": ctrl,
        "can_manage_projects": ctrl,
        "can_manage_sessions": ctrl,
        "can_manage_tickets": ctrl,
        "can_observe_direct_chats": visible,
        "can_observe_groups": ctrl,
        "can_operate_runtime": ctrl,
        "can_recover_session_identity": ctrl,
        "can_respond_runtime_interactions": app.interactions.allowed(&actor),
        "can_use_chats": !ctrl,
        "runtime_interaction_channel_available": channel
    });
    app.db
        .read(move |db| {
            actor.recheck(db, now())?;
            let mut view = json!({
                "ok": true,
                "actor": actor.key(),
                "auth_mode": actor.mode(),
                "capabilities": capabilities,
                "principal_kind": actor.mode(),
                "operator": null,
                "principal": null,
                "ticket": null
            });
            if let Some(id) = actor.operator() {
                view["operator"] = db.query_row(
                    "SELECT * FROM operator_credential WHERE credential_id=?",
                    [id],
                    maintenance::operator_view,
                )?;
            }
            if let Some(id) = actor.ticket() {
                view["principal"] = actor.key().into();
                view["ticket"] = Ticket::get(db, id)?.metadata();
                view["expires_at_ms"] = json!(actor.expiration());
            }
            Ok(view)
        })
        .await
}
