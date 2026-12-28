//! Pull a verified image into a new layout, or publish one to a reviewed tag.
use super::registry::{Call, Credentials, Reference, Session};
use super::verify::{self, CONFIG, GZIP, INDEX, MANIFEST, RAW};
use crate::{
    task::{self, Interrupts},
    R,
};
use serde_json::{json, Value};
use sha2::{Digest, Sha256};
use std::collections::BTreeMap;
use std::fs::{self, File};
use std::io;
use std::path::{Path, PathBuf};

const TYPES: &str = "application/vnd.oci.image.index.v1+json, application/vnd.oci.image.manifest.v1+json, \
    application/vnd.docker.distribution.manifest.list.v2+json, application/vnd.docker.distribution.manifest.v2+json";
const MAX_JSON: u64 = 4 * 1024 * 1024;
const STALE: &str = "Missing or stale transfer approval. Review the same command without --approve";

#[derive(clap::Args)]
pub struct Options {
    /// Where to read credentials for this registry
    #[arg(long, value_enum, default_value_t)]
    credentials: Credentials,
    /// Approval digest from the review
    #[arg(long)]
    approve: Option<String>,
}

fn hash(path: &Path) -> R<String> {
    let mut digest = Sha256::new();
    io::copy(&mut File::open(path)?, &mut digest)?;
    Ok(format!("sha256:{:x}", digest.finalize()))
}

struct Document {
    bytes: Vec<u8>,
    value: Value,
    digest: String,
}

/// Read one manifest or index. `None` means that the tag does not exist.
fn document(session: &Session, wanted: &str, scratch: &Path) -> R<Option<Document>> {
    let body = tempfile::NamedTempFile::new_in(scratch)?;
    let response = session.send(
        &session.url(&format!("manifests/{wanted}")),
        &Call {
            method: "GET",
            accept: TYPES,
            output: Some((body.path(), MAX_JSON)),
            ..Call::default()
        },
    )?;
    match response.status {
        200 => (),
        404 => return Ok(None),
        403 => return Err("The registry denied access to this repository".into()),
        code => return Err(format!("The registry answered {code} for the manifest").into()),
    }
    let bytes = fs::read(body.path())?;
    let digest = format!("sha256:{:x}", Sha256::digest(&bytes));
    let claimed = response.header("docker-content-digest");
    if (wanted.starts_with("sha256:") && wanted != digest)
        || claimed.is_some_and(|claimed| claimed != digest)
    {
        return Err("The registry sent a manifest with another digest".into());
    }
    let value = serde_json::from_slice(&bytes).map_err(|_| "Invalid registry manifest")?;
    Ok(Some(Document {
        bytes,
        value,
        digest,
    }))
}

/// Unique blobs by digest, with their exact sizes.
fn blobs(manifest: &Value) -> R<BTreeMap<String, u64>> {
    if manifest["schemaVersion"] != 2
        || manifest
            .get("mediaType")
            .is_some_and(|kind| kind != MANIFEST)
        || manifest["config"]["mediaType"] != CONFIG
    {
        return Err("Only OCI image manifests are supported".into());
    }
    let layers = manifest["layers"].as_array().ok_or("Missing OCI layers")?;
    if layers
        .iter()
        .any(|layer| layer["mediaType"] != RAW && layer["mediaType"] != GZIP)
    {
        return Err("Unsupported OCI layer format".into());
    }
    let mut found = BTreeMap::new();
    let mut total = 0u64;
    for item in layers.iter().chain([&manifest["config"]]) {
        let digest = item["digest"].as_str().unwrap_or_default();
        let size = item["size"].as_u64().ok_or("Missing OCI blob size")?;
        let hex = digest.strip_prefix("sha256:").unwrap_or_default();
        if hex.len() != 64 || !hex.bytes().all(|b| matches!(b, b'0'..=b'9' | b'a'..=b'f')) {
            return Err("Expected SHA-256 blob digests".into());
        }
        total = total.saturating_add(size);
        if found
            .insert(digest.to_owned(), size)
            .is_some_and(|other| other != size)
        {
            return Err("Conflicting OCI blob sizes".into());
        }
    }
    if total > verify::MAX_ARCHIVE || found.len() > 4096 {
        return Err("The image exceeds the transfer limit".into());
    }
    Ok(found)
}

fn seal(mut review: Value) -> R<(Value, String)> {
    let approval = format!("{:x}", Sha256::digest(serde_json::to_vec(&review)?));
    review["approval"] = json!(approval);
    Ok((review, approval))
}

struct Source {
    /// Digest of the tag or index that was requested.
    root: String,
    manifest: Document,
}

fn resolve(session: &Session, arch: &str, scratch: &Path) -> R<Source> {
    let missing = "The registry has no such image";
    let top = document(session, session.reference.wanted(), scratch)?.ok_or(missing)?;
    let root = top.digest.clone();
    if top.value["mediaType"] != INDEX && !top.value["manifests"].is_array() {
        return Ok(Source {
            root,
            manifest: top,
        });
    }
    let entries = top.value["manifests"]
        .as_array()
        .ok_or("Invalid OCI index")?;
    let mut found = entries.iter().filter(|entry| {
        entry["platform"]["os"] == "linux" && entry["platform"]["architecture"] == arch
    });
    let (Some(entry), None) = (found.next(), found.next()) else {
        return Err("Expected exactly one image for this platform".into());
    };
    let digest = entry["digest"]
        .as_str()
        .filter(|digest| digest.starts_with("sha256:"))
        .ok_or("Expected a SHA-256 manifest digest")?;
    let manifest = document(session, digest, scratch)?.ok_or(missing)?;
    Ok(Source { root, manifest })
}

pub fn pull(source: &str, platform: &str, out: &Path, options: &Options) -> R<u8> {
    let signals = task::interrupts()?;
    let arch = super::oci::architecture(platform)?;
    let reference = Reference::parse(source)?;
    let parent = match out.parent() {
        Some(parent) if parent.as_os_str().is_empty() => Path::new("."),
        Some(parent) => parent,
        None => return Err("Expected a new output directory".into()),
    }
    .canonicalize()?;
    let destination = parent.join(out.file_name().ok_or("Expected an output name")?);
    if destination.symlink_metadata().is_ok() {
        return Err("Choose a new output directory".into());
    }
    let temp = tempfile::tempdir_in(&parent)?;
    let session = Session::open(
        &reference,
        options.credentials,
        false,
        temp.path(),
        &signals,
    )?;
    let found = resolve(&session, arch, temp.path())?;
    let blobs = blobs(&found.manifest.value)?;
    let (review, approval) = seal(json!({
        "action":"pull","source":source,"root_digest":found.root,"platform":platform,
        "manifest_digest":found.manifest.digest,"blobs":blobs.len(),
        "bytes":blobs.values().sum::<u64>(),"output":destination,
        "authenticated":options.credentials != Credentials::None,
        "effects":["download this image","write one new directory"],
    }))?;
    let Some(given) = &options.approve else {
        println!("{review}");
        return Ok(0);
    };
    if *given != approval {
        return Err(STALE.into());
    }
    let layout = temp.path().join("layout");
    let store = layout.join("blobs/sha256");
    fs::create_dir_all(&store)?;
    for (digest, size) in &blobs {
        let path = store.join(&digest[7..]);
        let response = session.send(
            &session.url(&format!("blobs/{digest}")),
            &Call {
                method: "GET",
                // curl treats a limit of zero as no limit.
                output: Some((&path, (*size).max(1))),
                redirects: true,
                ..Call::default()
            },
        )?;
        if response.status != 200 {
            return Err(format!("The registry answered {} for a blob", response.status).into());
        }
        if !path.exists() {
            File::create_new(&path)?;
        }
        if path.metadata()?.len() != *size {
            return Err("The registry sent a blob with another size".into());
        }
    }
    fs::write(
        store.join(&found.manifest.digest[7..]),
        &found.manifest.bytes,
    )?;
    fs::write(
        layout.join("oci-layout"),
        r#"{"imageLayoutVersion":"1.0.0"}"#,
    )?;
    fs::write(
        layout.join("index.json"),
        serde_json::to_vec(&json!({"schemaVersion":2,"mediaType":INDEX,"manifests":[{
            "mediaType":MANIFEST,"digest":found.manifest.digest,"size":found.manifest.bytes.len(),
            "platform":{"os":"linux","architecture":arch}}]}))?,
    )?;
    // This hashes every downloaded blob, so the loop above only compares sizes.
    let verified = verify::verify(&layout, platform)
        .map_err(|error| format!("The registry sent an invalid image. {error}"))?;
    if resolve(&session, arch, temp.path())?.root != found.root {
        return Err("The tag moved during the download. Review it again".into());
    }
    if signals.cancelled() {
        return Err("Transfer cancelled".into());
    }
    crate::workspace::publish_new(&layout, &destination)?;
    println!(
        "{}",
        json!({"status":"ok","action":"pull","output":destination,"image":verified,
            "bytes":blobs.values().sum::<u64>()})
    );
    Ok(0)
}

pub fn push(input: &Path, platform: &str, destination: &str, options: &Options) -> R<u8> {
    let signals = task::interrupts()?;
    let reference = Reference::parse(destination)?;
    let Some(tag) = reference.tag.clone().filter(|_| reference.digest.is_none()) else {
        return Err("Name exactly one destination tag, without a digest".into());
    };
    let layout: PathBuf = input.canonicalize()?;
    let image = verify::verify(&layout, platform)?;
    let digest = image["manifest_digest"]
        .as_str()
        .ok_or("Missing manifest digest")?;
    let store = layout.join("blobs/sha256");
    let body = store.join(&digest[7..]);
    let bytes = fs::read(&body)?;
    let blobs = blobs(&serde_json::from_slice(&bytes)?)?;
    let temp = tempfile::tempdir()?;
    let session = Session::open(&reference, options.credentials, true, temp.path(), &signals)?;
    let before = document(&session, &tag, temp.path())?.map(|found| found.digest);
    let (review, approval) = seal(json!({
        "action":"push","destination":destination,"platform":platform,"manifest_digest":digest,
        "replaces":before,"blobs":blobs.len(),"bytes":blobs.values().sum::<u64>(),
        "authenticated":options.credentials != Credentials::None,
        "effects":["publish this image to this tag for everyone with access"],
    }))?;
    let Some(given) = &options.approve else {
        println!("{review}");
        return Ok(0);
    };
    if *given != approval {
        return Err(STALE.into());
    }
    let result = publish(&session, &store, &blobs, &tag, digest, &before, &signals)?;
    println!("{result}");
    Ok(0)
}

#[allow(clippy::too_many_arguments)]
fn publish(
    session: &Session,
    store: &Path,
    blobs: &BTreeMap<String, u64>,
    tag: &str,
    digest: &str,
    before: &Option<String>,
    signals: &Interrupts,
) -> R<Value> {
    let mut result = json!({"status":"ok","action":"push","manifest_digest":digest});
    if before.as_deref() == Some(digest) {
        result["changed"] = json!(false);
        return Ok(result);
    }
    let (mut uploaded, mut sent, mut reused) = (0, 0, 0);
    for (blob, size) in blobs {
        let head = Call {
            method: "HEAD",
            redirects: true,
            ..Call::default()
        };
        match session
            .send(&session.url(&format!("blobs/{blob}")), &head)?
            .status
        {
            200 => {
                reused += 1;
                continue;
            }
            404 => (),
            code => return Err(format!("The registry answered {code} for a blob").into()),
        }
        let path = store.join(&blob[7..]);
        if hash(&path)? != *blob {
            return Err("The image changed during the upload".into());
        }
        let start = session.send(
            &session.url("blobs/uploads/"),
            &Call {
                method: "POST",
                ..Call::default()
            },
        )?;
        if start.status != 202 {
            return Err(format!("The registry refused an upload ({})", start.status).into());
        }
        let target = session.location(&start)?;
        let separator = if target.contains('?') { '&' } else { '?' };
        let done = session.send(
            &format!("{target}{separator}digest={blob}"),
            &Call {
                method: "PUT",
                content: Some(("application/octet-stream", &path)),
                ..Call::default()
            },
        )?;
        if done.status != 201 {
            return Err(format!("The registry rejected a blob ({})", done.status).into());
        }
        uploaded += 1;
        sent += size;
    }
    // Blobs without a manifest are invisible. Publish only to the reviewed state.
    let scratch = tempfile::tempdir()?;
    let now = document(session, tag, scratch.path())?.map(|found| found.digest);
    if now != *before {
        return Err("The destination tag changed after the review. Nothing was tagged".into());
    }
    if signals.cancelled() {
        return Err("Cancelled before publication".into());
    }
    let manifest = store.join(&digest[7..]);
    if hash(&manifest)? != digest {
        return Err("The image changed during the upload".into());
    }
    let done = session.send(
        &session.url(&format!("manifests/{tag}")),
        &Call {
            method: "PUT",
            content: Some((MANIFEST, &manifest)),
            ..Call::default()
        },
    )?;
    if done.status != 201 {
        return Err(format!("The registry rejected the manifest ({})", done.status).into());
    }
    let published = document(session, tag, scratch.path())?.map(|found| found.digest);
    if published.as_deref() != Some(digest) {
        return Err("The tag does not name this image after publication. Inspect it".into());
    }
    result["changed"] = json!(true);
    result["uploaded_blobs"] = json!(uploaded);
    result["uploaded_bytes"] = json!(sent);
    result["reused_blobs"] = json!(reused);
    Ok(result)
}
