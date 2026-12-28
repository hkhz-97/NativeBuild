//! Describe the installed parser. Project eligibility and approvals belong to inspect.
use super::metadata;
use crate::{Cli, R};
use clap::{Arg, ArgAction, Command, CommandFactory};
use serde_json::{json, Value};
use sha2::{Digest, Sha256};
use std::collections::{BTreeMap, BTreeSet};
use std::io::{self, Write};

const SCHEMA: u32 = 1;

fn arguments(path: &str, command: &Command) -> Value {
    // Clap records each conflict on its declaring argument. Expose both ends.
    let mut conflicts = BTreeMap::<_, BTreeSet<_>>::new();
    for arg in command.get_arguments() {
        let id = arg.get_id().as_str();
        for other in command.get_arg_conflicts_with(arg) {
            let key = other.get_id().as_str();
            conflicts.entry(id).or_default().insert(key);
            conflicts.entry(key).or_default().insert(id);
        }
    }
    Value::Array(
        command
            .get_arguments()
            .map(|arg| {
                argument(
                    path,
                    arg,
                    conflicts.remove(arg.get_id().as_str()).unwrap_or_default(),
                )
            })
            .collect(),
    )
}

fn argument(path: &str, arg: &Arg, conflicts: BTreeSet<&str>) -> Value {
    let count = arg.get_num_args().expect("Clap resolves arity on build");
    let max = count.max_values();
    let aliases: Vec<_> = arg
        .get_all_aliases()
        .unwrap_or_default()
        .into_iter()
        .map(|name| format!("--{name}"))
        .chain(
            arg.get_all_short_aliases()
                .unwrap_or_default()
                .into_iter()
                .map(|name| format!("-{name}")),
        )
        .collect();
    json!({
        "id": arg.get_id().as_str(),
        "long": arg.get_long().map(|name|format!("--{name}")),
        "short": arg.get_short().map(|name|format!("-{name}")),
        "aliases": aliases,
        "position": arg.get_index(),
        "required": arg.is_required_set(),
        "repeatable": matches!(arg.get_action(),ArgAction::Append | ArgAction::Count),
        "arity": {"min":count.min_values(),"max":(max!=usize::MAX).then_some(max)},
        "value_names": arg.get_value_names().unwrap_or_default().iter().map(|s|s.as_str()).collect::<Vec<_>>(),
        "defaults": arg.get_default_values().iter().map(|s|s.to_string_lossy()).collect::<Vec<_>>(),
        "allowed_values": arg.get_possible_values().iter().map(|v|v.get_name()).collect::<Vec<_>>(),
        "conflicts": conflicts,
        "requires": metadata::requires(path, arg.get_id().as_str()),
        "required_unless": if path == "build" && arg.get_id().as_str() == "approve" { vec!["platform"] } else { vec![] },
        "last": arg.is_last_set(),
        "help": arg.get_help().map(ToString::to_string),
    })
}

fn collect(command: &Command, help: bool, path: &mut Vec<String>, rows: &mut Vec<Value>) -> R<()> {
    let name = path.join(" ");
    // Clap's generated help command mirrors the tree. Do not list its copies
    // of real commands as additional routes for executing workloads.
    let mut entry = if help {
        json!({"category":"local_admin","effects":["read_metadata"],"task_families":[],
               "rules":["Follow help with the command path to describe."],"ranges":{}})
    } else {
        metadata::describe(&name).ok_or_else(|| format!("missing metadata for {name}"))?
    };
    entry["id"] = json!(if path.is_empty() {
        "nativebuild"
    } else {
        &name
    });
    entry["path"] = json!(path);
    entry["aliases"] = json!(command.get_all_aliases().collect::<Vec<_>>());
    entry["about"] = json!(command.get_about().map(ToString::to_string));
    entry["arguments"] = arguments(&name, command);
    if let Some(modes) = metadata::session_modes(&name) {
        entry["session_modes"] = modes;
    }
    rows.push(entry);
    if !help {
        for child in command.get_subcommands() {
            path.push(child.get_name().to_owned());
            let generated_help =
                child.get_name() == "help" && !command.is_disable_help_subcommand_set();
            collect(child, generated_help, path, rows)?;
            path.pop();
        }
    }
    Ok(())
}

fn seal(version: u32, commands: Vec<Value>) -> R<Value> {
    if version != SCHEMA {
        return Err(format!("unsupported catalog schema {version}").into());
    }
    let mut seen = BTreeSet::new();
    for row in &commands {
        let id = row["id"].as_str().ok_or("missing command ID")?;
        if !seen.insert(id) {
            return Err(format!("duplicate command ID {id}").into());
        }
        let args = row["arguments"].as_array().ok_or("missing arguments")?;
        let mut names = BTreeSet::new();
        for arg in args {
            let key = arg["id"].as_str().ok_or("missing argument ID")?;
            if !names.insert(key) {
                return Err(format!("duplicate argument {id} {key}").into());
            }
            if let Some(long) = arg["long"].as_str() {
                names.insert(long);
            }
        }
        let constraints = args
            .iter()
            .flat_map(|arg| ["requires", "required_unless", "conflicts"].map(|field| &arg[field]));
        let modes = row["session_modes"]
            .as_object()
            .into_iter()
            .flat_map(|m| m.values());
        for group in constraints.chain(modes) {
            for target in group.as_array().ok_or("invalid argument references")? {
                if !names.contains(target.as_str().ok_or("invalid argument ID")?) {
                    return Err(format!("unknown argument {id} {target}").into());
                }
            }
        }
        for key in row["ranges"].as_object().ok_or("missing ranges")?.keys() {
            if !names.contains(key.as_str()) {
                return Err(format!("unknown range {id} {key}").into());
            }
        }
    }
    let mut catalog = json!({"schema_version":version,"binary_version":env!("CARGO_PKG_VERSION"),
        "project_eligibility":"inspect","commands":commands});
    // Hash the compact, sorted-key JSON before adding the fingerprint itself.
    let bytes = serde_json::to_vec(&catalog)?;
    catalog["fingerprint"] = json!(format!("{:x}", Sha256::digest(bytes)));
    Ok(catalog)
}

pub(super) fn generate() -> R<Value> {
    let mut parser = Cli::command();
    parser.build();
    let mut rows = Vec::new();
    collect(&parser, false, &mut Vec::new(), &mut rows)?;
    seal(SCHEMA, rows)
}

pub fn print() -> R<u8> {
    let mut bytes = serde_json::to_vec(&generate()?)?;
    bytes.push(b'\n');
    io::stdout().lock().write_all(&bytes)?;
    Ok(0)
}

#[cfg(test)]
mod tests {
    use super::*;
    #[test]
    fn catalog_matches_every_installed_command() {
        let catalog = generate().unwrap();
        let mut parser = Cli::command();
        parser.build();
        let mut stack = vec![(Vec::<String>::new(), &parser)];
        let mut rows = catalog["commands"].as_array().unwrap().clone();
        while let Some((path, command)) = stack.pop() {
            let index = rows
                .iter()
                .position(|row| row["path"] == json!(path))
                .unwrap();
            let row = rows.swap_remove(index);
            for key in ["effects", "rules", "task_families"] {
                assert!(row[key].is_array());
            }
            assert!(row["category"].is_string());
            let args = row["arguments"].as_array().unwrap();
            assert_eq!(args.len(), command.get_arguments().count());
            for (record, arg) in args.iter().zip(command.get_arguments()) {
                assert_eq!(record["id"], arg.get_id().as_str());
                assert_eq!(record["position"], json!(arg.get_index()));
                assert_eq!(record["required"], arg.is_required_set());
                let values: Vec<_> = arg
                    .get_possible_values()
                    .into_iter()
                    .map(|v| v.get_name().to_owned())
                    .collect();
                assert_eq!(record["allowed_values"], json!(values));
                let defaults: Vec<_> = arg
                    .get_default_values()
                    .iter()
                    .map(|v| v.to_str().unwrap())
                    .collect();
                assert_eq!(record["defaults"], json!(defaults));
                assert_eq!(
                    record["repeatable"],
                    matches!(arg.get_action(), ArgAction::Append | ArgAction::Count)
                );
            }
            if command.get_name() != "help" {
                for child in command.get_subcommands() {
                    let mut full = path.clone();
                    full.push(child.get_name().into());
                    stack.push((full, child));
                }
            }
        }
        assert!(rows.is_empty());
    }

    #[test]
    fn session_modes_cover_exactly_the_accepted_option_sets() {
        use clap::Parser;
        let catalog = generate().unwrap();
        for row in catalog["commands"]
            .as_array()
            .unwrap()
            .iter()
            .filter(|r| r["category"] == "session")
        {
            let path = row["id"].as_str().unwrap();
            let switches: Vec<_> = row["arguments"]
                .as_array()
                .unwrap()
                .iter()
                .filter(|a| {
                    !matches!(
                        a["id"].as_str().unwrap(),
                        "help"
                            | "version"
                            | "project"
                            | "workers"
                            | "idle_seconds"
                            | "queue_timeout"
                            | "priority"
                            | "no_wait"
                    )
                })
                .collect();
            let modes = row["session_modes"].as_object().unwrap();
            let sets: BTreeSet<BTreeSet<&str>> = modes
                .values()
                .map(|options| {
                    options
                        .as_array()
                        .unwrap()
                        .iter()
                        .map(|id| id.as_str().unwrap())
                        .collect()
                })
                .collect();
            assert_eq!(sets.len(), modes.len());
            for mask in 0..(1 << switches.len()) {
                let mut argv = vec!["nativebuild", path, "."];
                let mut selected = BTreeSet::new();
                for (i, arg) in switches.iter().enumerate() {
                    if mask & (1 << i) != 0 {
                        selected.insert(arg["id"].as_str().unwrap());
                        argv.push(arg["long"].as_str().unwrap());
                        if arg["id"] == "file" {
                            argv.push("example.test.ts");
                        }
                    }
                }
                assert_eq!(
                    Cli::try_parse_from(&argv).is_ok(),
                    sets.contains(&selected),
                    "{argv:?}"
                );
            }
        }
    }

    #[test]
    fn rejects_drift_before_emitting_a_catalog() {
        let mut unknown = Command::new("unknown");
        unknown.build();
        assert!(collect(&unknown, false, &mut vec!["unknown".into()], &mut vec![]).is_err());
        let mut custom = Command::new("nativebuild")
            .disable_help_subcommand(true)
            .subcommand(Command::new("help"));
        custom.build();
        assert!(collect(&custom, false, &mut vec![], &mut vec![]).is_err());
        assert!(seal(SCHEMA + 1, vec![]).is_err());
        let row = json!({"id":"example","arguments":[],"ranges":{}});
        assert!(seal(SCHEMA, vec![row.clone(), row]).is_err());
        let row = json!({"id":"example","arguments":[{"id":"a"},{"id":"a"}],"ranges":{}});
        assert!(seal(SCHEMA, vec![row]).is_err());
    }
}
