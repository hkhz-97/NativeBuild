//! A checkout's approved network and the matching Apple Container configuration.
use crate::R;
use serde::{Deserialize, Serialize};
use serde_json::{json, Value};
use std::collections::BTreeSet;

const LOOPBACK: &str = "127.0.0.1";
const DNS_OPTION: &str = "ndots:1";

#[derive(Clone, Debug, Serialize, Deserialize, PartialEq, Eq)]
#[serde(deny_unknown_fields)]
pub(super) struct Network {
    pub(super) name: String,
    pub(super) aliases: Vec<String>,
    pub(super) ports: Vec<Port>,
}

#[derive(Clone, Debug, Serialize, Deserialize, PartialEq, Eq)]
#[serde(deny_unknown_fields)]
pub(super) struct Port {
    pub(super) host: u16,
    pub(super) guest: u16,
}

fn network_name(checkout: &str) -> R<String> {
    if checkout.len() != 64
        || !checkout
            .bytes()
            .all(|b| b.is_ascii_hexdigit() && !b.is_ascii_uppercase())
    {
        return Err("Invalid project network checkout ID".into());
    }
    Ok(format!("nb-{}", &checkout[..32]))
}

pub(crate) fn valid_label(name: &str) -> bool {
    // Resolvers can interpret a single number as an IPv4 address without a DNS lookup.
    (1..=63).contains(&name.len())
        && !name.starts_with('-')
        && !name.ends_with('-')
        && name
            .bytes()
            .all(|b| b.is_ascii_lowercase() || b.is_ascii_digit() || b == b'-')
        && !name.bytes().all(|b| b.is_ascii_digit())
        && !name
            .strip_prefix("0x")
            .is_some_and(|s| s.bytes().all(|b| b.is_ascii_hexdigit()))
        && !matches!(
            name,
            "localhost"
                | "localhost4"
                | "localhost6"
                | "broadcasthost"
                | "ip6-localhost"
                | "ip6-loopback"
                | "ip6-localnet"
                | "ip6-mcastprefix"
                | "ip6-allnodes"
                | "ip6-allrouters"
                | "ip6-allhosts"
        )
}

fn parse_port(value: &str) -> R<Port> {
    const ERROR: &str =
        "Publish TCP ports as HOST:GUEST or 127.0.0.1:HOST:GUEST, with ports from 2 to 65535";
    let value = value.strip_prefix("127.0.0.1:").unwrap_or(value);
    let (host, guest) = value.split_once(':').ok_or(ERROR)?;
    let decimal = |s: &str| {
        if !s.bytes().all(|b| b.is_ascii_digit()) {
            return Err(ERROR);
        }
        s.parse::<u16>().map_err(|_| ERROR)
    };
    Ok(Port {
        host: decimal(host)?,
        guest: decimal(guest)?,
    })
}

impl Network {
    pub(super) fn plan(
        checkout: &str,
        service: &str,
        aliases: &[String],
        publish: &[String],
    ) -> R<Self> {
        let mut names = vec![service.to_owned()];
        names.extend_from_slice(aliases);
        names[1..].sort_unstable();
        let mut ports = publish
            .iter()
            .map(|value| parse_port(value))
            .collect::<R<Vec<_>>>()?;
        ports.sort_unstable_by_key(|port| port.host);
        let network = Self {
            name: network_name(checkout)?,
            aliases: names,
            ports,
        };
        network.validate(checkout, service)?;
        Ok(network)
    }

    pub(super) fn validate(&self, checkout: &str, service: &str) -> R<()> {
        if self.name != network_name(checkout)?
            || self.aliases.first().map(String::as_str) != Some(service)
        {
            return Err("Service network does not match this checkout or service".into());
        }
        if self.aliases.len() > 32 || !self.aliases[1..].is_sorted() {
            return Err(
                "Expected at most 31 sorted aliases in addition to the service name".into(),
            );
        }
        let mut seen = BTreeSet::new();
        for name in &self.aliases {
            if !valid_label(name) {
                return Err(
                    "Project network names and aliases must be non-reserved lowercase DNS labels"
                        .into(),
                );
            }
            if !seen.insert(name) {
                return Err("Duplicate service name or alias on project network".into());
            }
        }
        let mut guests = BTreeSet::new();
        if self.ports.len() > 64
            || self.ports.windows(2).any(|p| p[0].host >= p[1].host)
            || self
                .ports
                .iter()
                .any(|p| p.host < 2 || p.guest < 2 || !guests.insert(p.guest))
        {
            return Err(
                "Expected at most 64 TCP mappings with unique host and guest ports from 2 to 65535"
                    .into(),
            );
        }
        Ok(())
    }

    pub(super) fn domain(&self) -> String {
        format!("{}.test", self.name)
    }

    pub(super) fn fqdn(&self, short: &str) -> String {
        format!("{short}.{}", self.domain())
    }

    fn qualified_aliases(&self) -> Vec<String> {
        self.aliases.iter().map(|name| self.fqdn(name)).collect()
    }

    pub(super) fn args(&self) -> Vec<String> {
        let mut attachment = self.name.clone();
        for alias in self.qualified_aliases() {
            attachment.push_str(",alias=");
            attachment.push_str(&alias);
        }
        let mut args = vec![
            "--network".into(),
            attachment,
            "--dns-domain".into(),
            self.domain(),
            "--dns-search".into(),
            self.domain(),
            "--dns-option".into(),
            DNS_OPTION.into(),
        ];
        for port in &self.ports {
            args.push("--publish".into());
            args.push(format!("{LOOPBACK}:{}:{}/tcp", port.host, port.guest));
        }
        args
    }

    pub(super) fn verify(&self, config: &Value, instance: &str) -> R<()> {
        // Apple qualifies the attachment hostname with the system DNS domain,
        // independently of the guest's --dns-domain setting.
        let hostname = config["networks"][0]["options"]["hostname"]
            .as_str()
            .ok_or("Missing project network hostname")?;
        if (hostname != instance && hostname != format!("{instance}.test."))
            || config["networks"]
                != json!([{
                    "network": self.name,
                    "options": {"hostname": hostname, "mtu": 1280, "aliases": self.qualified_aliases()}
                }])
        {
            return Err("Unexpected project network attachment or aliases".into());
        }
        if config["dns"]
            != json!({
                "nameservers": [], "domain": self.domain(),
                "searchDomains": [self.domain()], "options": [DNS_OPTION]
            })
        {
            return Err("Unexpected project network DNS settings".into());
        }
        let ports: Vec<_> = self
            .ports
            .iter()
            .map(|port| {
                json!({
                    "hostAddress": LOOPBACK, "hostPort": port.host, "containerPort": port.guest,
                    "proto": "tcp", "count": 1
                })
            })
            .collect();
        if config["publishedPorts"] != Value::Array(ports) {
            return Err("Unexpected published ports on project network".into());
        }
        Ok(())
    }
}

#[cfg(test)]
mod tests {
    use super::*;

    const CHECKOUT: &str = "0123456789abcdef0123456789abcdef0123456789abcdef0123456789abcdef";
    const NAME: &str = "nb-0123456789abcdef0123456789abcdef";

    #[test]
    fn checkout_scopes_names_and_canonicalizes_approval_inputs() -> R<()> {
        let network = Network::plan(
            CHECKOUT,
            "db",
            &["sql".into(), "data".into()],
            &["15432:5432".into(), "127.0.0.1:8080:80".into()],
        )?;
        assert_eq!(network.name, NAME);
        assert_eq!(network.aliases, ["db", "data", "sql"]);
        assert_eq!(
            network,
            Network::plan(
                CHECKOUT,
                "db",
                &["data".into(), "sql".into()],
                &["8080:80".into(), "127.0.0.1:15432:5432".into()]
            )?
        );
        assert_ne!(
            network.domain(),
            Network::plan(&"a".repeat(64), "db", &[], &[])?.domain()
        );
        let domain = format!("{NAME}.test");
        assert_eq!(
            network.args(),
            [
                "--network",
                &format!("{NAME},alias=db.{domain},alias=data.{domain},alias=sql.{domain}"),
                "--dns-domain",
                &domain,
                "--dns-search",
                &domain,
                "--dns-option",
                "ndots:1",
                "--publish",
                "127.0.0.1:8080:80/tcp",
                "--publish",
                "127.0.0.1:15432:5432/tcp",
            ]
        );
        Ok(())
    }

    #[test]
    fn aliases_are_unambiguous_short_dns_names() {
        for bad in [
            "",
            "DB",
            ".db",
            "db.",
            "*.db",
            "a.b",
            "a_b",
            "-db",
            "db-",
            "a,alias=b",
            "dβ",
            "localhost",
            "ip6-loopback",
            "127",
            "0x7f000001",
            &"a".repeat(64),
        ] {
            assert!(Network::plan(CHECKOUT, bad, &[], &[]).is_err(), "{bad}");
            assert!(
                Network::plan(CHECKOUT, "db", &[bad.into()], &[]).is_err(),
                "{bad}"
            );
        }
        assert!(Network::plan(CHECKOUT, "db", &["db".into()], &[]).is_err());
        assert!(Network::plan(CHECKOUT, "db", &["sql".into(), "sql".into()], &[]).is_err());
        let names = (0..32).map(|i| format!("n-{i}")).collect::<Vec<_>>();
        assert!(Network::plan(CHECKOUT, "db", &names, &[]).is_err());
        assert!(Network::plan(CHECKOUT, "db", &names[..31], &[]).is_ok());
        assert!(Network::plan(CHECKOUT, "db", &["a".repeat(63)], &[]).is_ok());
    }

    #[test]
    fn publishes_only_distinct_fixed_loopback_tcp_ports() {
        for bad in [
            "",
            "80",
            "0:80",
            "80:0",
            "1:80",
            "80:1",
            "65536:80",
            "80:65536",
            "80:80/udp",
            "80:80/tcp",
            "80-81:80",
            "+80:80",
            "80: 80",
            "0.0.0.0:80:80",
            "127.0.0.2:80:80",
            "localhost:80:80",
            "[::1]:80:80",
            "80:80:80",
        ] {
            assert!(
                Network::plan(CHECKOUT, "db", &[], &[bad.into()]).is_err(),
                "{bad}"
            );
        }
        for duplicate in ["127.0.0.1:8080:81", "8081:80"] {
            assert!(
                Network::plan(CHECKOUT, "db", &[], &["8080:80".into(), duplicate.into()]).is_err()
            );
        }
        let ports = (2..=66).map(|i| format!("{i}:{i}")).collect::<Vec<_>>();
        assert!(Network::plan(CHECKOUT, "db", &[], &ports).is_err());
        assert!(Network::plan(CHECKOUT, "db", &[], &ports[..64]).is_ok());
        assert!(Network::plan(CHECKOUT, "db", &[], &["65535:2".into()]).is_ok());
    }

    #[test]
    fn rechecks_untrusted_registry_data() -> R<()> {
        let network = Network::plan(
            CHECKOUT,
            "db",
            &["a".into(), "z".into()],
            &["8080:80".into()],
        )?;
        assert!(network.validate("bad", "db").is_err());
        assert!(network.validate(&"a".repeat(64), "db").is_err());
        assert!(network.validate(CHECKOUT, "web").is_err());
        for (path, bad) in [
            ("/name", json!("default")),
            ("/aliases", json!([])),
            ("/aliases", json!(["db", "z", "a"])),
            ("/aliases/1", json!("*")),
            ("/ports/0/host", json!(1)),
            ("/ports/0/guest", json!(0)),
        ] {
            let mut stored = json!(network);
            *stored.pointer_mut(path).unwrap() = bad;
            assert!(
                serde_json::from_value::<Network>(stored)?
                    .validate(CHECKOUT, "db")
                    .is_err(),
                "{path}"
            );
        }
        let mut stored = json!(network);
        stored["ports"][0]["address"] = json!("0.0.0.0");
        assert!(serde_json::from_value::<Network>(stored).is_err());
        Ok(())
    }

    #[test]
    fn inspect_requires_exact_network_dns_and_port_configuration() -> R<()> {
        let network = Network::plan(CHECKOUT, "db", &[], &["15432:5432".into()])?;
        let domain = format!("{NAME}.test");
        let mut config = json!({
            "networks":[{"network": NAME, "options": {
                "hostname":"instance", "mtu":1280, "aliases":[format!("db.{domain}")]
            }}],
            "dns":{"nameservers":[], "domain": domain, "searchDomains":[domain], "options":["ndots:1"]},
            "publishedPorts":[{"hostAddress":"127.0.0.1", "hostPort":15432, "containerPort":5432,
                               "proto":"tcp", "count":1}]
        });
        network.verify(&config, "instance")?;
        config["networks"][0]["options"]["hostname"] = json!("instance.test.");
        network.verify(&config, "instance")?;
        assert!(network.verify(&config, "another").is_err());
        for (path, bad) in [
            (
                "/networks",
                json!([config["networks"][0], {"network":"extra"}]),
            ),
            ("/networks/0/network", json!("default")),
            ("/networks/0/options/hostname", json!("instance.other.")),
            ("/networks/0/options/mtu", json!(1500)),
            (
                "/networks/0/options/aliases",
                json!([format!("db.{domain}"), "extra.test"]),
            ),
            ("/dns", Value::Null),
            ("/dns/nameservers", json!(["1.1.1.1"])),
            ("/dns/domain", json!("test")),
            ("/dns/searchDomains", json!([domain, "other.test"])),
            ("/dns/options", json!(["ndots:1", "rotate"])),
            ("/publishedPorts", json!([])),
            ("/publishedPorts/0/hostAddress", json!("0.0.0.0")),
            ("/publishedPorts/0/hostPort", json!(15433)),
            ("/publishedPorts/0/containerPort", json!(5433)),
            ("/publishedPorts/0/count", json!(2)),
            ("/publishedPorts/0/proto", json!("udp")),
        ] {
            let mut changed = config.clone();
            *changed.pointer_mut(path).unwrap() = bad;
            assert!(network.verify(&changed, "instance").is_err(), "{path}");
        }
        let private = Network::plan(CHECKOUT, "db", &[], &[])?;
        assert!(private.verify(&config, "instance").is_err());
        config["publishedPorts"] = json!([]);
        private.verify(&config, "instance")
    }
}
