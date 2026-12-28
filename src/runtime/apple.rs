//! Apple Container 1.7.1. Never create from a user-supplied image reference.
use super::{network::Network, volume::Mounts, Request, PLATFORM};
use crate::{
    core::queue::service::{CPUS as CPU, MEMORY_MIB},
    image, task, R,
};
use serde_json::{json, Value};
use std::fs::File;
use std::io::{Read, Seek};
use std::os::unix::process::CommandExt;
use std::path::Path;
use std::process::{Command, Stdio};
use std::time::{Duration, Instant};

pub(super) const VERSION: &str = "1.7.1";
pub(super) const OWNER: &str = "org.nativebuild.owner";
const LIMIT: u64 = 300;

pub(super) fn profile() -> Value {
    json!({
        "user":"1000:1000", "read_only":true, "tmpfs":["/tmp","/data"],
        "network":"none", "dns":false, "drop_capabilities":["ALL"],
        "ports":[], "host_mounts":[], "ssh":false, "cpus":CPU,
        "memory_mib":MEMORY_MIB, "timeout_seconds":LIMIT,
    })
}

pub(super) struct Session<'a> {
    pub(super) request: &'a Request,
    pub(super) signals: &'a task::Interrupts,
    pub(super) root: &'a Path,
    pub(super) tag: String,
    pub(super) index: String,
    pub(super) name: String,
    pub(super) owner: String,
    pub(super) control_lease: Option<File>,
}

pub(super) fn nonce() -> R<String> {
    let mut bytes = [0; 16];
    File::open("/dev/urandom")?.read_exact(&mut bytes)?;
    Ok(format!("{:032x}", u128::from_be_bytes(bytes)))
}

pub(super) fn single(data: &[u8]) -> R<Value> {
    let mut rows: Vec<Value> = serde_json::from_slice(data)?;
    if rows.len() != 1 {
        return Err("Expected exactly one runtime resource".into());
    }
    Ok(rows.remove(0))
}

fn arm64(platform: &Value) -> bool {
    platform["os"] == "linux" && platform["architecture"] == "arm64"
}

pub(super) fn isolation(config: &Value) -> R<()> {
    verify_profile(config, None, "", &Mounts::default(), Path::new(""))
}

pub(super) fn verify_profile(
    config: &Value,
    network: Option<&Network>,
    instance: &str,
    mounts: &Mounts,
    project: &Path,
) -> R<()> {
    let user = &config["initProcess"]["user"]["id"];
    if !arm64(&config["platform"])
        || config["runtimeHandler"] != "container-runtime-linux"
        || config["rosetta"] != false
        || config["virtualization"] != false
        || config["resources"]["cpus"] != CPU
        || config["resources"]["memoryInBytes"] != MEMORY_MIB * 1024 * 1024
    {
        return Err("Unexpected container platform or resource limits".into());
    }
    if user["uid"] != 1000
        || user["gid"] != 1000
        || config["initProcess"]["terminal"] != false
        || config["initProcess"]["supplementalGroups"] != json!([])
        || config["readOnly"] != true
        || config["capDrop"] != json!(["ALL"])
        || config["capAdd"] != json!([])
    {
        return Err("Unexpected container user, capabilities or root permissions".into());
    }
    if config["ssh"] != false || config["publishedSockets"] != json!([]) {
        return Err("Unexpected container host access".into());
    }
    if let Some(network) = network {
        network.verify(config, instance)?;
    } else if !config["dns"].is_null()
        || config["networks"] != json!([])
        || config["publishedPorts"] != json!([])
    {
        return Err("Unexpected container network or host access".into());
    }
    mounts.verify(config, project)
}

impl Session<'_> {
    pub(super) fn command(&self, args: &[&str]) -> R<Command> {
        let identity = &self.request.identity;
        if image::apple_identity(&self.request.layout)? != *identity {
            return Err("Apple runtime identity changed after approval".into());
        }
        let mut cmd = Command::new(
            identity["cli"]["path"]
                .as_str()
                .ok_or("Missing approved CLI")?,
        );
        cmd.env_clear()
            .env(
                "HOME",
                identity["home"]["path"]
                    .as_str()
                    .ok_or("Missing approved home")?,
            )
            .env("PATH", "/usr/bin:/bin:/usr/sbin:/sbin")
            .current_dir(self.root)
            .stdin(Stdio::null())
            .process_group(0)
            .args(args);
        Ok(cmd)
    }

    // Wait for bounded control operations even on cancellation. A killed
    // load/create client can otherwise race cleanup of the newly created object.
    pub(super) fn control(&self, phase: &str, args: &[&str], seconds: u64) -> R<Vec<u8>> {
        let mut cmd = self.command(args)?;
        // These noninteractive mutations never read stdin. Inherit the empty
        // lock file so a surviving CLI keeps the checkout locked until exit
        // even if the controller dies during an import or deletion.
        if matches!(
            args,
            ["image", "load" | "delete", ..]
                | ["network", "create" | "delete", ..]
                | ["create" | "start" | "stop" | "delete", ..]
        ) {
            if let Some(lock) = &self.control_lease {
                cmd.stdin(lock.try_clone()?);
            }
        }
        let mut output = tempfile::tempfile_in(self.root)?;
        cmd.stdout(output.try_clone()?).stderr(Stdio::null());
        let deadline = Instant::now() + Duration::from_secs(seconds);
        let status = task::supervise(&mut cmd, self.signals, || Ok(Instant::now() >= deadline))?
            .ok_or_else(|| format!("Apple {phase} timed out"))?;
        if !status.success() {
            return Err(format!("Apple {phase} failed ({status})").into());
        }
        if output.metadata()?.len() > 8 * 1024 * 1024 {
            return Err(format!("Oversized Apple {phase} response").into());
        }
        output.rewind()?;
        let mut data = Vec::new();
        output.read_to_end(&mut data)?;
        Ok(data)
    }

    pub(super) fn image(&self) -> R<()> {
        let item =
            single(&self.control("image inspection", &["image", "inspect", &self.tag], 10)?)?;
        let config = &item["configuration"];
        if config["name"] != self.tag
            || config["descriptor"]["digest"] != self.index
            || item["variants"].as_array().map(Vec::len) != Some(1)
            || item["variants"][0]["digest"] != self.request.manifest
            || !arm64(&item["variants"][0]["platform"])
        {
            return Err("Imported image does not match the approved manifest".into());
        }
        Ok(())
    }

    pub(super) fn owned(&self) -> R<Value> {
        let item = single(&self.control("container inspection", &["inspect", &self.name], 10)?)?;
        let c = &item["configuration"];
        if item["id"] != self.name || c["id"] != self.name || c["labels"][OWNER] != self.owner {
            return Err("Cannot establish ownership of the runtime instance".into());
        }
        Ok(item)
    }

    fn start(&self) -> R<u8> {
        let item = self.owned()?;
        let c = &item["configuration"];
        if item["status"]["state"] != "stopped"
            || c["image"]["descriptor"]["digest"] != self.index
            || c["image"]["reference"] != self.tag
        {
            return Err("Created instance does not reference the verified image".into());
        }
        isolation(c)?;
        let mut cmd = self.command(&["start", "--attach", &self.name])?;
        let deadline = Instant::now() + Duration::from_secs(LIMIT);
        let status = task::supervise(&mut cmd, self.signals, || {
            Ok(self.signals.cancelled() || Instant::now() >= deadline)
        })?;
        match status {
            Some(code) => Ok(code.code().and_then(|c| u8::try_from(c).ok()).unwrap_or(1)),
            None if self.signals.cancelled() => Ok(130),
            None => Err("Container run timed out".into()),
        }
    }

    fn remove(&self) -> R<()> {
        let item = self.owned()?;
        if item["status"]["state"] != "stopped" {
            // The attached CLI may exit before the VM reports its final state.
            let _ = self.control(
                "stop",
                &["stop", "--signal", "SIGTERM", "--time", "3", &self.name],
                8,
            );
            self.owned()?;
        }
        self.control("delete", &["delete", "--force", &self.name], 10)?;
        Ok(())
    }

    fn create(&self) -> R<u8> {
        self.image()?;
        if self.signals.cancelled() {
            return Ok(130);
        }
        let result = self.create_instance(None, &Mounts::default());
        let run = result.and_then(|_| self.start());
        finish(run, self.remove(), &self.name)
    }

    pub(super) fn create_instance(&self, network: Option<&Network>, mounts: &Mounts) -> R<()> {
        let label = format!("{OWNER}={}", self.owner);
        let cpu = CPU.to_string();
        let memory = format!("{MEMORY_MIB}M");
        let mut args = vec![
            "create",
            "--name",
            &self.name,
            "--label",
            &label,
            "--platform",
            PLATFORM,
            "--uid",
            "1000",
            "--gid",
            "1000",
            "--cpus",
            &cpu,
            "--memory",
            &memory,
        ];
        let flags = network.map(Network::args);
        if let Some(network_args) = &flags {
            args.extend(network_args.iter().map(String::as_str));
        } else {
            args.extend(["--network", "none", "--no-dns"]);
        }
        args.extend(["--cap-drop", "ALL", "--read-only"]);
        mounts.recheck(&self.request.layout)?;
        let storage = mounts.args(&self.request.layout)?;
        args.extend(storage.iter().map(String::as_str));
        args.push(self.tag.as_str());
        self.control("create", &args, 60)?;
        Ok(())
    }

    pub(super) fn version(&self) -> R<()> {
        let version = self.control("version", &["--version"], 5)?;
        if !String::from_utf8_lossy(&version)
            .starts_with(&format!("container CLI version {VERSION} "))
        {
            return Err(format!("This runtime requires Apple Container {VERSION}").into());
        }
        Ok(())
    }

    /// Memory in use and CPU time since the start, as the guest reports them.
    pub(super) fn usage(&self) -> R<[u64; 2]> {
        let args = ["stats", "--no-stream", "--format", "json", &self.name];
        let item = single(&self.control("usage", &args, 15)?)?;
        if item["id"] != self.name {
            return Err("Apple reported another guest".into());
        }
        let read = |key: &str| item[key].as_u64().ok_or("Missing guest usage");
        Ok([read("memoryUsageBytes")?, read("cpuUsageUsec")?])
    }

    fn execute(&self) -> R<u8> {
        if self.signals.cancelled() {
            return Ok(130);
        }
        self.version()?;
        if self.signals.cancelled() {
            return Ok(130);
        }
        let run = self
            .control("image load", &["image", "load", "--input", "image.tar"], 90)
            .and_then(|_| self.create());
        // Never delete an image by tag after a different descriptor took its place.
        let cleanup = self.image().and_then(|()| {
            self.control("image deletion", &["image", "delete", &self.tag], 10)?;
            Ok(())
        });
        finish(run, cleanup, &self.tag)
    }
}

fn finish(result: R<u8>, cleanup: R<()>, resource: &str) -> R<u8> {
    if let Err(error) = cleanup {
        let reason = result.err().map(|e| format!("{e}. ")).unwrap_or_default();
        return Err(format!("{reason}Could not confirm cleanup of {resource}: {error}").into());
    }
    result
}

pub(super) fn run(request: &Request, signals: &task::Interrupts) -> R<u8> {
    let root = tempfile::tempdir()?;
    let tag = format!("localhost/nativebuild:{}", nonce()?);
    let index = image::runtime::stage(&request.layout, root.path(), &request.manifest, &tag)?;
    Session {
        request,
        signals,
        root: root.path(),
        tag,
        index,
        name: format!("nb-{}", nonce()?),
        owner: nonce()?,
        control_lease: None,
    }
    .execute()
}

#[cfg(test)]
mod tests {
    use super::*;
    #[test]
    fn inspect_every_host_boundary_before_start() {
        let config = json!({
            "platform":{"os":"linux","architecture":"arm64"},
            "runtimeHandler":"container-runtime-linux", "rosetta":false,"virtualization":false,
            "resources":{"cpus":2,"memoryInBytes":2147483648u64},
            "initProcess":{"user":{"id":{"uid":1000,"gid":1000}},"terminal":false,"supplementalGroups":[]},
            "readOnly":true,"capAdd":[],"capDrop":["ALL"],"networks":[],"ssh":false,
            "publishedPorts":[],"publishedSockets":[],
            "mounts":[
                {"destination":"/tmp","options":["rw","mode=1777"],"source":"tmpfs","type":{"tmpfs":{}}},
                {"destination":"/data","options":["rw","mode=1777"],"source":"tmpfs","type":{"tmpfs":{}}}
            ],
        });
        isolation(&config).unwrap();
        for (path, bad) in [
            ("/platform/architecture", json!("amd64")),
            ("/resources/memoryInBytes", json!(0)),
            ("/resources/cpus", json!(4)),
            ("/initProcess/user/id/uid", json!(0)),
            ("/initProcess/user/id/gid", json!(0)),
            ("/initProcess/terminal", json!(true)),
            ("/initProcess/supplementalGroups", json!([0])),
            ("/readOnly", json!(false)),
            ("/capDrop", json!([])),
            ("/capAdd", json!(["ALL"])),
            ("/networks", json!([{"network":"default"}])),
            ("/publishedPorts", json!([443])),
            ("/publishedSockets", json!([{}])),
            ("/ssh", json!(true)),
            ("/mounts/1/destination", json!("/tmp")),
            ("/mounts/0/type", json!({"bind":{}})),
            ("/mounts/0/source", json!("/")),
            ("/mounts/0/options", json!(["ro"])),
            ("/mounts", json!([])),
        ] {
            let mut changed = config.clone();
            *changed.pointer_mut(path).unwrap() = bad;
            assert!(isolation(&changed).is_err(), "{path}");
        }
        assert!(single(b"[]").is_err());
        assert!(single(b"[{},{}]").is_err());
    }
}
