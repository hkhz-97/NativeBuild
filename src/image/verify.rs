//! Single-platform OCI exports. Layer contents never become host files.
use crate::R;
use flate2::read::MultiGzDecoder;
use serde_json::{json, Value};
use sha2::{Digest, Sha256};
use std::collections::HashSet;
use std::fs::{self, File};
use std::io::{self, Read, Seek, SeekFrom};
use std::os::unix::fs::{MetadataExt, OpenOptionsExt};
use std::path::Path;
use tar::EntryType;

pub(super) const INDEX: &str = "application/vnd.oci.image.index.v1+json";
pub(super) const MANIFEST: &str = "application/vnd.oci.image.manifest.v1+json";
pub(super) const CONFIG: &str = "application/vnd.oci.image.config.v1+json";
pub(super) const RAW: &str = "application/vnd.oci.image.layer.v1.tar";
pub(super) const GZIP: &str = "application/vnd.oci.image.layer.v1.tar+gzip";
pub(super) const MAX_ARCHIVE: u64 = 8 << 30;
pub(super) const MAX_JSON: u64 = 8 << 20;
const MAX_EXPANDED: u64 = 16 << 30;

fn hex(s: &str) -> bool {
    s.len() == 64
        && s.bytes()
            .all(|b| b.is_ascii_digit() || matches!(b, b'a'..=b'f'))
}

pub(super) fn regular(path: &Path) -> R<File> {
    if !path.symlink_metadata()?.is_file() {
        return Err("Expected a regular OCI file".into());
    }
    Ok(File::options()
        .read(true)
        .custom_flags(nix::libc::O_NOFOLLOW | nix::libc::O_NONBLOCK)
        .open(path)?)
}

/// Preflight the complete outer tar before writing to a private, empty staging directory.
pub fn unpack(archive: &Path, dest: &Path) -> R<()> {
    if !dest.symlink_metadata()?.is_dir() || fs::read_dir(dest)?.next().is_some() {
        return Err("Expected an empty OCI staging directory".into());
    }
    let mut input = regular(archive)?;
    let len = input.metadata()?.len();
    if len > MAX_ARCHIVE || !len.is_multiple_of(512) {
        return Err("Invalid OCI archive size or truncation".into());
    }
    let mut tar = tar::Archive::new(&mut input);
    let mut seen = HashSet::new();
    let mut entries = Vec::new();
    let mut end = 0;
    for (i, entry) in tar.entries_with_seek()?.raw(true).enumerate() {
        let mut entry = entry?;
        let size = entry.size();
        let start = entry.raw_file_position();
        if i >= 4096 || start > len || size > len - start {
            return Err("Oversized or incomplete OCI archive".into());
        }
        end = start + size.next_multiple_of(512);
        let kind = entry.header().entry_type();
        let bytes = entry.path_bytes();
        let path = std::str::from_utf8(&bytes)?;
        if path.starts_with('/') || path.split('/').any(|p| p == "..") {
            return Err("Unsafe OCI archive path".into());
        }
        if kind == EntryType::XHeader && size <= 8192 {
            let mut pax = Vec::new();
            entry.read_to_end(&mut pax)?;
            for field in tar::PaxExtensions::new(&pax) {
                if !matches!(field?.key_bytes(), b"mtime" | b"ctime" | b"atime") {
                    return Err("Unsupported OCI tar extension".into());
                }
            }
            continue;
        }
        let name = path.strip_prefix("./").unwrap_or(path);
        if kind == EntryType::Directory && size == 0 {
            let name = name.strip_suffix('/').unwrap_or(name);
            let name = if name.is_empty() { "." } else { name };
            if matches!(name, "." | "blobs" | "blobs/sha256") && seen.insert(name.to_owned()) {
                continue;
            }
        }
        let valid = match name {
            "index.json" | "oci-layout" | "manifest.json" => size <= MAX_JSON,
            _ => name.strip_prefix("blobs/sha256/").is_some_and(hex),
        };
        if !valid || kind != EntryType::Regular || !seen.insert(name.to_owned()) {
            return Err("Unexpected, duplicate or unsafe OCI archive entry".into());
        }
        entries.push((name.to_owned(), start, size));
    }
    if !seen.contains("index.json")
        || !seen.contains("oci-layout")
        || !(1024..=1024 * 1024).contains(&len.saturating_sub(end))
    {
        return Err("Incomplete OCI archive or invalid tar footer".into());
    }
    input.seek(SeekFrom::Start(end))?;
    let mut footer = Vec::new();
    (&mut input).take(len - end).read_to_end(&mut footer)?;
    if footer.len() as u64 != len - end || footer.iter().any(|b| *b != 0) {
        return Err("Unexpected data after OCI archive".into());
    }
    fs::create_dir(dest.join("blobs"))?;
    fs::create_dir(dest.join("blobs/sha256"))?;
    for (name, start, size) in entries {
        input.seek(SeekFrom::Start(start))?;
        let mut file = File::create_new(dest.join(name))?;
        if io::copy(&mut (&mut input).take(size), &mut file)? != size {
            return Err("Truncated OCI archive entry".into());
        }
    }
    Ok(())
}

fn blob(layout: &Path, desc: &Value) -> R<File> {
    let digest = desc["digest"]
        .as_str()
        .and_then(|s| s.strip_prefix("sha256:"))
        .filter(|s| hex(s))
        .ok_or("Expected a SHA-256 descriptor")?;
    let file = regular(&layout.join("blobs/sha256").join(digest))?;
    if desc["size"].as_u64() != Some(file.metadata()?.len()) {
        return Err("OCI descriptor size mismatch".into());
    }
    Ok(file)
}

pub(super) fn document(file: File) -> R<(Value, String)> {
    let mut bytes = Vec::new();
    file.take(MAX_JSON + 1).read_to_end(&mut bytes)?;
    if bytes.len() as u64 > MAX_JSON {
        return Err("Oversized OCI JSON".into());
    }
    Ok((
        serde_json::from_slice(&bytes)?,
        format!("sha256:{:x}", Sha256::digest(&bytes)),
    ))
}

pub(super) fn referenced(layout: &Path, desc: &Value) -> R<Value> {
    let (value, digest) = document(blob(layout, desc)?)?;
    if desc["digest"] != digest {
        return Err("OCI document digest mismatch".into());
    }
    Ok(value)
}

fn check_platform(value: &Value, arch: &str) -> R<()> {
    if value["os"] != "linux" || value["architecture"] != arch {
        return Err("OCI platform mismatch".into());
    }
    Ok(())
}

// Parse headers while hashing. Never follow or materialize Linux layer paths.
struct Hashed<T>(T, Sha256);

impl<T: Read> Read for Hashed<T> {
    fn read(&mut self, buf: &mut [u8]) -> io::Result<usize> {
        let n = self.0.read(buf)?;
        self.1.update(&buf[..n]);
        Ok(n)
    }
}

fn layer_tar(stream: impl Read, remaining: &mut u64) -> R<String> {
    let mut input = Hashed(stream.take(*remaining + 1), Sha256::new());
    let mut archive = tar::Archive::new(&mut input);
    for entry in archive.entries()?.raw(true) {
        entry?;
    }
    // tar stops after the first zero header. Check the second block and any padding.
    let mut buf = [0; 8192];
    let mut trailing = 0;
    loop {
        let n = input.read(&mut buf)?;
        if n == 0 {
            break;
        }
        if buf[..n].iter().any(|&b| b != 0) {
            return Err("Unexpected data following layer tar".into());
        }
        trailing += n;
    }
    if trailing < 512 || trailing % 512 != 0 || input.0.limit() == 0 {
        return Err("Truncated or oversized layer tar".into());
    }
    *remaining = input.0.limit() - 1;
    Ok(format!("sha256:{:x}", input.1.finalize()))
}

// Return the number of bytes that the layer expands to.
fn layer(layout: &Path, desc: &Value, diff_id: &Value, limit: u64) -> R<u64> {
    let mut left = limit;
    let remaining = &mut left;
    let file = blob(layout, desc)?;
    let (digest, diff) = match desc["mediaType"].as_str() {
        Some(RAW) => {
            let digest = layer_tar(io::BufReader::with_capacity(65536, file), remaining)?;
            (digest.clone(), digest)
        }
        Some(GZIP) => {
            let mut stored = Hashed(file, Sha256::new());
            let stream = io::BufReader::with_capacity(65536, MultiGzDecoder::new(&mut stored));
            let diff = layer_tar(stream, remaining)?;
            (format!("sha256:{:x}", stored.1.finalize()), diff)
        }
        _ => return Err("Unsupported OCI layer format".into()),
    };
    if desc["digest"] != digest || diff_id != &diff {
        return Err("OCI layer digest or DiffID mismatch".into());
    }
    Ok(limit - left)
}

// Check up to four layers at once. Each group shares what earlier groups left
// of the limit, so an oversized image stops after at most one group.
fn expand(layout: &Path, layers: &[Value], diffs: &[Value], limit: u64) -> R<()> {
    const PARALLEL: usize = 4;
    let mut remaining = limit;
    for (descs, diffs) in layers.chunks(PARALLEL).zip(diffs.chunks(PARALLEL)) {
        let used = std::thread::scope(|scope| {
            let workers: Vec<_> = descs
                .iter()
                .zip(diffs)
                .map(|(desc, diff)| {
                    scope.spawn(move || {
                        layer(layout, desc, diff, remaining).map_err(|error| error.to_string())
                    })
                })
                .collect();
            workers
                .into_iter()
                .map(|worker| {
                    worker
                        .join()
                        .unwrap_or_else(|_| Err("OCI layer check failed".into()))
                })
                .collect::<Result<Vec<u64>, String>>()
        })?;
        for bytes in used {
            remaining = remaining
                .checked_sub(bytes)
                .ok_or("Truncated or oversized layer tar")?;
        }
    }
    Ok(())
}

// Directory exports get the same closed set of paths as archive exports.
pub(super) fn inventory(layout: &Path) -> R<HashSet<String>> {
    let mut blobs = HashSet::new();
    for dir in ["", "blobs", "blobs/sha256"] {
        let path = if dir.is_empty() {
            layout.to_owned()
        } else {
            layout.join(dir)
        };
        if !path.symlink_metadata()?.is_dir() {
            return Err("Expected real OCI directories".into());
        }
        for item in fs::read_dir(path)? {
            let item = item?;
            let name = item
                .file_name()
                .into_string()
                .map_err(|_| "Invalid OCI path")?;
            let meta = item.metadata()?;
            if meta.is_dir() && matches!((dir, name.as_str()), ("", "blobs") | ("blobs", "sha256"))
            {
                continue;
            }
            if meta.is_file() && meta.nlink() == 1 {
                if dir.is_empty()
                    && matches!(name.as_str(), "index.json" | "oci-layout" | "manifest.json")
                {
                    continue;
                }
                if dir == "blobs/sha256" && hex(&name) && blobs.len() < 4096 {
                    blobs.insert(format!("sha256:{name}"));
                    continue;
                }
            }
            return Err("Unexpected OCI layout entry".into());
        }
    }
    Ok(blobs)
}

pub fn verify(layout: &Path, platform: &str) -> R<Value> {
    let arch = super::oci::architecture(platform)?;
    let mut unused = inventory(layout)?;
    let (version, _) = document(regular(&layout.join("oci-layout"))?)?;
    if version["imageLayoutVersion"] != "1.0.0" {
        return Err("Unsupported OCI layout version".into());
    }
    let (mut index, index_digest) = document(regular(&layout.join("index.json"))?)?;
    let root_digest = index["manifests"][0]["digest"].clone();
    let mut depth = 0;
    let (manifest, manifest_digest) = loop {
        if depth > 4
            || index["schemaVersion"] != 2
            || index.get("mediaType").is_some_and(|m| m != INDEX)
            || index["manifests"].as_array().map(Vec::len) != Some(1)
        {
            return Err("Expected a single-image OCI index".into());
        }
        let desc = &index["manifests"][0];
        if let Some(target) = desc.get("platform") {
            check_platform(target, arch)?;
        }
        let value = referenced(layout, desc)?;
        unused.remove(desc["digest"].as_str().unwrap());
        match desc["mediaType"].as_str() {
            Some(MANIFEST) => break (value, desc["digest"].clone()),
            Some(INDEX) => index = value,
            _ => return Err("Unexpected OCI index descriptor type".into()),
        }
        depth += 1;
    };
    if manifest["schemaVersion"] != 2
        || manifest.get("mediaType").is_some_and(|m| m != MANIFEST)
        || manifest["config"]["mediaType"] != CONFIG
    {
        return Err("Invalid OCI image manifest".into());
    }
    let config = referenced(layout, &manifest["config"])?;
    check_platform(&config, arch)?;
    unused.remove(manifest["config"]["digest"].as_str().unwrap());
    let layers = manifest["layers"].as_array().ok_or("Expected OCI layers")?;
    let diffs = config["rootfs"]["diff_ids"]
        .as_array()
        .ok_or("Expected OCI DiffIDs")?;
    if config["rootfs"]["type"] != "layers" || layers.len() != diffs.len() || layers.len() > 4096 {
        return Err("Invalid OCI root filesystem or layer count".into());
    }
    let mut stored = MAX_ARCHIVE;
    for desc in layers {
        stored = stored
            .checked_sub(desc["size"].as_u64().ok_or("Missing OCI layer size")?)
            .ok_or("Stored OCI layers exceed the limit")?;
    }
    expand(layout, layers, diffs, MAX_EXPANDED)?;
    for desc in layers {
        unused.remove(desc["digest"].as_str().ok_or("Missing OCI layer digest")?);
    }
    if !unused.is_empty() {
        return Err("Unexpected unreferenced OCI blob".into());
    }
    // Buildx can also include a Docker manifest. Both loaders must see the same image.
    let compat = layout.join("manifest.json");
    if compat.try_exists()? {
        let (table, _) = document(regular(&compat)?)?;
        let path = |desc: &Value| {
            format!(
                "blobs/{}",
                desc["digest"]
                    .as_str()
                    .unwrap_or_default()
                    .replace(':', "/")
            )
        };
        let expected = layers.iter().map(path).collect::<Vec<_>>();
        if table.as_array().map(Vec::len) != Some(1)
            || table[0]["Config"] != path(&manifest["config"])
            || !(table[0]["Layers"] == json!(expected)
                || (expected.is_empty() && table[0]["Layers"].is_null()))
        {
            return Err("Docker manifest disagrees with OCI descriptors".into());
        }
    }
    Ok(json!({
        "manifest_digest": manifest_digest,
        "config_digest": manifest["config"]["digest"],
        "platform": platform,
        "layer_count": layers.len(),
        "root_digest": root_digest,
        "index_digest": index_digest,
    }))
}

#[cfg(test)]
mod tests {
    use super::*;
    use flate2::{write::GzEncoder, Compression};
    use std::{io::Write, os::unix::fs::symlink};
    use tempfile::tempdir;

    #[test]
    fn rejects_non_tar_or_truncated_layers() {
        for data in [vec![1u8; 2048], vec![0u8; 512], vec![0u8; 1250]] {
            let mut remaining = MAX_EXPANDED;
            assert!(layer_tar(&data[..], &mut remaining).is_err());
        }
    }

    fn put(dir: &Path, mime: &str, data: &[u8]) -> R<Value> {
        let hash = format!("{:x}", Sha256::digest(data));
        fs::write(dir.join("blobs/sha256").join(&hash), data)?;
        Ok(json!({"mediaType":mime,"size":data.len(),"digest":format!("sha256:{hash}")}))
    }

    fn nested(dir: &Path, wrong_diff: bool) -> R<Value> {
        fs::create_dir_all(dir.join("blobs/sha256"))?;
        fs::write(dir.join("oci-layout"), r#"{"imageLayoutVersion":"1.0.0"}"#)?;
        let mut tar = tar::Builder::new(Vec::new());
        let mut header = tar::Header::new_ustar();
        header.set_size(3);
        tar.append_data(&mut header, "never-extract-me", &b"abc"[..])?;
        let raw = tar.into_inner()?;
        let mut gzip = GzEncoder::new(Vec::new(), Compression::fast());
        gzip.write_all(&raw)?;
        let compressed = gzip.finish()?;
        let layer = put(dir, GZIP, &compressed)?;
        let bytes = if wrong_diff { &compressed } else { &raw };
        let diff = format!("sha256:{:x}", Sha256::digest(bytes));
        let config = put(
            dir,
            CONFIG,
            &serde_json::to_vec(
                &json!({"architecture":"amd64","os":"linux","rootfs":{"type":"layers","diff_ids":[diff]}}),
            )?,
        )?;
        let compatibility = json!([{
            "Config": format!("blobs/sha256/{}", &config["digest"].as_str().unwrap()[7..]),
            "Layers": [format!("blobs/sha256/{}", &layer["digest"].as_str().unwrap()[7..])]
        }]);
        fs::write(
            dir.join("manifest.json"),
            serde_json::to_vec(&compatibility)?,
        )?;
        let manifest = put(
            dir,
            MANIFEST,
            &serde_json::to_vec(
                &json!({"schemaVersion":2,"mediaType":MANIFEST,"config":config,"layers":[layer]}),
            )?,
        )?;
        let inner = put(
            dir,
            INDEX,
            &serde_json::to_vec(&json!({"schemaVersion":2,"manifests":[manifest]}))?,
        )?;
        let index = json!({"schemaVersion":2,"manifests":[inner]});
        fs::write(dir.join("index.json"), serde_json::to_vec(&index)?)?;
        Ok(index)
    }

    #[test]
    fn parallel_layers_share_one_limit_and_report_any_mismatch() -> R<()> {
        let root = tempdir()?;
        let dir = root.path();
        fs::create_dir_all(dir.join("blobs/sha256"))?;
        let (mut layers, mut diffs, mut total) = (Vec::new(), Vec::new(), 0);
        for size in 1..=6u64 {
            let mut tar = tar::Builder::new(Vec::new());
            let mut header = tar::Header::new_ustar();
            header.set_size(size);
            tar.append_data(&mut header, "file", io::repeat(b'x').take(size))?;
            let raw = tar.into_inner()?;
            total += raw.len() as u64;
            layers.push(put(dir, RAW, &raw)?);
            diffs.push(layers.last().unwrap()["digest"].clone());
        }
        expand(dir, &layers, &diffs, total)?;
        assert!(expand(dir, &layers, &diffs, total - 1).is_err());
        assert!(expand(dir, &layers[..4], &diffs[..4], total * 4 / 6 - 1).is_err());
        for wrong in 0..6 {
            let mut diffs = diffs.clone();
            diffs[wrong] = json!("sha256:0");
            assert!(expand(dir, &layers, &diffs, total).is_err());
        }
        Ok(())
    }

    #[test]
    fn native_layout_checks_platform_and_detects_corruption() -> R<()> {
        let root = tempdir()?;
        let ctx = root.path();
        fs::write(ctx.join("Dockerfile"), "FROM scratch\nCOPY hello /hello\n")?;
        fs::write(ctx.join("hello"), "hello")?;
        let image = ctx.join("image");
        super::super::oci::build(
            super::super::oci::parse(ctx, &["hello".into()])?,
            "linux/arm64",
            &image,
        )?;
        let checked = verify(&image, "linux/arm64")?;
        assert_eq!(checked["layer_count"], 1);
        assert!(verify(&image, "linux/amd64").is_err());
        let file = image
            .join("blobs/sha256")
            .join(&checked["config_digest"].as_str().unwrap()[7..]);
        let mut data = fs::read(&file)?;
        data[0] ^= 1;
        fs::write(&file, &data)?;
        assert!(verify(&image, "linux/arm64").is_err());
        fs::remove_file(&file)?;
        assert!(verify(&image, "linux/arm64").is_err());
        Ok(())
    }

    #[test]
    fn nested_gzip_archive_and_diff_ids() -> R<()> {
        let source = tempdir()?;
        let image = source.path();
        let mut index = nested(image, false)?;
        let scratch = tempdir()?;
        let archive = scratch.path().join("export.tar");
        let mut tar = tar::Builder::new(File::create(&archive)?);
        tar.append_dir_all(".", image)?;
        tar.finish()?;
        let stage = tempdir()?;
        unpack(&archive, stage.path())?;
        let result = verify(stage.path(), "linux/amd64")?;
        assert_eq!(result["root_digest"], index["manifests"][0]["digest"]);
        assert_ne!(result["root_digest"], result["manifest_digest"]);
        assert!(!stage.path().join("never-extract-me").exists());
        assert!(unpack(&archive, stage.path()).is_err());
        let len = archive.metadata()?.len();
        File::options()
            .write(true)
            .open(&archive)?
            .set_len(len - 512)?;
        assert!(unpack(&archive, tempdir()?.path()).is_err());
        assert!(verify(image, "linux/arm64").is_err());
        index["manifests"][0]["size"] = json!(2);
        fs::write(image.join("index.json"), serde_json::to_vec(&index)?)?;
        assert!(verify(image, "linux/amd64").is_err());
        nested(image, true)?;
        assert!(verify(image, "linux/amd64").is_err());
        Ok(())
    }

    #[test]
    fn archive_rejects_unsafe_members_before_writing() -> R<()> {
        let scratch = tempdir()?;
        let archive = scratch.path().join("export.tar");
        for (path, kind) in [
            ("../escape", b'0'),
            ("/index.json", b'0'),
            ("index.json", b'0'),
            ("manifest.json", b'1'),
            ("manifest.json", b'2'),
            ("manifest.json", b'6'),
            ("manifest.json", b'S'),
        ] {
            let mut tar = tar::Builder::new(File::create(&archive)?);
            for (name, t) in [("index.json", b'0'), ("oci-layout", b'0'), (path, kind)] {
                let mut h = tar::Header::new_ustar();
                h.set_size(0);
                h.as_mut_bytes()[..name.len()].copy_from_slice(name.as_bytes());
                h.set_entry_type(tar::EntryType::new(t));
                h.set_cksum();
                tar.append(&h, io::empty())?;
            }
            tar.finish()?;
            let stage = tempdir()?;
            assert!(unpack(&archive, stage.path()).is_err(), "{path} {kind}");
            assert!(fs::read_dir(stage.path())?.next().is_none());
        }
        Ok(())
    }

    #[test]
    fn rejects_redirected_blobs_and_conflicting_docker_metadata() -> R<()> {
        let root = tempdir()?;
        let image = root.path();
        nested(image, false)?;
        let docker = image.join("manifest.json");
        let mut table: Value = serde_json::from_slice(&fs::read(&docker)?)?;
        table[0]["Layers"] = json!(["blobs/sha256/unknown"]);
        fs::write(&docker, serde_json::to_vec(&table)?)?;
        assert!(verify(image, "linux/amd64").is_err());
        fs::remove_file(docker)?;
        verify(image, "linux/amd64")?;
        let external = tempdir()?;
        fs::rename(image.join("blobs"), external.path().join("blobs"))?;
        symlink(external.path().join("blobs"), image.join("blobs"))?;
        assert!(verify(image, "linux/amd64").is_err());
        Ok(())
    }
}
