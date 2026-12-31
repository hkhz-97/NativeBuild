//! Normalize Compose resources before override merging. Only schema paths and
//! stable reason codes go to diagnostics, even for malformed short forms.
use super::identifier;
use serde_json::{json, Map, Value};
use std::collections::BTreeSet;

type Issue<'a> = dyn FnMut(&str, &'static str) + 'a;

fn fields(path: &str, map: &Map<String, Value>, known: &[&str], issue: &mut Issue<'_>) {
    for key in map.keys().filter(|k| !known.contains(&k.as_str())) {
        let safe = if identifier(key) {
            key.as_str()
        } else {
            "<field>"
        };
        issue(&format!("{path}.{safe}"), "unsupported_field");
    }
}

fn decimal(s: &str) -> Option<u16> {
    if !s.bytes().all(|b| b.is_ascii_digit()) {
        return None;
    }
    s.parse().ok().filter(|&n| n >= 2)
}

fn number(value: &Value) -> Option<u16> {
    match value {
        Value::String(s) => decimal(s),
        _ => u16::try_from(value.as_u64()?).ok().filter(|&n| n >= 2),
    }
}

fn port(path: &str, value: &Value, issue: &mut Issue<'_>) -> Option<(u16, u16)> {
    let (host, published, target, protocol) = match value {
        Value::String(s) => {
            let (ports, protocol) = s.split_once('/').unwrap_or((s, "tcp"));
            let mut parts = ports.split(':');
            // Docker would publish a port without an address on every interface.
            let (host, published, target) =
                match (parts.next(), parts.next(), parts.next(), parts.next()) {
                    (Some(host), Some(published), Some(target), None) => (host, published, target),
                    (Some(published), Some(target), None, None) => ("127.0.0.1", published, target),
                    _ => {
                        issue(path, "published_port_required");
                        return None;
                    }
                };
            (
                Some(host),
                decimal(published),
                decimal(target),
                Some(protocol),
            )
        }
        Value::Object(map) => {
            fields(
                path,
                map,
                &["host_ip", "published", "target", "protocol"],
                issue,
            );
            (
                map.get("host_ip").map_or(Some("127.0.0.1"), Value::as_str),
                number(&value["published"]),
                number(&value["target"]),
                map.get("protocol").map_or(Some("tcp"), Value::as_str),
            )
        }
        _ => {
            issue(path, "invalid_port");
            return None;
        }
    };
    if host != Some("127.0.0.1") {
        issue(&format!("{path}.host_ip"), "explicit_loopback_required");
    }
    if protocol != Some("tcp") {
        issue(&format!("{path}.protocol"), "unsupported_protocol");
    }
    if published.is_none() {
        issue(&format!("{path}.published"), "invalid_port");
    }
    if target.is_none() {
        issue(&format!("{path}.target"), "invalid_port");
    }
    if host != Some("127.0.0.1") || protocol != Some("tcp") {
        return None;
    }
    published.zip(target)
}

fn safe_path(s: &str, bind: bool) -> bool {
    let Some(relative) = s.strip_prefix(if bind { "./" } else { "/" }) else {
        return false;
    };
    !relative.contains([':', '\\'])
        && !relative.chars().any(char::is_control)
        && relative.split('/').all(|part| {
            !matches!(part, "" | "." | "..")
                && !part.eq_ignore_ascii_case("docker.sock")
                && (!bind || !part.starts_with('.'))
        })
}

fn mount(path: &str, value: &Value, tmpfs: bool, issue: &mut Issue<'_>) -> Option<Value> {
    let (kind, source, target, read_only) = match value {
        Value::String(s) if tmpfs => ("tmpfs", None, s.as_str(), false),
        Value::String(s) => {
            let mut parts = s.split(':');
            let first = parts.next()?;
            if let Some(target) = parts.next() {
                let read_only = match (parts.next(), parts.next()) {
                    (None | Some("rw"), None) => false,
                    (Some("ro"), None) => true,
                    _ => {
                        issue(path, "unsupported_mount_options");
                        return None;
                    }
                };
                let kind = if first.starts_with("./") {
                    "bind"
                } else {
                    "volume"
                };
                (kind, Some(first), target, read_only)
            } else {
                ("volume", None, first, false)
            }
        }
        Value::Object(map) if !tmpfs => {
            fields(path, map, &["type", "source", "target", "read_only"], issue);
            let mode = match map.get("read_only") {
                None | Some(Value::Bool(false)) => false,
                Some(Value::Bool(true)) => true,
                _ => {
                    issue(&format!("{path}.read_only"), "invalid_mount");
                    return None;
                }
            };
            let source = match map.get("source") {
                None => None,
                Some(Value::String(s)) => Some(s.as_str()),
                _ => {
                    issue(&format!("{path}.source"), "invalid_mount");
                    return None;
                }
            };
            (
                value["type"].as_str().unwrap_or_default(),
                source,
                value["target"].as_str().unwrap_or_default(),
                mode,
            )
        }
        _ => {
            issue(path, "invalid_mount");
            return None;
        }
    };
    let error = match kind {
        "bind" if !source.is_some_and(|s| safe_path(s, true)) => {
            Some(("source", "unsafe_bind_source"))
        }
        "bind" if !read_only => Some(("read_only", "writable_bind")),
        "volume"
            if source.is_some_and(|s| !identifier(s) || s.eq_ignore_ascii_case("docker.sock")) =>
        {
            Some(("source", "invalid_volume"))
        }
        "tmpfs" if source.is_some() => Some(("source", "invalid_mount")),
        "bind" | "volume" | "tmpfs" => None,
        _ => Some(("type", "unsupported_mount_type")),
    };
    if let Some((field, reason)) = error {
        issue(&format!("{path}.{field}"), reason);
    }
    if !safe_path(target, false) {
        issue(&format!("{path}.target"), "unsafe_mount_target");
        return None;
    }
    if error.is_some() {
        return None;
    }
    Some(json!({"type":kind,"source":source,"target":target,"read_only":read_only}))
}

fn networks(value: &Value, issue: &mut Issue<'_>) -> Value {
    let mut result = Map::new();
    let mut add = |name: &str, options: &Value| {
        if !identifier(name) {
            issue("networks", "invalid_network");
            return;
        }
        let path = format!("networks.{name}");
        if result.contains_key(name) {
            issue("networks", "duplicate_network");
            return;
        }
        let mut aliases = Vec::new();
        if let Some(map) = options.as_object() {
            fields(&path, map, &["aliases"], issue);
            if let Some(raw) = map.get("aliases") {
                let Some(values) = raw.as_array() else {
                    issue(&format!("{path}.aliases"), "invalid_aliases");
                    return;
                };
                if values.len() > 31 {
                    issue(&format!("{path}.aliases"), "too_many_aliases");
                    return;
                }
                for (i, alias) in values.iter().enumerate() {
                    if let Some(label) = alias
                        .as_str()
                        .filter(|s| crate::runtime::valid_label(s) && !aliases.contains(s))
                    {
                        aliases.push(label);
                    } else {
                        issue(&format!("{path}.aliases.{i}"), "invalid_alias");
                    }
                }
            }
        } else if !options.is_null() {
            issue(&path, "invalid_network");
            return;
        }
        result.insert(name.to_owned(), json!({"aliases":aliases}));
    };
    match value {
        Value::Array(values) => {
            for name in values {
                add(name.as_str().unwrap_or_default(), &Value::Null);
            }
        }
        Value::Object(values) => {
            for (name, options) in values {
                add(name, options);
            }
        }
        _ => issue("networks", "invalid_networks"),
    }
    Value::Object(result)
}

pub(super) fn normalize(field: &str, value: &Value, issue: &mut Issue<'_>) -> Value {
    if field == "networks" {
        return networks(value, issue);
    }
    let values = match value {
        Value::String(_) if field == "tmpfs" => std::slice::from_ref(value),
        Value::Array(values) => values.as_slice(),
        _ => {
            issue(field, "expected_list");
            return json!([]);
        }
    };
    let mut result = Vec::with_capacity(values.len());
    let mut published_ports = BTreeSet::new();
    let mut guest_ports = BTreeSet::new();
    let mut targets = BTreeSet::new();
    for (index, value) in values.iter().enumerate() {
        let path = format!("{field}.{index}");
        if field == "ports" {
            if let Some((published, target)) = port(&path, value, issue) {
                if !published_ports.insert(published) || !guest_ports.insert(target) {
                    issue(&path, "port_conflict");
                    continue;
                }
                result.push(json!({"host_ip":"127.0.0.1","published":published,"target":target,"protocol":"tcp"}));
            }
        } else if let Some(entry) = mount(&path, value, field == "tmpfs", issue) {
            if !targets.insert(entry["target"].as_str().unwrap().to_owned()) {
                issue(&path, "duplicate_mount_target");
                continue;
            }
            result.push(entry);
        }
    }
    Value::Array(result)
}

#[cfg(test)]
mod tests {
    use super::*;
    type Issues = Vec<(String, &'static str)>;

    fn run(field: &str, value: Value) -> (Value, Issues) {
        let mut errors = Vec::new();
        let normalized = normalize(field, &value, &mut |path, code| {
            errors.push((path.to_owned(), code))
        });
        (normalized, errors)
    }

    #[test]
    fn port_forms_agree_and_never_implicitly_expose() {
        let expected =
            json!([{"host_ip":"127.0.0.1","published":18080,"target":8080,"protocol":"tcp"}]);
        for ports in [
            json!(["127.0.0.1:18080:8080/tcp"]),
            json!([{"host_ip":"127.0.0.1","published":"18080","target":8080}]),
            expected.clone(),
            // Docker opens these on every interface. Here they stay on this Mac.
            json!(["18080:8080"]),
            json!([{"published":"18080","target":8080}]),
        ] {
            assert_eq!(run("ports", ports), (expected.clone(), vec![]));
        }
        for invalid in [
            json!("8080"),
            json!(8080),
            json!("127.0.0.1:80-81:80-81"),
            json!("0.0.0.0:80:80"),
            json!("127.0.0.1:80:80/udp"),
            json!({"host_ip":null,"published":"18080","target":8080}),
            json!("127.0.0.1:65536:1"),
            json!({"host_ip":"127.0.0.1","published":true,"target":80}),
            json!({"host_ip":"127.0.0.1","published":81,"target":80,"mode":"host"}),
        ] {
            assert!(!run("ports", json!([invalid])).1.is_empty());
        }
    }

    #[test]
    fn normalize_volume_forms_and_preserve_anonymous_storage() {
        let (short, issues) = run("volumes", json!(["db:/data", "./src:/source:ro", "/cache"]));
        assert!(issues.is_empty());
        let long = json!([
            {"type":"volume","source":"db","target":"/data"},
            {"type":"bind","source":"./src","target":"/source","read_only":true},
            {"type":"volume","target":"/cache"}
        ]);
        assert_eq!(run("volumes", long), (short.clone(), vec![]));
        assert_eq!(
            short[2],
            json!({"type":"volume","source":null,"target":"/cache","read_only":false})
        );
        let expected = json!([{"type":"tmpfs","source":null,"target":"/run","read_only":false}]);
        assert_eq!(run("tmpfs", json!("/run")), (expected.clone(), vec![]));
        assert_eq!(run("tmpfs", json!(["/run"])), (expected.clone(), vec![]));
        assert_eq!(
            run("volumes", json!([{"type":"tmpfs","target":"/run"}])),
            (expected, vec![])
        );
    }

    #[test]
    fn refuse_escapes_writable_binds_and_unsupported_options() {
        for mount in [
            json!("/var/run/docker.sock:/data:ro"),
            json!("./src:/var/run/docker.sock:ro"),
            json!("./src:/data"),
            json!("./../out:/source:ro"),
            json!("foo:relative"),
            json!("bar:/../data"),
            json!("db:/:rw"),
            json!("./src:/path:ro,rw"),
            json!("db:/data:private"),
            json!(":ro"),
            json!({"type":"tmpfs","source":"files","target":"/cache"}),
            json!({"type":"bind","source":"./src","target":"/source","read_only":"false"}),
            json!({"type":"volume","target":"/data","volume":{"nocopy":true}}),
        ] {
            assert!(!run("volumes", json!([mount])).1.is_empty());
        }
        assert!(!run("tmpfs", json!("/data:size=1m")).1.is_empty());
    }

    #[test]
    fn network_forms_and_unknown_fields() {
        let nets = json!({"one":{"aliases":[]},"two":{"aliases":[]}});
        assert_eq!(
            run("networks", json!(["one", "two"])),
            (nets.clone(), vec![])
        );
        assert_eq!(
            run("networks", json!({"one":null,"two":{}})),
            (nets, vec![])
        );
        let aliases = json!({"api":{"aliases":["db","proxy"]}});
        assert_eq!(run("networks", aliases.clone()), (aliases, vec![]));
        for value in [
            json!("default"),
            json!(["a", "a"]),
            json!({"a":{"aliases":["db","db"]}}),
            json!({"a":{"aliases":["localhost"]}}),
        ] {
            assert!(!run("networks", value).1.is_empty());
        }
        let (_, errors) = run(
            "networks",
            json!({"api":{"ipv4_address":"PRIVATE_VALUE","mac_address":"SECRET"}}),
        );
        assert_eq!(
            errors,
            vec![
                ("networks.api.ipv4_address".into(), "unsupported_field"),
                ("networks.api.mac_address".into(), "unsupported_field")
            ]
        );
    }

    #[test]
    fn detect_port_and_mount_collisions() {
        for values in [
            json!(["127.0.0.1:18080:80", "127.0.0.1:18080:81"]),
            json!(["127.0.0.1:18080:80", "127.0.0.1:18081:80"]),
        ] {
            assert!(!run("ports", values).1.is_empty());
        }
        assert!(!run("volumes", json!(["db:/data", "/data"])).1.is_empty());
    }
}
