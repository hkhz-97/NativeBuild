//! Hold the checkout lock throughout discovery, allocation and last-member
//! deletion. A deterministic network name is never evidence of ownership.
use super::{apple, hex, Network, Phase, Service, Session, Store};
use crate::R;
use serde::{Deserialize, Serialize};
use serde_json::{json, Value};
use std::net::{Ipv4Addr, TcpListener};
use std::path::Path;

#[derive(Clone, Serialize, Deserialize)]
#[serde(deny_unknown_fields)]
pub(super) struct Attachment {
    pub(super) network: Network,
    owner: String,
}

impl Attachment {
    pub(super) fn validate(&self, checkout: &str, name: &str, keys: &[String]) -> R<()> {
        self.network.validate(checkout, name)?;
        if !hex(&self.owner, "", 32)
            || self
                .network
                .ports
                .iter()
                .any(|port| !keys.contains(&super::resource_key("port", port.host.to_be_bytes())))
        {
            return Err("Invalid network owner or missing port reservation".into());
        }
        Ok(())
    }

    pub(super) fn allocate(
        store: &Store,
        project: &Path,
        name: &str,
        network: Option<Network>,
    ) -> R<Option<Self>> {
        let mut shared = None;
        for peer in Service::all(store, project)? {
            if peer
                .network()
                .is_some_and(|net| net.aliases.iter().any(|alias| alias == name))
            {
                return Err("The service name is already in use as a network alias".into());
            }
            let Some(net) = &network else { continue };
            if net.aliases.contains(&peer.name) {
                return Err("A requested alias is already a service name".into());
            }
            let Some(other) = &peer.attachment else {
                continue;
            };
            peer.request(project)?;
            if other.network.name != net.name || peer.phase == Phase::Removing {
                return Err("Resolve the previous network operation first".into());
            }
            if net
                .aliases
                .iter()
                .any(|alias| other.network.aliases.contains(alias))
            {
                return Err("Network alias already in use in this checkout".into());
            }
            if shared
                .replace(other.owner.clone())
                .is_some_and(|old| old != other.owner)
            {
                return Err("Inconsistent checkout network ownership".into());
            }
        }
        let Some(network) = network else {
            return Ok(None);
        };
        let owner = match shared {
            Some(owner) => owner,
            None => apple::nonce()?,
        };
        Ok(Some(Self { network, owner }))
    }

    fn present(&self, session: &Session) -> R<bool> {
        let rows: Vec<Value> = serde_json::from_slice(&session.control(
            "network inventory",
            &["network", "list", "--format", "json"],
            10,
        )?)?;
        let mut found = false;
        for row in rows {
            let id = row["id"]
                .as_str()
                .ok_or("Incomplete Apple network inventory")?;
            if id == self.network.name {
                if found {
                    return Err("Ambiguous Apple network identity".into());
                }
                found = true;
            }
        }
        Ok(found)
    }

    pub(super) fn inspect(&self, session: &Session) -> R<Value> {
        let row = apple::single(&session.control(
            "network inspection",
            &["network", "inspect", &self.network.name],
            10,
        )?)?;
        let config = &row["configuration"];
        if row["id"] != self.network.name
            || config["name"] != self.network.name
            || config["mode"] != "hostOnly"
            || config["plugin"] != "container-network-vmnet"
            || config["options"] != json!({})
            || config["labels"][apple::OWNER] != self.owner
        {
            return Err("Cannot verify the checkout network and its isolation".into());
        }
        Ok(row)
    }

    // Only an import may still be waiting for its network to be created.
    // Never replace a missing network behind an existing guest.
    pub(super) fn prepare(&self, store: &Store, session: &Session) -> R<bool> {
        self.check_ports()?;
        if self.present(session)? {
            self.inspect(session)?;
            return Ok(false);
        }
        if Service::all(store, &session.request.layout)?
            .iter()
            .any(|peer| peer.attachment.is_some() && peer.phase != Phase::Import)
        {
            return Err("The shared checkout network is missing".into());
        }
        Ok(true)
    }

    pub(super) fn create(&self, session: &Session) -> R<()> {
        let label = format!("{}={}", apple::OWNER, self.owner);
        session.control(
            "network creation",
            &[
                "network",
                "create",
                "--internal",
                "--label",
                &label,
                &self.network.name,
            ],
            30,
        )?;
        self.inspect(session)?;
        Ok(())
    }

    // The scheduler already owns every requested port. This catches listeners
    // outside NativeBuild. Apple's bind remains authoritative after the probe.
    pub(super) fn check_ports(&self) -> R<()> {
        for port in &self.network.ports {
            TcpListener::bind((Ipv4Addr::LOCALHOST, port.host))
                .map_err(|_| format!("Loopback TCP port {} is unavailable", port.host))?;
        }
        Ok(())
    }

    pub(super) fn last_member(&self, store: &Store, session: &Session) -> R<bool> {
        let peers = Service::all(store, &session.request.layout)?;
        let mut last = true;
        for peer in peers {
            if peer.instance == session.name {
                continue;
            }
            if let Some(other) = peer.attachment {
                if other.owner != self.owner || other.network.name != self.network.name {
                    return Err("Ambiguous checkout network ownership".into());
                }
                last = false;
            }
        }
        let present = self.present(session)?;
        if present {
            self.inspect(session)?;
        }
        Ok(last && present)
    }

    pub(super) fn delete(&self, session: &Session) -> R<()> {
        self.inspect(session)?;
        // Apple's non-forced delete also checks stopped and foreign members.
        session.control(
            "network deletion",
            &["network", "delete", &self.network.name],
            15,
        )?;
        if self.present(session)? {
            return Err("Checkout network still present after deletion".into());
        }
        Ok(())
    }
}

fn cidr(value: &Value) -> R<(Ipv4Addr, u8)> {
    let (address, prefix) = value
        .as_str()
        .and_then(|v| v.split_once('/'))
        .ok_or("Missing network CIDR")?;
    let ip: Ipv4Addr = address.parse()?;
    let bits: u8 = prefix.parse()?;
    if !ip.is_private() || !(8..=30).contains(&bits) {
        return Err("Expected a private IPv4 subnet".into());
    }
    Ok((ip, bits))
}

// Resolve from Apple's live attachment only, never from a cached IP, host
// resolver or a name supplied by the calling process.
pub(super) fn address(network: &Value, instance: &Value) -> R<Ipv4Addr> {
    let rows = instance["status"]["networks"]
        .as_array()
        .ok_or("Missing live attachment")?;
    let [interface] = rows.as_slice() else {
        return Err("Expected one live attachment".into());
    };
    let status = &network["status"];
    let (subnet, prefix) = cidr(&status["ipv4Subnet"])?;
    let (ip, bits) = cidr(&interface["ipv4Address"])?;
    let gateway: Ipv4Addr = status["ipv4Gateway"]
        .as_str()
        .ok_or("Missing network gateway")?
        .parse()?;
    let mask = u32::MAX << (32 - prefix);
    let base = u32::from(subnet) & mask;
    let broadcast = base | !mask;
    if interface["network"] != network["id"]
        || interface["hostname"] != instance["configuration"]["networks"][0]["options"]["hostname"]
        || interface["ipv4Gateway"] != status["ipv4Gateway"]
        || prefix != bits
        || u32::from(subnet) != base
        || !Ipv4Addr::from(broadcast).is_private()
        || u32::from(ip) & mask != base
        || u32::from(gateway) != base + 1
        || ip == gateway
        || u32::from(ip) == base
        || u32::from(ip) == broadcast
    {
        return Err("Guest address does not match the checkout network".into());
    }
    Ok(ip)
}
