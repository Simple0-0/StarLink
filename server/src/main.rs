mod activity;
mod approval;
mod auth;
mod chat;
mod cli;
mod collaboration;
mod command;
mod delivery;
mod directory;
mod error;
mod http;
mod inspection;
mod interactions;
mod lease;
mod managed;
mod mcp;
mod messages;
mod observation;
mod profile;
mod projects;
mod registry;
mod signals;
mod store;

use anyhow::{Context, Result};
use clap::Parser;
use std::{sync::Arc, time::Duration};
use tokio::{net::TcpListener, sync::Semaphore};
use tokio_util::{sync::CancellationToken, task::TaskTracker};

struct Service {
    db: store::Db,
    drivers: starlink_runtime::Registry,
    native: inspection::NativeAccess,
    interactions: interactions::Interactions,
    activity: activity::Observations,
    leases: lease::Leases,
    settings: cli::Settings,
    stop: CancellationToken,
    tasks: TaskTracker,
    requests: mcp::Calls,
    waiters: Semaphore,
}
type App = Arc<Service>;

impl Service {
    fn assemble(
        db: store::Db,
        settings: cli::Settings,
        drivers: starlink_runtime::Registry,
        stop: CancellationToken,
        tasks: TaskTracker,
    ) -> Result<App> {
        Ok(Arc::new(Self {
            activity: activity::Observations::new(),
            interactions: interactions::Interactions::new(db.clone(), &settings, stop.clone())?,
            drivers,
            native: inspection::NativeAccess::new()?,
            leases: lease::Leases::new(db.clone(), stop.clone(), tasks.clone()),
            db,
            settings,
            stop,
            tasks,
            requests: Default::default(),
            waiters: Semaphore::new(128),
        }))
    }
}
#[cfg(test)]
mod contract_tests;

#[tokio::main(worker_threads = 4)]
async fn main() -> Result<()> {
    match cli::Cli::parse().command {
        cli::Action::Serve(config) => serve(*config).await,
        action => cli::offline(action).await,
    }
}
async fn serve(config: cli::Serve) -> Result<()> {
    let listener = listen(&config.host, config.port)
        .await
        .context("Cannot bind collaboration listener")?;
    let addr = listener.local_addr()?;
    // A desktop may expose its primary listener on a LAN. All authenticated
    // desktop traffic still uses a child-owned loopback socket.
    let console_listener = if config.parent_channel && !addr.ip().is_loopback() {
        Some(listen("127.0.0.1", 0).await?)
    } else {
        None
    };
    let console_addr = console_listener
        .as_ref()
        .map(TcpListener::local_addr)
        .transpose()?
        .unwrap_or(addr);
    let store = store::Store::open(&config.files.db)?;
    let (parent, private) = if config.parent_channel {
        let (key, private) = cli::handshake(console_addr)?;
        (Some(Arc::<str>::from(key)), Some(private))
    } else {
        (None, None)
    };
    let mut settings = cli::Settings::new(config, addr, private)?;
    let callback = if settings.options.managed() && settings.options.mcp_only_port >= 0 {
        let port = u16::try_from(settings.options.mcp_only_port).context("Invalid MCP callback port")?;
        let dedicated = listen("127.0.0.1", port)
            .await
            .context("Cannot bind local MCP-only port")?;
        settings.callback_port = Some(dedicated.local_addr()?.port());
        Some(dedicated)
    } else {
        None
    };
    let stop = CancellationToken::new();
    let tasks = TaskTracker::new();
    cli::shutdown_listener(parent.clone(), stop.clone())?;
    let db = store.db.clone();
    db.write(lease::reclaim).await?;
    delivery::startup(&db).await?;
    messages::blobs::reconcile(&db, &settings.blobs).await?;
    approval::sweep(&db).await?;
    let drivers = if !settings.options.pull_only {
        let push = starlink_runtime::HttpPush::new(settings.secrets.clone())?;
        let mut drivers = vec![starlink_runtime::Registration::Webhook(Arc::new(push))];
        if settings.options.managed() {
            drivers.extend(starlink_runtime::native_drivers(
                settings.secrets.clone(),
                settings.callback_port,
                stop.clone(),
            ));
        }
        starlink_runtime::Registry::assemble(drivers)?
    } else {
        starlink_runtime::Registry::default()
    };
    let app = Service::assemble(db, settings, drivers, stop.clone(), tasks.clone())?;
    let periodic = app.clone();
    tasks.spawn(async move {
        loop {
            tokio::select! {
                _ = periodic.stop.cancelled() => break,
                _ = tokio::time::sleep(Duration::from_secs(30)) => {
                    if let Err(e) = approval::sweep(&periodic.db).await {
                        eprintln!("Approval sweep failed: {}", e.code.as_str());
                    }
                    let root = &periodic.settings.blobs;
                    if let Err(e) = messages::blobs::reconcile(&periodic.db, root).await {
                        eprintln!("Cleanup deferred: {}", e.code.as_str());
                    }
                }
            }
        }
    });
    if let Some(listener) = callback {
        let router = http::mcp_routes().with_state(app.clone());
        let shutdown = stop.clone();
        tasks.spawn(async move {
            let closing = shutdown.clone();
            if axum::serve(listener, router)
                .with_graceful_shutdown(async move { closing.cancelled().await })
                .await
                .is_err()
            {
                eprintln!("Dedicated callback listener failed.");
                shutdown.cancel();
            }
        });
    }
    inspection::refresh_listener(&app);
    delivery::start(&app)?;
    let mut router = http::router(app);
    if let Some(listener) = console_listener {
        let private = router.clone();
        let shutdown = stop.clone();
        tasks.spawn(async move {
            let closing = shutdown.clone();
            if axum::serve(listener, private)
                .with_graceful_shutdown(async move { closing.cancelled().await })
                .await
                .is_err()
            {
                eprintln!("Desktop loopback listener failed.");
                shutdown.cancel();
            }
        });
        router = router.layer(axum::middleware::from_fn(http::network_only));
    }
    cli::report("ready", parent.as_deref(), console_addr, None)?;
    let shutdown = stop.clone();
    let serving =
        axum::serve(listener, router).with_graceful_shutdown(async move { shutdown.cancelled().await });
    let result = serving.await;
    stop.cancel();
    tasks.close();
    tokio::time::timeout(Duration::from_secs(35), tasks.wait())
        .await
        .context("Background owners did not drain; recovery required")?;
    let metrics = tokio::task::spawn_blocking(move || store.finish()).await??;
    cli::report("stopped", parent.as_deref(), console_addr, Some(metrics))?;
    Ok(result?)
}

async fn listen(host: &str, port: u16) -> std::io::Result<TcpListener> {
    let mut error = std::io::Error::from(std::io::ErrorKind::AddrNotAvailable);
    for addr in tokio::net::lookup_host((host, port)).await? {
        let socket = socket2::Socket::new(
            socket2::Domain::for_address(addr),
            socket2::Type::STREAM,
            Some(socket2::Protocol::TCP),
        )?;
        #[cfg(windows)]
        socket.set_exclusive_address(true)?;
        #[cfg(unix)]
        socket.set_reuse_address(true)?;
        socket.set_nonblocking(true)?;
        match socket.bind(&addr.into()) {
            Ok(()) => {
                socket.listen(1024)?;
                return TcpListener::from_std(socket.into());
            }
            Err(e) => error = e,
        }
    }
    Err(error)
}
