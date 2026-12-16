use serde_json::Value;
use std::{
    fs,
    net::TcpListener,
    process::{Command, Output},
};
use tempfile::{tempdir, TempDir};

const WEB: &str = r#"
import { writeFileSync } from 'node:fs';
writeFileSync(MARKER, 'loaded');
const mode = 'MODE';
export function createApp(db) {
  if (mode === 'directory') process.env.DATA_DIR = '/';
  if (mode === 'foreign') globalThis.fetch = async () => new Response('someone else');
  if (mode === 'early-exit') process.exit(0);
  return (req, res) => {
    if (req.method === 'POST') {
      writeFileSync(MARKER, 'posted');
      db.exec('INSERT INTO visits VALUES (1)');
      return res.end('saved');
    }
    if (mode === 'redirect' && req.url === '/page') {
      res.writeHead(302, { location: '/ok' });
      return res.end();
    }
    if (req.headers['x-role'] !== 'reader') res.statusCode = 403;
    res.end(mode === 'missing' ? 'unrelated' : 'visible');
  };
}
export async function journey({request, db}) {
  if (mode === 'transaction') db.exec('BEGIN');
  db.exec('CREATE TABLE visits (id INTEGER PRIMARY KEY)');
  const reply = await request('/save', {method:'POST', role:'reader', body:{id:1}});
  if (mode === 'journey' || reply.status !== 200 || reply.text !== 'saved')
    throw new Error('journey failed');
  return {visits:db.prepare('SELECT COUNT(*) AS n FROM visits').get().n};
}
export function routes(db) {
  if (mode === 'empty') return [];
  return [{path:'/page', role:mode === 'role' ? 'guest' : 'reader', status:200, contains:'visible'}];
}
"#;

struct App(TempDir);

impl App {
    fn new(mode: &str) -> Self {
        let home = tempdir().unwrap();
        let root = home.path().join("app");
        fs::create_dir(&root).unwrap();
        fs::write(
            root.join("package.json"),
            r#"{"nativebuild":{"sqlite":"web.mjs"}}"#,
        )
        .unwrap();
        let pin = Command::new("node")
            .args(["-p", "process.versions.node"])
            .output()
            .unwrap();
        assert!(pin.status.success());
        fs::write(root.join(".node-version"), pin.stdout).unwrap();
        let marker = serde_json::to_string(&home.path().join("loaded")).unwrap();
        fs::write(
            root.join("web.mjs"),
            WEB.replace("MODE", mode).replace("MARKER", &marker),
        )
        .unwrap();
        Self(home)
    }

    fn execute(&self, action: &str, task: &str, args: &[&str]) -> Output {
        let cli = |command: &str| {
            let mut cmd = Command::new(env!("CARGO_BIN_EXE_nativebuild"));
            cmd.env("NATIVEBUILD_HOME", self.0.path().join("state"))
                .arg(command)
                .arg(self.0.path().join("app"));
            cmd
        };
        let report = cli("inspect").output().unwrap();
        assert!(report.status.success(), "{report:?}");
        let info: Value = serde_json::from_slice(&report.stdout).unwrap();
        let token = info["tasks"][task]["approval"]
            .as_str()
            .expect("SQLite task missing");
        cli(action)
            .args([task, "--approve", token])
            .args(args)
            .output()
            .unwrap()
    }
}

#[test]
fn verify_checks_the_journey_and_every_route() {
    for mode in [
        "ok",
        "empty",
        "role",
        "redirect",
        "missing",
        "journey",
        "transaction",
        "early-exit",
    ] {
        let out = App::new(mode).execute("run", "verify", &[]);
        let ok = mode == "ok";
        assert_eq!(out.status.success(), ok, "{mode}: {out:?}");
        let events: Vec<Value> = serde_json::Deserializer::from_slice(&out.stdout)
            .into_iter()
            .collect::<Result<_, _>>()
            .unwrap();
        assert_eq!(events.len(), 2, "{mode}: {out:?}");
        assert_eq!(events[0]["status"], "running");
        assert_eq!(
            events[1]["status"],
            if ok { "passed" } else { "failed" },
            "{mode}"
        );
        assert_eq!(events[0]["run_id"], events[1]["run_id"]);
        assert_eq!(events[1]["checks"]["full"], events[1]["status"]);
        assert_eq!(events[1]["checks"]["linux"], "pending");
        assert!(ok || !out.stderr.is_empty(), "{mode}: missing diagnostic");
    }
}

#[test]
fn identity_and_data_directory_are_checked_before_writes() {
    for (mode, reason) in [
        ("directory", "Unexpected DATA_DIR"),
        ("foreign", "Unexpected preview server"),
    ] {
        let app = App::new(mode);
        let out = app.execute("run", "journey", &[]);
        assert!(!out.status.success());
        assert!(
            String::from_utf8_lossy(&out.stderr).contains(reason),
            "{out:?}"
        );
        assert_eq!(
            fs::read_to_string(app.0.path().join("loaded")).unwrap(),
            "loaded"
        );
    }
}

#[test]
fn occupied_port_never_receives_a_connection() {
    let app = App::new("ok");
    let listener = TcpListener::bind("127.0.0.1:0").unwrap();
    let port = listener.local_addr().unwrap().port().to_string();
    listener.set_nonblocking(true).unwrap();
    std::thread::scope(|s| {
        let run = s.spawn(|| app.execute("run", "verify", &["--port", &port]));
        loop {
            let done = run.is_finished();
            assert_eq!(
                listener.accept().unwrap_err().kind(),
                std::io::ErrorKind::WouldBlock
            );
            if done {
                break;
            }
            std::thread::sleep(std::time::Duration::from_millis(5));
        }
        let out = run.join().unwrap();
        assert!(!out.status.success() && !out.stderr.is_empty(), "{out:?}");
    });
}

#[test]
fn node_mismatch_and_bench_refuse_to_load_the_app() {
    let app = App::new("ok");
    for task in ["journey", "verify", "preview"] {
        let out = app.execute("bench", task, &["--runs", "1"]);
        assert!(!out.status.success() && !out.stderr.is_empty(), "{out:?}");
    }
    fs::write(app.0.path().join("app/.node-version"), "999.0.0").unwrap();
    let out = app.execute("run", "verify", &[]);
    assert!(!out.status.success() && !out.stderr.is_empty(), "{out:?}");
    assert!(!app.0.path().join("loaded").exists());
}

#[test]
fn cancelling_during_a_journey_removes_only_the_disposable_database() {
    use sha2::{Digest, Sha256};
    use std::{
        io::{BufRead, BufReader},
        process::Stdio,
    };
    let app = App::new("ok");
    let root = app.0.path().join("app");
    let state = app.0.path().join("state");
    let sentinel = root.join("existing.db");
    rusqlite::Connection::open(&sentinel)
        .unwrap()
        .execute_batch("CREATE TABLE books(title); INSERT INTO books VALUES ('original');")
        .unwrap();
    let before = Sha256::digest(fs::read(&sentinel).unwrap());
    assert!(app.execute("run", "journey", &[]).status.success());
    let module = root.join("web.mjs");
    let source = fs::read_to_string(&module).unwrap();
    fs::write(
        &module,
        source.replace(
            "return {visits:",
            r#"
    console.error('database=' + db.location());
    await new Promise(resolve => setTimeout(resolve, 6000));
    return {visits:"#,
        ),
    )
    .unwrap();
    let cli = || {
        let mut cmd = Command::new(env!("CARGO_BIN_EXE_nativebuild"));
        cmd.env("NATIVEBUILD_HOME", &state).env("DATA_DIR", &root);
        cmd
    };
    let report: Value =
        serde_json::from_slice(&cli().arg("inspect").arg(&root).output().unwrap().stdout).unwrap();
    let approval = report["tasks"]["journey"]["approval"].as_str().unwrap();
    let mut child = cli()
        .arg("run")
        .arg(&root)
        .args(["journey", "--approve", approval])
        .stdout(Stdio::piped())
        .stderr(Stdio::piped())
        .spawn()
        .unwrap();
    let mut events = BufReader::new(child.stdout.take().unwrap()).lines();
    let event: Value = serde_json::from_str(&events.next().unwrap().unwrap()).unwrap();
    let db = BufReader::new(child.stderr.take().unwrap())
        .lines()
        .map_while(Result::ok)
        .find_map(|s| s.strip_prefix("database=").map(std::path::PathBuf::from))
        .unwrap();
    assert!(db.is_file() && !db.starts_with(root.canonicalize().unwrap()));
    assert!(cli()
        .arg("stop")
        .arg(event["run_id"].to_string())
        .output()
        .unwrap()
        .status
        .success());
    assert_eq!(child.wait().unwrap().code(), Some(130));
    let end: Value = serde_json::from_str(&events.next().unwrap().unwrap()).unwrap();
    assert_eq!(end["checks"]["database"], "cancelled");
    assert!(!db.parent().unwrap().exists());
    assert_eq!(Sha256::digest(fs::read(&sentinel).unwrap()), before);
}
