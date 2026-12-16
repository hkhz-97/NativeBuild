//! Run the approved migration and test commands on one disposable cluster.
use crate::{services::postgres::Server, R};
use serde_json::{json, Value};
use std::fs;
use std::io::Read;
use std::path::Path;
use std::process::{Command, ExitStatus};
use std::time::Instant;

/// Only a reviewed development origin may reach the database tests.
pub fn test_origin() -> R<Option<String>> {
    let Some(value) = std::env::var_os("NATIVEBUILD_TEST_ORIGIN") else {
        return Ok(None);
    };
    let value = value.into_string().map_err(|_| "Invalid test origin")?;
    let (host, port) = value
        .strip_prefix("http://")
        .and_then(|s| s.rsplit_once(':'))
        .ok_or("Expected NATIVEBUILD_TEST_ORIGIN=http://HOST:PORT")?;
    if !matches!(host, "localhost" | "127.0.0.1" | "[::1]" | "lvh.me")
        || !port
            .parse::<u16>()
            .is_ok_and(|n| n != 0 && n.to_string() == port)
    {
        return Err("Expected a supported test host and an explicit port".into());
    }
    Ok(Some(value))
}

fn test_key() -> R<String> {
    // 32 bytes encoded as 42 full base64 digits and a final four bits.
    const ALPHABET: &[u8] = b"ABCDEFGHIJKLMNOPQRSTUVWXYZabcdefghijklmnopqrstuvwxyz0123456789+/";
    let mut random = [0; 43];
    fs::File::open("/dev/urandom")?.read_exact(&mut random)?;
    random[42] &= 0x3c;
    let mut key: String = random
        .iter()
        .map(|b| ALPHABET[(b & 63) as usize] as char)
        .collect();
    key.push('=');
    Ok(key)
}

// Use a fresh connection, independent of the migration process and its exit code.
const VERIFY: &str = r#"
import { Client } from "pg";
const db = new Client({connectionString: process.env.DATABASE_URL});
if (!db.host.startsWith("/") || db.host !== process.env.PGHOST)
  throw new Error("Expected the owned PostgreSQL socket");
await db.connect();
try {
  const { rows: [server] } = await db.query(
    "SELECT pg_backend_pid() AS pid, inet_server_addr() AS addr, current_setting('data_directory') AS dir"
  );
  if (server.pid !== db.processID || server.addr !== null || server.dir !== process.env.NATIVEBUILD_PGDATA)
    throw new Error("Unexpected PostgreSQL server");
  const { rows } = await db.query("SELECT name FROM public.schema_migrations");
  const names = new Set(rows.map(row => row.name));
  if (!JSON.parse(process.env.NATIVEBUILD_MIGRATIONS).every(name => names.has(name)))
    throw new Error("Missing SQL migration markers");
} finally {
  await db.end();
}
"#;

fn migrations(work: &Path) -> R<Vec<String>> {
    let dir = work.join("migrations");
    if !dir.symlink_metadata()?.is_dir() {
        return Err("Expected a local migrations directory".into());
    }
    let mut names = Vec::new();
    for file in fs::read_dir(dir)? {
        let file = file?;
        if file.path().extension().is_some_and(|ext| ext == "sql") {
            if !file.file_type()?.is_file() || file.metadata()?.len() == 0 {
                return Err("Expected nonempty regular SQL migrations".into());
            }
            names.push(
                file.file_name()
                    .into_string()
                    .map_err(|_| "Invalid SQL migration name")?,
            );
        }
    }
    if names.is_empty() {
        return Err("No SQL migrations found".into());
    }
    Ok(names)
}

#[derive(Default)]
pub struct TestSettings<'a> {
    pub origin: Option<&'a str>,
    pub threads: bool,
}

pub fn run(
    project: &Path,
    migrate: &mut Command,
    tests: &mut Command,
    settings: TestSettings<'_>,
    details: &mut Value,
    cancelled: impl Fn() -> R<bool>,
    mut execute: impl FnMut(&mut Command) -> R<Option<ExitStatus>>,
) -> R<Option<ExitStatus>> {
    let work = migrate
        .get_current_dir()
        .ok_or("Missing migration workspace")?;
    if tests.get_current_dir() != Some(work) {
        return Err("Migration and tests must share one workspace".into());
    }
    let names = migrations(work)?;
    let mut verify = crate::task::node_command(Path::new(migrate.get_program()), work);
    verify.args(["--input-type=module", "--eval", VERIFY]);
    let start = Instant::now();
    let server = Server::start(project, &cancelled);
    if cancelled()? {
        return Ok(None);
    }
    let mut server = server?;
    details["database_start_ms"] = json!(start.elapsed().as_millis());
    let result = (|| {
        server.configure_app(migrate)?;
        let start = Instant::now();
        let status = execute(migrate)?;
        details["migration_ms"] = json!(start.elapsed().as_millis());
        if !status.is_some_and(|s| s.success()) {
            return Ok(status);
        }
        if cancelled()? {
            return Ok(None);
        }
        details["migration_files"] = json!(names.len());
        server.configure_app(&mut verify)?;
        verify.env("NATIVEBUILD_MIGRATIONS", serde_json::to_string(&names)?);
        let start = Instant::now();
        let status = execute(&mut verify)?;
        details["migration_verify_ms"] = json!(start.elapsed().as_millis());
        if !status.is_some_and(|s| s.success()) {
            return Ok(status);
        }
        if cancelled()? {
            return Ok(None);
        }
        details["verified_migrations"] = json!(names.len());
        server.configure_app(tests)?;
        if let Some(origin) = settings.origin {
            tests.env("APP_URL", origin);
        }
        tests.env("INTEGRATIONS_ENC_KEY", test_key()?);
        if settings.threads {
            super::app_vitest::configure_threads(tests)?;
        }
        let start = Instant::now();
        let result = execute(tests);
        details["vitest_ms"] = json!(start.elapsed().as_millis());
        result
    })();
    let start = Instant::now();
    server.stop()?;
    details["database_stop_ms"] = json!(start.elapsed().as_millis());
    result
}

#[cfg(test)]
mod tests {
    use super::*;
    use std::os::unix::fs::symlink;

    #[test]
    fn requires_regular_migrations() -> R<()> {
        let project = tempfile::tempdir()?;
        let root = project.path();
        let dir = root.join("migrations");
        fs::create_dir(&dir)?;
        assert!(migrations(root).is_err());
        fs::write(dir.join("001.sql"), "")?;
        assert!(migrations(root).is_err());
        fs::write(dir.join("001.sql"), "SELECT 1")?;
        assert_eq!(migrations(root)?, ["001.sql"]);
        symlink("001.sql", dir.join("002.sql"))?;
        assert!(migrations(root).is_err());
        Ok(())
    }

    #[test]
    #[ignore = "requires PostgreSQL 18, Node and npm ci in fixtures/postgres-suite"]
    fn socket_migration_and_vitest_share_only_the_owned_cluster() -> R<()> {
        let project = tempfile::tempdir_in("fixtures/postgres-suite")?;
        let work = project.path().canonicalize()?;
        fs::create_dir(work.join("migrations"))?;
        fs::create_dir(work.join("scripts"))?;
        fs::create_dir(work.join(".nativebuild"))?;
        fs::write(
            work.join("migrations/001.sql"),
            "CREATE TABLE schema_migrations (name text PRIMARY KEY); CREATE TABLE example (id int)",
        )?;
        fs::write(
            work.join("migrations/002.sql"),
            "INSERT INTO example VALUES (42)",
        )?;
        fs::write(
            work.join("scripts/migrate.mjs"),
            r#"
          import { Client } from "pg";
          import { readFileSync } from "node:fs";
          const db = new Client({connectionString: process.env.MIGRATION_DATABASE_URL});
          await db.connect();
          for (const name of ["001.sql", "002.sql"]) {
            await db.query(readFileSync("migrations/" + name, "utf8"));
            await db.query("INSERT INTO schema_migrations VALUES ($1)", [name]);
          }
          await db.end();
        "#,
        )?;
        fs::write(
            work.join("app.test.mjs"),
            r#"
          import { Client } from "pg";
          import { test, expect } from "vitest";
          test("owned socket", async () => {
            const db = new Client({connectionString: process.env.DATABASE_URL});
            expect(db.host).toBe(process.env.PGHOST);
            expect(process.env.APP_URL).toBe("http://localhost:7000");
            expect(Buffer.from(process.env.INTEGRATIONS_ENC_KEY, "base64")).toHaveLength(32);
            expect(process.env.UNRELATED).toBeUndefined();
            expect(process.env.NODE_COMPILE_CACHE).toBe(process.cwd() + "/.nativebuild/node-compile");
            await db.connect();
            try {
              const {rows} = await db.query("SELECT id, inet_server_addr() AS host, current_setting('data_directory') AS dir FROM example");
              expect(rows).toEqual([{id:42, host:null, dir:process.env.NATIVEBUILD_PGDATA}]);
            } finally { await db.end(); }
          });
        "#,
        )?;
        let node = crate::detect::tool("node", &work).ok_or("Missing node")?;
        let command = || {
            let mut cmd = Command::new(&node);
            cmd.current_dir(&work)
                .env("HOME", &work)
                .env("TMPDIR", &work)
                .env("PATH", node.parent().unwrap())
                .env("UNRELATED", "discard");
            cmd
        };
        let mut details = json!({});
        let status = run(
            &work,
            command().arg("scripts/migrate.mjs"),
            command().args(["../node_modules/vitest/vitest.mjs", "run", "--maxWorkers=1"]),
            TestSettings {
                origin: Some("http://localhost:7000"),
                threads: true,
            },
            &mut details,
            || Ok(false),
            |cmd| Ok(Some(cmd.status()?)),
        )?;
        assert!(status.is_some_and(|s| s.success()));
        assert_eq!(details["migration_files"], 2);
        assert_eq!(details["verified_migrations"], 2);

        let cache = work.join(".nativebuild/node-compile");
        fs::remove_dir_all(&cache)?;
        fs::write(
            work.join("scripts/seed.mjs"),
            r#"import "./migrate.mjs";
               import { symlinkSync } from "node:fs";
               symlinkSync("../scripts", ".nativebuild/node-compile");"#,
        )?;
        let mut seeded = json!({});
        let result = run(
            &work,
            command().arg("scripts/seed.mjs"),
            &mut command(),
            TestSettings {
                origin: None,
                threads: true,
            },
            &mut seeded,
            || Ok(false),
            |cmd| Ok(Some(cmd.status()?)),
        );
        assert!(result.is_err());
        assert_eq!(seeded["verified_migrations"], 2);
        assert!(seeded["vitest_ms"].is_null());
        assert!(cache.is_symlink());
        fs::remove_file(&cache)?;

        // A successful migration exit and the right row count do not prove every file ran.
        fs::write(
            work.join("migrations/002.sql"),
            "UPDATE schema_migrations SET name = 'other.sql'; INSERT INTO example VALUES (42)",
        )?;
        let mut calls = 0;
        let mut failed = json!({});
        let status = run(
            &work,
            command().arg("scripts/migrate.mjs"),
            &mut command(),
            TestSettings::default(),
            &mut failed,
            || Ok(false),
            |cmd| {
                calls += 1;
                assert!(
                    calls <= 2,
                    "Tests must not run with an unverified migration"
                );
                Ok(Some(cmd.status()?))
            },
        )?;
        assert!(status.is_some_and(|s| !s.success()));
        assert_eq!(calls, 2);
        assert!(failed["verified_migrations"].is_null());
        let mut calls = 0;
        let result = run(
            &work,
            &mut command(),
            &mut command(),
            TestSettings::default(),
            &mut json!({}),
            || Ok(false),
            |_| {
                calls += 1;
                Ok(None)
            },
        )?;
        assert!(result.is_none());
        assert_eq!(calls, 1);
        Ok(())
    }
}
