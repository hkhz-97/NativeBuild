//! Persistent data of a checkout. Removal is the only permanent deletion. It
//! has its own action and review, and no other request implies it.
use super::approval::Reply;
use super::mcp::discovery::Discovery;
use super::runtime::{report, seal, Op};
use serde_json::{json, Value};

const MISSING: &str = "Volume unavailable. Check its name, owner and data directory.";
const ATTACHED: &str =
    "Removal refused. Remove every service that uses this volume, and check its contents.";
pub(super) const UNPUBLISHED: &str =
    "Nothing was published. The volume must be detached, the name new and the format equal.";
pub(super) const REMOVAL: &str =
    "Removal not confirmed. Inspect the volume before another request. Backups are kept.";
const RISK: &str = "A local backup is on the same Mac and shares its failure risk.";

pub(super) const OPS: [Op; 6] = [
    Op {
        action: "volume_create",
        command: &["volume", "create"],
        fields: &["project", "name", "data_format"],
        required: &["project", "name", "data_format"],
        effects: &["create an empty private volume"],
    },
    Op {
        action: "volume_inspect",
        command: &["volume", "inspect"],
        fields: &["project", "name"],
        required: &["project", "name"],
        effects: &[],
    },
    Op {
        action: "volume_backup",
        command: &["volume", "backup"],
        fields: &["project", "name"],
        required: &["project", "name"],
        effects: &["copy the detached volume to a verified local backup"],
    },
    Op {
        action: "volume_restore",
        command: &["volume", "restore"],
        fields: &["project", "backup", "name", "data_format"],
        required: &["project", "backup", "name", "data_format"],
        effects: &[
            "copy a verified backup into a new volume",
            "keep the backup and the original volume",
        ],
    },
    Op {
        action: "volume_rm_plan",
        command: &["volume", "rm-plan"],
        fields: &["project", "name"],
        required: &["project", "name"],
        effects: &[],
    },
    Op {
        action: "volume_rm",
        command: &["volume", "rm"],
        fields: &["project", "name"],
        required: &["project", "name"],
        effects: &[
            "permanently delete this volume and its data",
            "keep all backups",
        ],
    },
];

/// Identify a volume without its place on this host.
pub(super) fn summary(raw: &Value) -> Value {
    [
        "name",
        "id",
        "data_format",
        "restored_from",
        "backup",
        "state",
    ]
    .iter()
    .filter(|key| !raw[**key].is_null())
    .map(|key| (key.to_string(), raw[*key].clone()))
    .collect()
}

fn removal(server: &Discovery, args: &Value) -> Reply<(Value, String)> {
    let (raw, digest) = seal(report(server, "volume_rm_plan", args, ATTACHED)?, ATTACHED)?;
    let plan = json!({"volume":summary(&raw["volume"]),"content_digest":raw["tree"],
        "keep_backups":raw["keep_backups"]});
    Ok((plan, digest))
}

pub(super) fn read(server: &Discovery, action: &str, args: &Value) -> Reply<Value> {
    match action {
        "volume_inspect" => {
            let raw = report(server, action, args, MISSING)?;
            Ok(json!({"volume":summary(&raw)}))
        }
        "volume_rm_plan" => Ok(json!({"plan":removal(server, args)?.0})),
        _ => Err(MISSING),
    }
}

pub(super) fn review(
    server: &Discovery,
    action: &str,
    args: &Value,
    review: &mut Value,
) -> Reply<Option<String>> {
    match action {
        "volume_backup" => {
            let raw = report(server, "volume_inspect", args, MISSING)?;
            review["volume"] = summary(&raw);
            review["risk"] = json!(RISK);
        }
        "volume_rm" => {
            let (plan, digest) = removal(server, args)?;
            review["plan"] = plan;
            review["permanent"] = json!(true);
            return Ok(Some(digest));
        }
        _ => (),
    }
    Ok(None)
}
