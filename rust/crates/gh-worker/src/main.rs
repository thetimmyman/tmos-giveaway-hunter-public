//! CLI, Axum web server, PostgreSQL worker, and offline micro-benchmark entrypoint
//! for TMOS Giveaway Hunter (Rust).

use std::env;
use std::fs;
use std::net::SocketAddr;
use std::path::PathBuf;
use std::process::ExitCode;
use std::time::{Duration as StdDuration, Instant};

use chrono::{DateTime, Utc};
use gh_core::{assess, dedup_key, extract_candidate, rank, Candidate, Profile};
use gh_store::{Notifier, PgStore, StoreBackend};
use gh_worker::{
    build_router, run_cycle, HttpFeedPoller, NoopMailPoller, NoopNotifier, NtfyNotifier, WebConfig,
};

const USAGE: &str = "\
TMOS Giveaway Hunter (Rust)

Usage:
  gh-worker --help
  gh-worker web [--host 0.0.0.0] [--port 8761] [--memory]
  gh-worker worker [--once] [--interval 300]
  gh-worker migrate
  gh-worker health
  gh-worker assess <candidate.json> <profile.json> [rfc3339-now]
  gh-worker rank <candidate.json> <profile.json> [rfc3339-now]
  gh-worker dedup <candidate.json>
  gh-worker extract <url> <page.html>
  gh-worker bench [iterations]

Environment (for web / worker / migrate / health):
  GH_DATABASE_URL   PostgreSQL connection URL
  GH_PROFILE_KEY    32-byte URL-safe base64 Fernet key
  GH_API_TOKEN      API/session bearer token (>= 32 chars, for web)
  GH_COOKIE_SECURE  Set to 0 to disable Secure cookie flag on local HTTP
  GH_STATIC_DIR     Optional directory with index.html and static assets
  GH_NTFY_URL       Optional ntfy topic URL for worker alerts
  GH_PUBLIC_URL     Optional https:// URL for ntfy Click header";

fn parse_now(arg: Option<&String>) -> Result<DateTime<Utc>, String> {
    match arg {
        Some(raw) => DateTime::parse_from_rfc3339(raw)
            .map(|dt| dt.with_timezone(&Utc))
            .map_err(|e| format!("Invalid RFC3339 timestamp: {e}")),
        None => Ok(Utc::now()),
    }
}

fn read_candidate(path: &str) -> Result<Candidate, String> {
    let raw = fs::read_to_string(path).map_err(|e| format!("Read {path}: {e}"))?;
    let c: Candidate = serde_json::from_str(&raw).map_err(|e| format!("Parse candidate: {e}"))?;
    c.validated().map_err(|e| e.to_string())
}

fn read_profile(path: &str) -> Result<Profile, String> {
    let raw = fs::read_to_string(path).map_err(|e| format!("Read {path}: {e}"))?;
    let p: Profile = serde_json::from_str(&raw).map_err(|e| format!("Parse profile: {e}"))?;
    p.validated().map_err(|e| e.to_string())
}

fn run_bench(iterations: usize) -> Result<(), String> {
    let now = DateTime::parse_from_rfc3339("2030-01-01T12:00:00Z")
        .unwrap()
        .with_timezone(&Utc);
    let html = r#"<html><title>Synthetic laptop drawing</title><h1>Win a laptop</h1>
        <p>Sponsor: Example Inc.</p><p>Prize: One gaming laptop. ARV: $1,500.</p>
        <p>Open to legal residents of the United States, age 18 or older. Void in NY and FL.</p>
        <p>Ends January 15, 2030 at 11:59 PM Eastern Time.</p>
        <p>Limit one (1) entry per person per calendar day (ET).</p>
        <p>No purchase necessary. Automated entries are prohibited.</p>
        <a href="/official-rules">Official rules</a></html>"#;
    let mut profile = Profile {
        country: Some("US".to_string()),
        region: Some("CA".to_string()),
        age: Some(30),
        verified: true,
        keywords: vec!["laptop".to_string(), "gaming".to_string()],
        negative_keywords: vec!["crypto".to_string()],
        ..Profile::default()
    };
    profile = profile.validated().map_err(|e| e.to_string())?;
    let candidate = extract_candidate("https://example.com/draw?utm_source=bench", html)
        .map_err(|e| e.to_string())?;

    let t0 = Instant::now();
    let mut score_sum = 0.0_f64;
    for _ in 0..iterations {
        let a = assess(&candidate, &profile, now);
        let r = rank(&candidate, &profile, now, "discovered", a.review_hold.as_deref());
        let _k = dedup_key(&candidate).unwrap();
        score_sum += r.score;
    }
    let domain_ms = t0.elapsed().as_secs_f64() * 1000.0;

    let t1 = Instant::now();
    let mut extracted_count = 0usize;
    for _ in 0..iterations {
        let c = extract_candidate("https://example.com/draw", html).unwrap();
        if c.minimum_age == Some(18) {
            extracted_count += 1;
        }
    }
    let extract_ms = t1.elapsed().as_secs_f64() * 1000.0;

    println!(
        "{}",
        serde_json::json!({
            "iterations": iterations,
            "assess_rank_dedup_ms": (domain_ms * 100.0).round() / 100.0,
            "assess_rank_dedup_us_per_iter": (domain_ms * 1000.0 / iterations as f64 * 100.0).round() / 100.0,
            "extract_ms": (extract_ms * 100.0).round() / 100.0,
            "extract_us_per_iter": (extract_ms * 1000.0 / iterations as f64 * 100.0).round() / 100.0,
            "checksum": score_sum.round() as i64 + extracted_count as i64,
        })
    );
    Ok(())
}

async fn connect_pg_from_env() -> Result<PgStore, String> {
    let db_url = env::var("GH_DATABASE_URL").map_err(|_| "GH_DATABASE_URL is not set")?;
    let profile_key = env::var("GH_PROFILE_KEY").map_err(|_| "GH_PROFILE_KEY is not set")?;
    PgStore::connect(&db_url, &profile_key)
        .await
        .map_err(|e| e.to_string())
}

async fn cmd_migrate() -> Result<(), String> {
    let store = connect_pg_from_env().await?;
    store.migrate().await.map_err(|e| e.to_string())?;
    println!("migrated");
    Ok(())
}

async fn cmd_health() -> Result<(), String> {
    let store = connect_pg_from_env().await?;
    let status = store
        .health_async(Utc::now())
        .await
        .map_err(|e| e.to_string())?;
    if !status.worker_healthy {
        return Err("Worker heartbeat is stale".to_string());
    }
    println!("healthy");
    Ok(())
}

async fn cmd_web(args: &[String]) -> Result<(), String> {
    let mut host = "0.0.0.0".to_string();
    let mut port: u16 = 8761;
    let mut use_memory = false;

    let mut i = 0;
    while i < args.len() {
        match args[i].as_str() {
            "--host" if i + 1 < args.len() => {
                host = args[i + 1].clone();
                i += 2;
            }
            "--port" if i + 1 < args.len() => {
                port = args[i + 1]
                    .parse::<u16>()
                    .map_err(|_| format!("Invalid port: {}", args[i + 1]))?;
                i += 2;
            }
            "--memory" => {
                use_memory = true;
                i += 1;
            }
            other => return Err(format!("Unknown web flag: {other}")),
        }
    }

    let api_token = env::var("GH_API_TOKEN").unwrap_or_default();
    let cookie_secure = env::var("GH_COOKIE_SECURE").unwrap_or_else(|_| "1".to_string()) != "0";
    let static_dir = env::var("GH_STATIC_DIR").ok().map(PathBuf::from);

    let backend = if use_memory {
        StoreBackend::memory()
    } else {
        let pg = connect_pg_from_env().await?;
        pg.migrate().await.map_err(|e| e.to_string())?;
        StoreBackend::from_postgres(pg)
    };

    let poller = HttpFeedPoller::production()?;
    let router = build_router(
        backend,
        poller,
        WebConfig {
            api_token,
            cookie_secure,
            static_dir,
        },
    )?;

    let addr: SocketAddr = format!("{host}:{port}")
        .parse()
        .map_err(|e| format!("Invalid bind address {host}:{port}: {e}"))?;
    let listener = tokio::net::TcpListener::bind(addr)
        .await
        .map_err(|e| format!("Bind {addr}: {e}"))?;
    eprintln!("gh-worker web listening on http://{addr}");
    axum::serve(listener, router)
        .with_graceful_shutdown(async {
            let _ = tokio::signal::ctrl_c().await;
        })
        .await
        .map_err(|e| format!("Server error: {e}"))
}

async fn cmd_worker(args: &[String]) -> Result<(), String> {
    let mut once = false;
    let mut interval_secs: u64 = 300;
    let mut i = 0;
    while i < args.len() {
        match args[i].as_str() {
            "--once" => {
                once = true;
                i += 1;
            }
            "--interval" if i + 1 < args.len() => {
                interval_secs = args[i + 1]
                    .parse::<u64>()
                    .map_err(|_| format!("Invalid interval: {}", args[i + 1]))?;
                i += 2;
            }
            other => return Err(format!("Unknown worker flag: {other}")),
        }
    }

    let mut store = connect_pg_from_env().await?;
    store.migrate().await.map_err(|e| e.to_string())?;
    let mut poller = HttpFeedPoller::production()?;
    let mut mail = NoopMailPoller;
    let mut notifier: Box<dyn Notifier> = match env::var("GH_NTFY_URL") {
        Ok(url) if !url.trim().is_empty() => {
            let public_url = env::var("GH_PUBLIC_URL").ok().filter(|s| !s.is_empty());
            Box::new(NtfyNotifier::new(url, public_url)?)
        }
        _ => Box::new(NoopNotifier),
    };

    loop {
        let detail = run_cycle(
            &mut store,
            &mut poller,
            &mut mail,
            notifier.as_mut(),
            Utc::now(),
        )
        .map_err(|e| e.to_string())?;
        println!("{}", serde_json::to_string(&detail).unwrap());
        if once {
            break;
        }
        tokio::select! {
            _ = tokio::time::sleep(StdDuration::from_secs(interval_secs.max(10))) => {}
            _ = tokio::signal::ctrl_c() => break,
        }
    }
    Ok(())
}

fn main() -> ExitCode {
    let args: Vec<String> = env::args().collect();
    let res: Result<(), String> = match args.get(1).map(String::as_str) {
        Some("--help" | "-h" | "help") => {
            println!("{USAGE}");
            return ExitCode::SUCCESS;
        }
        Some("web") => {
            let rt = tokio::runtime::Runtime::new().expect("tokio runtime");
            rt.block_on(cmd_web(&args[2..]))
        }
        Some("worker") => {
            let rt = tokio::runtime::Runtime::new().expect("tokio runtime");
            rt.block_on(cmd_worker(&args[2..]))
        }
        Some("migrate") => {
            let rt = tokio::runtime::Runtime::new().expect("tokio runtime");
            rt.block_on(cmd_migrate())
        }
        Some("health") => {
            let rt = tokio::runtime::Runtime::new().expect("tokio runtime");
            rt.block_on(cmd_health())
        }
        Some("assess") if args.len() >= 4 => (|| {
            let c = read_candidate(&args[2])?;
            let p = read_profile(&args[3])?;
            let now = parse_now(args.get(4))?;
            let out = assess(&c, &p, now);
            println!("{}", serde_json::to_string_pretty(&out).unwrap());
            Ok(())
        })(),
        Some("rank") if args.len() >= 4 => (|| {
            let c = read_candidate(&args[2])?;
            let p = read_profile(&args[3])?;
            let now = parse_now(args.get(4))?;
            let a = assess(&c, &p, now);
            let out = rank(&c, &p, now, "discovered", a.review_hold.as_deref());
            println!("{}", serde_json::to_string_pretty(&out).unwrap());
            Ok(())
        })(),
        Some("dedup") if args.len() >= 3 => (|| {
            let c = read_candidate(&args[2])?;
            let key = dedup_key(&c).map_err(|e| e.to_string())?;
            println!("{key}");
            Ok(())
        })(),
        Some("extract") if args.len() >= 4 => (|| {
            let html = fs::read_to_string(&args[3]).map_err(|e| format!("Read html: {e}"))?;
            let c = extract_candidate(&args[2], &html).map_err(|e| e.to_string())?;
            println!("{}", serde_json::to_string_pretty(&c).unwrap());
            Ok(())
        })(),
        Some("bench") => {
            let iters = args
                .get(2)
                .and_then(|s| s.parse::<usize>().ok())
                .unwrap_or(5000);
            run_bench(iters)
        }
        _ => {
            eprintln!("{USAGE}");
            return ExitCode::FAILURE;
        }
    };

    if let Err(err) = res {
        eprintln!("error: {err}");
        ExitCode::FAILURE
    } else {
        ExitCode::SUCCESS
    }
}
