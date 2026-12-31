//! Give the running guests of one checkout each other's names. Apple's host-only
//! network answers no DNS queries, so every guest receives a hosts file. Apple
//! only copies into a running guest, so the program can start a moment earlier.
use super::*;
use std::fmt::Write as _;
use std::os::unix::fs::PermissionsExt;
use tempfile::NamedTempFile;

const HOSTS: &str = "/etc/hosts";

fn append(hosts: &mut String, service: &Service, address: Ipv4Addr) {
    let Some(network) = service.network() else {
        return;
    };
    let _ = write!(hosts, "{address} {}", service.instance);
    for name in &network.aliases {
        let _ = write!(hosts, " {name} {}", network.fqdn(name));
    }
    hosts.push('\n');
}

/// Every verified running peer with its own line.
fn peers(store: &Store, service: &Service, session: &Session) -> R<Vec<(String, String)>> {
    let project = &session.request.layout;
    let mut found = Vec::new();
    for peer in Service::all(store, project)? {
        if peer.name == service.name
            || peer.attachment.is_none()
            || peer.phase != Phase::Ready
            || peer.state == State::Stopped
        {
            continue;
        }
        let request = peer.request(project)?;
        // A peer can stop at any time. Leave it out if it cannot be verified.
        let live = peer.checked(&peer.session(&request, session.root, session.signals));
        if let Some(address) = live.ok().and_then(|live| live.address) {
            let mut line = String::new();
            append(&mut line, &peer, address);
            found.push((peer.instance, line));
        }
    }
    Ok(found)
}

fn file(session: &Session, own: &str, peers: &[(String, String)]) -> R<NamedTempFile> {
    let mut hosts = String::from("127.0.0.1 localhost\n");
    hosts.push_str(own);
    for (_, line) in peers {
        hosts.push_str(line);
    }
    let file = NamedTempFile::new_in(session.root)?;
    std::fs::write(file.path(), hosts)?;
    // The guest user reads this file but does not own it.
    std::fs::set_permissions(file.path(), std::fs::Permissions::from_mode(0o644))?;
    Ok(file)
}

fn copy(session: &Session, file: &NamedTempFile, instance: &str) -> R<()> {
    let source = file.path().to_str().ok_or("Invalid temporary path")?;
    let target = format!("{instance}:{HOSTS}");
    session.control("service names", &["copy", source, &target], 10)?;
    Ok(())
}

/// The names that exist before a guest starts. They include its dependencies.
pub(super) struct Known(Option<NamedTempFile>);

impl Known {
    pub(super) fn collect(store: &Store, service: &Service, session: &Session) -> R<Self> {
        if service.attachment.is_none() {
            return Ok(Self(None));
        }
        let peers = peers(store, service, session)?;
        Ok(Self(if peers.is_empty() {
            None
        } else {
            Some(file(session, "", &peers)?)
        }))
    }

    /// Send them without any other work first. Fails until the guest runs.
    pub(super) fn send(&self, session: &Session) -> R<()> {
        match &self.0 {
            Some(file) => copy(session, file, &session.name),
            None => Ok(()),
        }
    }
}

/// Send the complete list to this guest and to every running peer. Only a start
/// can assign an address again, so a stopped peer cannot leave its name on
/// another guest. Returns false while this guest is not running.
pub(super) fn publish(store: &Store, service: &Service, session: &Session) -> R<bool> {
    if service.attachment.is_none() {
        return Ok(true);
    }
    // Parallel starts take turns, so the last one always sees every peer.
    let _turn = store.name_guests()?;
    let Some(address) = service.checked(session)?.address else {
        return Ok(false);
    };
    let mut own = String::new();
    append(&mut own, service, address);
    let peers = peers(store, service, session)?;
    let file = file(session, &own, &peers)?;
    copy(session, &file, &service.instance)?;
    for (peer, _) in peers {
        // The next start in this checkout tries again for a peer that stops now.
        if copy(session, &file, &peer).is_err() {
            eprintln!("Could not update service names in {peer}");
        }
    }
    Ok(true)
}
