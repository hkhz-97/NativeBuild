//! Installed command semantics that Clap cannot infer. Effects describe what
//! any supported invocation may do. The CLI still validates each invocation.
use crate::node::app::{FILES_IN_PLACE_TASK, NATIVE_IMPORTS_TASK, PREFLIGHT_TASK};
use serde::Serialize;
use serde_json::Value;
use std::collections::BTreeMap;

#[derive(Serialize)]
struct Entry {
    category: &'static str,
    effects: &'static [&'static str],
    task_families: &'static [&'static str],
    rules: Vec<&'static str>,
    ranges: BTreeMap<&'static str, [String; 2]>,
}

impl Entry {
    fn new(category: &'static str, effects: &'static [&'static str]) -> Self {
        Self {
            category,
            effects,
            task_families: &[],
            rules: Vec::new(),
            ranges: BTreeMap::new(),
        }
    }

    fn tasks(mut self, tasks: &'static [&'static str]) -> Self {
        self.task_families = tasks;
        self
    }

    fn rule(mut self, rule: &'static str) -> Self {
        self.rules.push(rule);
        self
    }

    fn range(mut self, key: &'static str, min: i64, max: impl Into<i64>) -> Self {
        // Preserve full-width IDs in clients that parse JSON numbers as doubles.
        self.ranges
            .insert(key, [min.to_string(), max.into().to_string()]);
        self
    }

    fn scheduled(self) -> Self {
        self.range("--queue-timeout", 1, u32::MAX)
            .rule("--priority, --queue-timeout and --no-wait require an enabled scheduler.")
            .rule("--no-wait excludes --queue-timeout.")
            .rule("--priority requires fair scheduling and cannot exceed scheduler.max_priority.")
    }

    fn image_options(self) -> Self {
        self.rule("PLATFORM must be linux/arm64 or linux/amd64.")
            .rule("Delegation requires --mode auto and --worker. Either --pull or --no-cache forces the worker path.")
            .rule("Apple delegation requires linux/arm64 and excludes --socket. Docker and BuildKit delegation require an absolute Unix --socket.")
    }

    fn compose_options(self) -> Self {
        self.rule("Repeat --file in merge order to disable file discovery. Explicit --env-file paths replace automatic .env loading.")
            .rule("--service includes dependencies. Repeat --profile to combine profiles or pass '*' for all.")
    }

    fn stack(self) -> Self {
        self.compose_options()
            .range("--workers", 1, 8)
            .rule("Omit --approve for review. Applying changes requires the exact operation digest.")
            .rule("Each selected service needs a digest-pinned image with a local ARM64 --layout SERVICE=PATH.")
            .rule("Set pull_policy to never and use only an internal default network.")
            .rule("--job excludes health checks and published ports. Use --health-port SERVICE=PORT with ports from 1 to 65535.")
            .rule("Use service_completed_successfully for jobs. For services, service_healthy requires a health port.")
            .rule("Each named /data volume requires a matching --volume-format NAME=FORMAT and exclusive use by one service.")
    }

    fn service_options(self) -> Self {
        self.range("--health-port", 1, u16::MAX)
            .rule("--alias and --publish require --network project. Use up to 31 distinct lowercase aliases.")
            .rule("Publish unique host and guest TCP ports from 2 to 65535 on IPv4 loopback only.")
            .rule("--volume and --data-format must match an existing checkout volume. --source mounts a checkout subdirectory read-only.")
            .rule("Starting with --reserve, --publish or --volume requires scheduling. Together they allow up to 64 distinct reservations.")
            .rule("Use --reserve with port:N, database, volume:NAME or named:NAME.")
    }
}

pub(super) const PROJECT_FAMILIES: &[&str] = &[
    "check",
    "typecheck",
    "typecheck-fast",
    "lint",
    "knip",
    "fast",
    "full",
    "test",
    "integration",
    "build",
    "verify",
    PREFLIGHT_TASK,
    "preview",
    "journey",
];

pub(super) const TEST_TASKS: &[&str] = &[
    "test",
    "test-threads",
    "test-affected",
    "test-files",
    "test-in-place",
    "test-in-place-compile-cache",
    "test-in-place-compile-cache-threads",
    FILES_IN_PLACE_TASK,
    NATIVE_IMPORTS_TASK,
    "integration",
    "integration-threads",
];

const EXECUTION: &[&str] = &[
    "read_project",
    "run_project_code",
    "write_state",
    "write_checkout",
    "use_scheduler",
    "start_database",
    "install_dependencies",
    "network",
    "bind_loopback",
    "read_stdin",
];

fn session(task: &'static [&'static str]) -> Entry {
    Entry::new("session", &[
        "read_project", "read_stdin", "run_project_code", "write_checkout",
        "write_state", "use_scheduler", "retain_process",
    ])
        .tasks(task)
        .range("--workers", 1, 4)
        .range("--idle-seconds", 1, 300)
        .scheduled()
        .rule("Send inspect, run DIGEST or quit on stdin. Each run requires the latest unused session approval. One-shot approvals are invalid.")
}

// Clap exposes conflicts via reflection, but not conditional requirements.
// Use parser argument IDs here, including the flattened image options group.
pub(super) fn requires(path: &str, id: &str) -> &'static [&'static str] {
    match (path, id) {
        ("build", "platform") => &["output"],
        ("build", "output" | "target" | "mode" | "worker" | "socket" | "pull" | "no_cache") => {
            &["platform"]
        }
        ("inspect", "worker" | "check_plan") => &["containers"],
        ("test", "compile_cache") => &["in_place"],
        ("test", "native_imports") => &["in_place", "compile_cache", "threads"],
        ("test-session", "file") => &["isolated"],
        ("storage", "clean") => &["approve"],
        ("storage", "approve") => &["clean"],
        ("verify-session", "native_imports") => &["threads"],
        ("verify-session", "prime_vitest") => &["share_typescript", "threads", "native_imports"],
        ("container plan", "service") => &["project"],
        ("container plan", "project" | "reserve" | "health_port") => &["service"],
        ("container start", "reserve" | "health_port") => &["image"],
        ("container plan" | "container start", "alias" | "publish") => &["network"],
        ("container plan" | "container start", "volume") => &["data_format"],
        ("container plan" | "container start", "data_format") => &["volume"],
        _ => &[],
    }
}

pub(super) fn session_modes(path: &str) -> Option<Value> {
    use serde_json::json;
    Some(match path {
        "test-session" => json!({
            "in-place": [],
            "isolated": ["isolated"],
            "isolated-files": ["isolated", "file"],
        }),
        "preflight-session" => json!({"in-place": []}),
        "verify-session" => json!({
            "stock": [],
            "shared": ["share_typescript"],
            "threads": ["threads"],
            "shared-threads": ["share_typescript", "threads"],
            "native": ["threads", "native_imports"],
            "shared-native": ["share_typescript", "threads", "native_imports"],
            "primed": ["share_typescript", "threads", "native_imports", "prime_vitest"],
        }),
        _ => return None,
    })
}

pub(super) fn describe(path: &str) -> Option<Value> {
    let entry = match path {
        "" => Entry::new("local_admin", &["read_metadata"]),
        "mcp" => Entry::new("local_admin", &["read_metadata", "read_project", "read_state", "read_tool_identity", "read_stdin"])
            .rule("Host startup only. Each --root authorizes one canonical checkout for read-only discovery."),
        "agent" => Entry::new("local_admin", &["read_metadata"]).rule("Choose a subcommand."),
        "agent status" => Entry::new("local_admin", &["read_state", "read_client_profile", "read_tool_identity"])
            .rule("Runs only the capabilities command of each recorded binary."),
        "agent install" | "agent upgrade" | "agent uninstall" =>
            Entry::new("local_admin", &["read_state", "write_state", "read_client_profile", "write_client_profile", "read_tool_identity"])
                .rule("Without --approve this is a dry run. The digest covers every file and configuration entry.")
                .rule("Grants no project trust, approval channel or permission to run code."),
        "mode" => Entry::new("local_admin", &["read_state", "write_state"])
            .rule("Only a person at a terminal can choose checks or bypass. No MCP tool can change it."),
        "approve" => Entry::new("local_admin", &["read_stdin", "read_state", "write_state"])
            .rule("Needs a person at a terminal. Each answer allows or refuses one request.")
            .rule("Agents must never start or answer it."),
        "capabilities" => Entry::new("local_admin", &["read_metadata"])
            .rule("--json is required. Installed features do not establish project eligibility or approval."),
        "compose" | "scheduler" | "container" | "container volume" =>
            Entry::new("group", &["read_metadata"]).rule("Choose a subcommand."),

        "index" => Entry::new("discovery", &["read_project", "watch_files"])
            .tasks(&["test"])
            .rule("Use project-relative --changed paths. --watch streams advisory suggestions without executing tests."),
        "doctor" => Entry::new("discovery", &["read_project", "run_version_probes"])
            .rule("Version checks can execute installed tools without installing dependencies."),
        "inspect" => Entry::new("discovery", &["read_project", "read_tool_identity"])
            .tasks(PROJECT_FAMILIES)
            .range("--workers", 1, 4)
            .range("--repeat", 2, 16)
            .rule("--repeat and --workers bind v1 workflow approvals. Choose at most one and omit both with --containers.")
            .rule("--worker and --check-plan require --containers. The supplied digest must match the offline review."),
        "history" => Entry::new("history", &["read_state", "write_state", "recover_queue"]),
        "stop" => Entry::new("control", &["write_state", "recover_queue", "stop_process_group"])
            .range("run_id", i64::MIN, i64::MAX)
            .rule("Target an active run ID. Use queue cancel for a waiting request."),

        "queue" => Entry::new("queue", &["read_state", "write_state", "recover_queue", "stream_snapshots"])
            .rule("--watch applies only to listings. --json also applies to queue subcommands."),
        "queue explain" => Entry::new("queue", &["read_state"])
            .range("request_id", 1, i64::MAX),
        "queue cancel" => Entry::new("control", &["write_state", "cancel_request"])
            .range("request_id", 1, i64::MAX)
            .rule("Only waiting requests can be cancelled. The reply is always JSON."),
        "queue pause" => Entry::new("control", &["write_state", "pause_queue"])
            .rule("Pausing blocks new admissions across projects and leaves active work running."),
        "queue resume" => Entry::new("control", &["write_state", "resume_queue"]),
        "queue priority" => Entry::new("control", &["write_state", "change_priority"])
            .range("request_id", 1, i64::MAX)
            .rule("Only waiting requests under fair scheduling can change priority within both saved and current machine limits."),

        "scheduler status" | "scheduler doctor" => Entry::new("scheduler", &["read_project", "read_state"]),
        "scheduler config" => Entry::new("scheduler", &["read_project", "read_state"])
            .range("--workers", 1, 4)
            .rule("--task resolves policy for a known task or variant without checking project eligibility.")
            .rule("--workers applies to test, fast, full, integration and verify families within the resolved limits.")
            .rule("--priority cannot exceed scheduler.max_priority."),
        "scheduler rebalance" => Entry::new("scheduler", &["read_stdin"])
            .rule("Supply one version 1 JSON plan of at most 1 MiB on stdin.")
            .rule("Only matching successful history can change ordinary worker assignments. Serial lanes stay fixed and the projected time must improve."),

        "run" => Entry::new("execution", EXECUTION)
            .tasks(PROJECT_FAMILIES)
            .scheduled()
            .range("--port", 0, u16::MAX)
            .range("--workers", 1, 4)
            .rule("Use the inspected task approval. Only preflight-in-place accepts --approve - for inline review.")
            .rule("--file is required for test-files and test-files-in-place-compile-cache-threads and excluded for other tasks.")
            .rule("--changed is optional for fast and required for test-affected. Use project-relative paths.")
            .rule("--port requires a SQLite task. --incremental requires tsc --noEmit.")
            .rule("--workers requires an application test stage, fast, full or a v1 workflow."),
        "test" => Entry::new("execution", EXECUTION)
            .tasks(TEST_TASKS)
            .scheduled()
            .range("--workers", 1, 4)
            .rule("Use the approval for the selected variant. Only --in-place accepts --approve - for inline review.")
            .rule("Use --file alone or with --in-place --compile-cache --threads. File selection excludes --native-imports.")
            .rule("--affected excludes --integration, --threads, --file and --in-place. Integration excludes file selection and in-place execution.")
            .rule("--compile-cache requires --in-place. In-place threads require --compile-cache.")
            .rule("--native-imports requires --in-place --compile-cache --threads and a separate approval."),
        "verify" => Entry::new("execution", EXECUTION)
            .tasks(&["verify", "verify-in-place", "verify-threads"])
            .scheduled()
            .range("--workers", 1, 4)
            .range("--repeat", 2, 16)
            .rule("--repeat requires a v1 workflow and excludes --threads, --workers and --in-place.")
            .rule("--in-place requires verify-in-place approval and excludes --threads.")
            .rule("--approve - requires a v1 workflow without --threads or --in-place. Match the reviewed worker or repeat setting."),

        "test-session" => session(&["test-in-place-compile-cache-threads", "test", "test-files"])
            .rule("The default retains a Vitest host in the checkout. --isolated runs a fresh process on each private snapshot and reuses verified dependencies.")
            .rule("Repeat --file with --isolated to fix the exact file selection for this session. Its approval is separate from the full suite."),
        "preflight-session" => session(&[PREFLIGHT_TASK]),
        "verify-session" => session(&["verify-in-place"])
            .rule("--native-imports requires --threads.")
            .rule("--prime-vitest requires --share-typescript --threads --native-imports. Installed Vitest code may run before type checking succeeds. Scheduled requests skip priming."),

        "watch" => Entry::new("execution", &["read_project", "watch_files", "run_project_code", "write_state", "use_scheduler"])
            .tasks(&["check", "test", "typecheck", "fast"])
            .scheduled()
            .rule("Choose a watchable syntax or type check without installation, or a cache-only fast task.")
            .rule("--incremental applies to the first watcher and requires tsc --noEmit.")
            .rule("Use --also PROJECT TASK DIGEST once for a different project with independent approval. It excludes --no-wait."),
        "bench" => Entry::new("execution", &["read_project", "run_project_code", "write_state", "use_scheduler"])
            .tasks(&["check", "test", "typecheck"])
            .scheduled()
            .range("--runs", 1, 100)
            .rule("Only approved syntax or type checks without installation can be benchmarked."),

        "explain" => Entry::new("planning", &["read_project", "read_tool_identity"])
            .tasks(&["image"])
            .image_options(),
        "verify-image" => Entry::new("image", &["read_image"])
            .tasks(&["image"])
            .rule("Use a single-platform OCI layout or tar archive matching linux/arm64 or linux/amd64."),
        "storage" => Entry::new("local_admin", &["read_state", "write_state"])
            .rule("Removes only one idle Next.js compiler cache after review. Runs, exports, volumes and backups stay."),
        "pull" => Entry::new("local_admin", &["network", "read_credentials", "write_image"])
            .rule("Without --approve this contacts the registry and prints a review. It writes no image."),
        "push" => Entry::new("local_admin", &["network", "read_credentials", "read_image", "publish_image"])
            .rule("Without --approve this contacts the registry and prints a review. It uploads nothing."),
        "build" => Entry::new("execution", &[
            "read_project", "run_project_code", "write_state", "write_checkout", "use_scheduler",
            "install_dependencies", "write_image", "contact_worker", "start_vm", "network",
        ])
            .tasks(&["build", "build-reuse", "build-reuse-compiler", "build-in-place", "image"])
            .scheduled()
            .image_options()
            .rule("Project builds require the matching inspect approval. Choose at most one of --reuse, --reuse-compiler and --in-place.")
            .rule("Image builds require PLATFORM and OUTPUT together and exclude project variants. Use a new output directory outside the context.")
            .rule("--target, --mode, --worker, --socket, --pull and --no-cache apply only to image builds.")
            .rule("Delegated image builds require the exact explain approval. Omit --approve for static image builds."),

        "compose plan" => Entry::new("planning", &["read_project", "read_env_files"])
            .compose_options(),
        "compose start" => Entry::new("local_admin", &[
            "read_project", "read_env_files", "network", "query_runtime", "write_state", "download_runtime",
            "start_vm", "run_guest_code", "start_service", "stop_service", "remove_service",
            "project_network", "bind_loopback", "write_volume",
        ])
            .compose_options()
            .rule("Development only. Pulls images by tag and gives guests outbound network access. Asks at a terminal, otherwise prints a review unless --approve matches."),
        "compose stop" => Entry::new("local_admin", &["query_runtime", "read_state", "write_state", "stop_service", "remove_service", "delete_volume"])
            .rule("Touches only what compose start created for this project. --delete-volumes needs its own answer or digest."),
        "compose status" => Entry::new("local_admin", &["query_runtime", "read_state"]),
        "compose recover" => Entry::new("stack", &[
            "read_state", "query_runtime", "write_state", "use_scheduler", "stop_service", "remove_service",
            "start_service", "start_vm", "run_guest_code", "project_network", "bind_loopback",
        ])
            .rule("Omit --approve to inspect an interrupted replacement. The recovery digest authorizes retiring the old service or restoring it, including a restart when needed."),
        "up" => Entry::new("stack", &[
            "read_project", "read_env_files", "read_image", "query_runtime", "use_scheduler",
            "write_state", "start_vm", "download_runtime", "run_guest_code", "start_service", "stop_service",
            "remove_service", "project_network", "bind_loopback", "write_volume",
        ])
            .stack()
            .rule("--replace targets one changed, healthy service with unchanged bindings, no dependents and no writable volume. Jobs cannot be replaced."),
        "down" => Entry::new("stack", &[
            "read_project", "read_env_files", "read_image", "query_runtime", "write_state",
            "stop_service", "remove_service", "project_network",
        ])
            .stack()
            .rule("--replace is unavailable on down. Approved removal follows reverse dependency order and retains named volumes."),

        "container plan" => Entry::new("planning", &["read_image", "read_tool_identity", "read_project", "read_volume"])
            .service_options()
            .rule("Use Apple with linux/arm64 and a local LAYOUT@sha256:DIGEST using 64 lowercase hex digits.")
            .rule("Supply --service and --project together or omit both for a one-shot plan.")
            .rule("--health-port, --reserve, --network, --volume and --source require service scope."),
        "container run" => Entry::new("execution", &[
            "read_image", "use_scheduler", "write_state", "start_vm", "run_guest_code",
            "download_runtime", "remove_temporary_resources",
        ])
            .scheduled()
            .rule("Use Apple with linux/arm64 and a local LAYOUT@sha256:DIGEST using 64 lowercase hex digits.")
            .rule("--approve must match the one-shot container plan for the exact manifest and runtime."),
        "container start" => Entry::new("service", &[
            "read_image", "use_scheduler", "write_state", "start_vm", "run_guest_code",
            "download_runtime", "start_service", "project_network", "bind_loopback", "write_volume",
        ])
            .scheduled()
            .service_options()
            .rule("--approve must match the service plan. First start requires --image. Omit it to reconnect with saved settings.")
            .rule("--health-port, --reserve, --network, --volume and --source require --image and must match the plan."),
        "container restart" => Entry::new("service", &[
            "use_scheduler", "write_state", "stop_service", "start_service", "start_vm",
            "run_guest_code", "project_network", "bind_loopback", "write_volume",
        ])
            .scheduled()
            .rule("--approve must match the existing service and its saved settings."),
        "container stop" => Entry::new("service", &["query_runtime", "write_state", "stop_service"])
            .rule("A stack member must have no dependents. Stopping retains the instance."),
        "container rm" => Entry::new("service", &["query_runtime", "write_state", "remove_service", "remove_image_tag"])
            .rule("Only an owned, stopped service with matching --approve can be removed. A stack member must have no dependents."),
        "container ps" => Entry::new("service", &["query_runtime", "read_state", "write_state", "run_health_probe", "reconcile_services"]),
        "container inventory" => Entry::new("local_admin", &["read_state"])
            .rule("Saved state only. Use container ps for a live check."),
        "container usage" => Entry::new("local_admin", &["query_runtime", "read_state"])
            .rule("One sample per running guest. Reads no other container."),
        "container resolve" => Entry::new("service", &["query_runtime", "read_state", "write_state", "run_health_probe"])
            .rule("Resolve a healthy service or alias on the checkout network."),
        "container endpoint" => Entry::new("service", &["query_runtime", "read_state", "write_state", "run_health_probe"])
            .range("guest_port", 1, u16::MAX)
            .rule("The healthy service must publish the requested guest TCP port."),
        "container logs" => Entry::new("service", &["query_runtime", "read_state", "lock_registry", "read_logs"])
            .range("--tail", 1, 200),
        "container exec-plan" => Entry::new("planning", &["query_runtime", "read_state", "lock_registry"])
            .rule("Place the guest executable and arguments after --. The live service generation, command and --interactive setting are bound to approval."),
        "container exec" => Entry::new("execution", &["query_runtime", "read_state", "lock_registry", "read_stdin", "run_guest_code", "write_volume"])
            .rule("Place the guest executable and arguments after --. Match the exec-plan digest for the live service generation, command and --interactive setting.")
            .rule("--interactive forwards stdin without a TTY."),

        "container volume create" => Entry::new("volume", &["write_state", "create_volume"])
            .rule("Use a new lowercase name and --data-format files, sqlite3 or postgresql-MAJOR with a two-digit major version."),
        "container volume inspect" => Entry::new("volume", &["read_state", "lock_registry", "read_volume"]),
        "container volume backup" => Entry::new("volume", &["read_volume", "write_state", "create_backup"])
            .rule("Only detached checkout volumes can be backed up."),
        "container volume restore" => Entry::new("volume", &["read_backup", "write_state", "create_volume"])
            .rule("Use a new lowercase volume name. --data-format must match the verified checkout backup."),
        "container volume rm-plan" => Entry::new("planning", &["read_state", "lock_registry", "read_volume"])
            .rule("Review the exact detached volume and contents before permanent removal."),
        "container volume rm" => Entry::new("volume", &["read_volume", "write_state", "delete_volume"])
            .rule("--approve must match rm-plan for the detached volume and its current contents. Permanent deletion preserves backups."),

        _ => return None,
    };
    serde_json::to_value(entry).ok()
}
