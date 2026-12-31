use super::{queue, settlement};
use crate::{
    Service, cli,
    messages::read,
    store::{
        Store,
        records::{Dispatch, Member},
    },
};
use clap::Parser;
use rusqlite::params;
use serde_json::json;
use starlink_domain::{
    Code, Fault,
    wire::{SessionId, now},
};
use starlink_runtime::{Evidence, Guarantee, Input, Outcome, RuntimeIdentity};
use std::sync::Arc;
use tokio_util::{sync::CancellationToken, task::TaskTracker};

async fn staged(store: &Store) {
    store
        .db
        .write(|w| {
            w.execute_batch(r#"
            INSERT INTO registered_agent(agent_id,name,description,status,wakeup_mode,driver_kind,transport_kind,transport_json,driver_config_json,version,created_at_ms,updated_at_ms)
            VALUES(1,'HTTP','','active','http_push','http_push','http','{"kind":"http","callback_url":"http://127.0.0.1:1","timeout_seconds":5,"extra_headers":{}}','{"driver_kind":"http_push","protocol_version":"v1"}',0,1,1);
            INSERT INTO agent_session(session_id,agent_id,name,description,status,binding_status,created_at_ms,updated_at_ms)
            VALUES(2,1,'first','','active','unbound',1,1),(3,1,'second','','active','unbound',1,1);
            INSERT INTO chat(chat_id,chat_kind,title,description,status,history_visibility,event_sequence,created_at_ms,updated_at_ms)
            VALUES(4,'group','test','','active','all',4,1,1);
            INSERT INTO chat_member(member_id,chat_id,session_id,role,status,joined_after_sequence,read_through_sequence,joined_at_ms)
            VALUES(5,4,2,'owner','active',1,1,1),(6,4,3,'member','active',1,1,1);
            INSERT INTO member_delivery_state(member_id,joined_after_sequence,chat_id,session_id,binding_status,notification_mode,delivered_through_sequence,created_at_ms,updated_at_ms)
            VALUES(6,1,4,3,'active','all_messages',1,1,1);
            INSERT INTO chat_message(message_id,chat_id,event_sequence,sender_member_id,sender_session_id,sender_name,content_text,mentions_json,delivery_timing,sent_at_ms)
            VALUES(7,4,2,5,2,'first','a','[]','next',10),(8,4,3,5,2,'first','b','[]','next',11),(9,4,4,5,2,'first','c','[]','next',12);
            INSERT INTO delivery_task(delivery_id,delivery_kind,delivery_timing,chat_id,target_session_id,target_member_id,joined_after_sequence,from_sequence,through_sequence,status,dispatch_history,created_at_ms,updated_at_ms)
            VALUES('dlv_a','chat_messages','next',4,3,6,1,2,4,'pending','none',10,10);
        "#)?;
            Ok(())
        })
        .await
        .unwrap();
}
async fn claim(store: &Store, id: String, app: crate::App) -> queue::Claimed {
    let plan = store
        .db
        .read(move |db| queue::preview(db, Dispatch::get(db, &id)?))
        .await
        .unwrap();
    store
        .db
        .write(move |w| queue::claim(w, "a", plan, &app))
        .await
        .unwrap()
        .unwrap()
}

#[tokio::test]
async fn read_after_claim_cannot_rewrite_the_old_input() {
    let folder = tempfile::tempdir().unwrap();
    let store = Store::open(&folder.path().join("records.sqlite")).unwrap();
    staged(&store).await;
    let cli::Action::Serve(options) =
        cli::Cli::parse_from(["starlink-server", "serve", "--no-managed-runtime"]).command
    else {
        unreachable!()
    };
    let settings = cli::Settings::new(*options, "127.0.0.1:10010".parse().unwrap(), None).unwrap();
    let push = starlink_runtime::HttpPush::new(settings.secrets.clone()).unwrap();
    let drivers =
        starlink_runtime::Registry::assemble([starlink_runtime::Registration::Webhook(Arc::new(push))])
            .unwrap();
    let app = Service::assemble(
        store.db.clone(),
        settings,
        drivers,
        CancellationToken::new(),
        TaskTracker::new(),
    )
    .unwrap();
    let old = claim(&store, "dlv_a".into(), app.clone()).await;
    let next = store
        .db
        .write(move |w| {
            assert_eq!(old.task.frozen_message_ids, Some(json!([7, 8, 9])));
            read::record(w, &Member::find(w, 6)?.unwrap(), &[8])?;
            assert!(queue::barrier(w, &app, &old, "a")?.is_none());
            let d = Dispatch::get(w, "dlv_a")?;
            assert_eq!(d.frozen_message_ids, Some(json!([7, 8, 9])));
            assert_eq!(d.status, "cancelled");
            let mut ready = queue::candidates(w, w.at, (0, 0), 16, &super::ownership::Scan::http())?.items;
            assert_eq!(ready.len(), 1);
            let n = ready.pop().unwrap().1;
            assert_eq!(n.attempts, 0);
            assert_eq!(n.frozen_message_ids, Some(json!([7, 9])));
            Ok((n.delivery_id, app))
        })
        .await
        .unwrap();
    let fresh = claim(&store, next.0, next.1.clone()).await;
    store
        .db
        .write(move |w| {
            read::record(w, &Member::find(w, 6)?.unwrap(), &[7, 9])?;
            assert!(queue::barrier(w, &next.1, &fresh, "a")?.is_none());
            assert!(
                queue::candidates(w, w.at, (0, 0), 16, &super::ownership::Scan::http())?
                    .items
                    .is_empty()
            );
            Ok(())
        })
        .await
        .unwrap();
    store.finish().unwrap();
}

fn context(i: &str) -> Input {
    Input {
        subject: SessionId(3),
        runtime: Some(RuntimeIdentity {
            session: SessionId(3),
            worker: "worker".into(),
            instance: "owner".into(),
            generation: 3,
            fingerprint: "f".into(),
        }),
        input_id: format!("input_{i}"),
        delivery_id: format!("dlv_{i}"),
    }
}
fn outcome(i: &str, code: Option<Code>) -> Outcome {
    let input = context(i);
    Outcome {
        subject: input.subject,
        runtime: input.runtime,
        settled_input_ids: [input.input_id].into(),
        guarantee: Guarantee::ProcessStdinDispatched,
        external_session_id: None,
        ack: json!({}),
        error: code.map(|c| Fault::new(c, "native turn ended")),
        fatal_runtime_closed: false,
    }
}
#[tokio::test]
async fn input_evidence_does_not_merge_two_inputs_or_two_generations() {
    let folder = tempfile::tempdir().unwrap();
    let store = Store::open(&folder.path().join("receipt.sqlite")).unwrap();
    staged(&store).await;
    store
        .db
        .write(|w| {
            let ttl = now() + 30_000;
            w.execute("INSERT INTO
                registered_agent(agent_id,name,description,status,wakeup_mode,driver_kind,transport_kind,transport_json,driver_config_json,launch_spec_json,mcp_callback_json,max_live_sessions,created_at_ms,updated_at_ms)
                VALUES
                (40,'cli','','active','sdk_driver','codex','local_process','{}','{}','{}','{}',4,1,1)", [])?;
            w.execute("UPDATE agent_session SET agent_id=40,workspace_root='/isolated'
                WHERE session_id=3", [])?;
            w.execute("INSERT INTO session_runtime_lease VALUES (3,'owner','worker','active','f',?,3,10,1,1)", [ttl])?;
            w.execute("UPDATE delivery_task SET
                status='claimed',claimed_by_worker_id='worker',claimed_by_runtime_id='owner',lease_expires_at_ms=?,input_uuid='input_a',attempts=1,dispatch_phase='dispatching',dispatch_history='intent_recorded',dispatch_started_at_ms=10,
                batch_end_sequence=2,frozen_message_ids_json='[7]',frozen_end_sequence=2,batch_origin_sequence=2,through_sequence=2", [ttl])?;
            for (i, p, id) in [("b", 3, 8), ("c", 4, 9)] {
                w.execute(
                    "INSERT INTO
                        delivery_task(delivery_id,delivery_kind,chat_id,target_session_id,target_member_id,joined_after_sequence,from_sequence,through_sequence,batch_origin_sequence,batch_end_sequence,frozen_message_ids_json,frozen_end_sequence,status,claimed_by_worker_id,claimed_by_runtime_id,lease_expires_at_ms,input_uuid,attempts,dispatch_phase,dispatch_history,dispatch_started_at_ms,created_at_ms,updated_at_ms)
                        VALUES(?1,'chat_messages',4,3,6,1,?2,?2,?2,?2,?3,?2,'claimed','worker','owner',?4,?5,1,'dispatching','intent_recorded',10,10,10)",
                    params![
                        format!("dlv_{i}"),
                        p,
                        format!("[{id}]"),
                        ttl,
                        format!("input_{i}")
                    ],
                )?;
            }
            let a = context("a");
            let mut stale = a.clone();
            stale.runtime.as_mut().unwrap().generation = 2;
            assert!(!settlement::evidence(
                w,
                "worker",
                &stale,
                Evidence::NativeResult
            )?);
            for proof in [
                Evidence::Written,
                Evidence::Accepted,
                Evidence::AwaitingConfirmation,
            ] {
                assert!(settlement::evidence(w, "worker", &a, proof)?);
                assert_eq!(Member::find(w, 6)?.unwrap().read_through_sequence, 1);
            }
            settlement::evidence(w, "worker", &a, Evidence::CodexUserMessage)?;
            assert_eq!(Member::find(w, 6)?.unwrap().read_through_sequence, 2);
            assert!(
                settlement::outcome(w, "worker", &outcome("a", Some(Code::TurnCancelled)))?
                    .contains("input_a")
            );
            assert!(
                settlement::outcome(w, "worker", &outcome("b", Some(Code::DeliveryOutcomeUnknown)))?
                    .contains("input_b")
            );
            assert!(settlement::outcome(w, "worker", &outcome("c", None))?.contains("input_c"));
            assert_eq!(Dispatch::get(w, "dlv_a")?.status, "delivered");
            assert_eq!(
                Dispatch::get(w, "dlv_a")?.ack.unwrap()["turn_outcome"],
                "turn_cancelled"
            );
            assert_eq!(Dispatch::get(w, "dlv_b")?.status, "dead_letter");
            assert_eq!(Dispatch::get(w, "dlv_c")?.status, "delivered");
            assert_eq!(Member::find(w, 6)?.unwrap().read_through_sequence, 2);
            let pos: i64 = w.query_row("SELECT delivered_through_sequence FROM member_delivery_state
                WHERE member_id=6", [], |r| r.get(0))?;
            assert_eq!(pos, 2);
            assert!(settlement::outcome(w, "worker", &outcome("a", None))?.is_empty());
            Ok(())
        })
        .await
        .unwrap();
    store.finish().unwrap();
}
