//! Transport policy is shared by MCP requests and streaming leases.
use reqwest::{Certificate, Client, Url, redirect::Policy};
use std::{env, fs, time::Duration};

pub fn client(endpoint: &str, connect_timeout: Duration) -> Result<Client, &'static str> {
    let url = Url::parse(endpoint).map_err(|_| "Invalid MCP endpoint")?;
    let local = matches!(url.host_str(), Some("127.0.0.1" | "localhost" | "[::1]"));
    let origin = url.origin();
    let mut builder = Client::builder()
        .http1_only()
        .retry(reqwest::retry::never())
        .pool_max_idle_per_host(20)
        .pool_idle_timeout(Duration::from_secs(5))
        .connect_timeout(connect_timeout)
        .redirect(Policy::custom(move |attempt| {
            // A lease request contains more than the Authorization header. Never
            // let a redirect move that body to another host, port or scheme.
            if attempt.url().origin() != origin
                || !attempt.url().username().is_empty()
                || attempt.url().password().is_some()
            {
                attempt.stop()
            } else if attempt.previous().len() >= 20 {
                attempt.error("Too many redirects")
            } else {
                attempt.follow()
            }
        }));
    if local {
        builder = builder.no_proxy()
    } else if url.scheme() == "https" {
        if let Some(path) = env::var_os("SSL_CERT_FILE").filter(|p| !p.is_empty()) {
            let pem = fs::read(path).map_err(|_| "Cannot read SSL_CERT_FILE")?;
            let certs = Certificate::from_pem_bundle(&pem).map_err(|_| "Invalid SSL_CERT_FILE")?;
            if certs.is_empty() {
                return Err("Empty SSL_CERT_FILE");
            }
            builder = builder.tls_built_in_root_certs(false);
            for cert in certs {
                builder = builder.add_root_certificate(cert);
            }
        } else if let Some(dir) = env::var_os("SSL_CERT_DIR").filter(|p| !p.is_empty()) {
            let mut found = false;
            builder = builder.tls_built_in_root_certs(false);
            for entry in fs::read_dir(dir)
                .map_err(|_| "Cannot read SSL_CERT_DIR")?
                .flatten()
            {
                if let Ok(bytes) = fs::read(entry.path())
                    && let Ok(certs) = Certificate::from_pem_bundle(&bytes)
                {
                    for cert in certs {
                        builder = builder.add_root_certificate(cert);
                        found = true;
                    }
                }
            }
            if !found {
                return Err("No certificates in SSL_CERT_DIR");
            }
        }
    }
    builder.build().map_err(|_| "Cannot build HTTP client")
}
