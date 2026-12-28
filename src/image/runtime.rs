//! Prepare one verified local image for import into a per-user runtime.
use super::verify::{self, INDEX, MANIFEST, MAX_ARCHIVE, MAX_JSON};
use crate::R;
use serde_json::{json, Value};
use sha2::{Digest, Sha256};
use std::collections::BTreeSet;
use std::fs::{self, File};
use std::io::{self, Read, Write};
use std::os::unix::fs::MetadataExt;
use std::path::Path;

fn snapshot(input: &Path, layout: &Path) -> R<()> {
    let blobs = verify::inventory(input)?;
    // APFS can snapshot the entire layout. Either way the private copy must
    // pass verification before any of its bytes reach the runtime.
    #[cfg(target_os = "macos")]
    if crate::dependencies::clone_tree(input, layout)? {
        return Ok(());
    }
    fs::create_dir(layout)?;
    fs::create_dir_all(layout.join("blobs/sha256"))?;
    let mut budget = MAX_ARCHIVE;
    let mut copy = |name: &str, limit: u64| -> R<()> {
        let source = verify::regular(&input.join(name))?;
        let meta = source.metadata()?;
        if !meta.is_file() || meta.nlink() != 1 || meta.len() > limit.min(budget) {
            return Err("Invalid or oversized OCI runtime input".into());
        }
        budget -= meta.len();
        let mut dest = File::create_new(layout.join(name))?;
        if io::copy(&mut source.take(meta.len() + 1), &mut dest)? != meta.len() {
            return Err("OCI input changed while staging".into());
        }
        Ok(())
    };
    copy("oci-layout", MAX_JSON)?;
    copy("index.json", MAX_JSON)?;
    if input.join("manifest.json").try_exists()? {
        copy("manifest.json", MAX_JSON)?;
    }
    for digest in blobs {
        copy(&format!("blobs/sha256/{}", &digest[7..]), MAX_ARCHIVE)?;
    }
    Ok(())
}

fn manifest(input: &Path, expected: &str) -> R<Value> {
    let checked = verify::verify(input, "linux/arm64")?;
    if checked["manifest_digest"] != expected {
        return Err("OCI manifest digest mismatch".into());
    }
    // Only dereference a digest that the verifier has validated.
    let path = input.join("blobs/sha256").join(&expected[7..]);
    let (manifest, digest) = verify::document(verify::regular(&path)?)?;
    if digest != expected {
        return Err("OCI manifest digest mismatch".into());
    }
    let config = verify::referenced(input, &manifest["config"])?;
    let settings = &config["config"];
    if settings["User"] != "1000:1000" {
        return Err("Expected OCI image user 1000:1000".into());
    }
    if !settings["Volumes"].is_null()
        && !settings["Volumes"]
            .as_object()
            .is_some_and(|v| v.is_empty())
    {
        return Err("Image-declared volumes are unsupported".into());
    }
    Ok(manifest)
}

pub(crate) fn review(input: &Path, expected: &str) -> R<()> {
    manifest(input, expected).map(|_| ())
}

fn append(tar: &mut tar::Builder<impl Write>, name: &str, size: u64, data: impl Read) -> R<()> {
    let mut header = tar::Header::new_ustar();
    header.set_mode(0o644);
    header.set_size(size);
    header.set_cksum();
    tar.append_data(&mut header, name, data)?;
    Ok(())
}

/// Return the exact index digest to require from the runtime after import.
pub(crate) fn stage(input: &Path, root: &Path, expected: &str, tag: &str) -> R<String> {
    let temp = tempfile::tempdir_in(root).map_err(|_| "Cannot stage the OCI layout")?;
    let layout = temp.path().join("layout");
    snapshot(input, &layout)?;
    let manifest = manifest(&layout, expected)?;
    let blobs = layout.join("blobs/sha256");
    let size = blobs.join(&expected[7..]).metadata()?.len();

    // Apple wraps a bare manifest in its own index. Supply an explicit index
    // so the imported digest is known in advance and independent of the tag.
    let index = serde_json::to_vec(&json!({
        "schemaVersion": 2, "mediaType": INDEX, "manifests": [{
            "mediaType": MANIFEST, "digest": expected, "size": size,
            "platform": {"os":"linux", "architecture":"arm64"}
        }]
    }))?;
    let digest = format!("sha256:{:x}", Sha256::digest(&index));
    let outer = serde_json::to_vec(&json!({
        "schemaVersion": 2, "mediaType": INDEX, "manifests": [{
            "mediaType": INDEX, "digest": digest, "size": index.len(),
            "annotations": {"org.opencontainers.image.ref.name": tag}
        }]
    }))?;
    // Drop all original names, indexes and Docker compatibility metadata.
    // Include each referenced blob once even when layers repeat.
    let mut needed = BTreeSet::from([expected]);
    let layers = manifest["layers"].as_array().ok_or("Missing OCI layers")?;
    for desc in layers.iter().chain([&manifest["config"]]) {
        needed.insert(desc["digest"].as_str().ok_or("Missing OCI digest")?);
    }
    if needed.len() + 3 > 4096 {
        return Err("Too many OCI archive entries".into());
    }
    let scratch =
        tempfile::NamedTempFile::new_in(root).map_err(|_| "Cannot stage the OCI import archive")?;
    let mut tar = tar::Builder::new(io::BufWriter::new(scratch.as_file()));
    let version = br#"{"imageLayoutVersion":"1.0.0"}"#;
    append(&mut tar, "oci-layout", version.len() as u64, &version[..])?;
    append(&mut tar, "index.json", outer.len() as u64, &outer[..])?;
    let path = format!("blobs/sha256/{}", &digest[7..]);
    append(&mut tar, &path, index.len() as u64, &index[..])?;
    for id in needed {
        let path = format!("blobs/sha256/{}", &id[7..]);
        let file = verify::regular(&layout.join(&path))?;
        append(&mut tar, &path, file.metadata()?.len(), file)?;
    }
    tar.into_inner()?.flush()?;
    if scratch.as_file().metadata()?.len() > MAX_ARCHIVE {
        return Err("Oversized OCI import archive".into());
    }
    scratch
        .persist_noclobber(root.join("image.tar"))
        .map_err(|e| e.error)?;
    Ok(digest)
}

#[cfg(test)]
mod tests {
    use super::*;
    use std::os::unix::fs::symlink;
    use tempfile::tempdir;

    fn image(dir: &Path, arch: &str, settings: Value) -> R<String> {
        let blobs = dir.join("blobs/sha256");
        fs::create_dir_all(&blobs)?;
        let put = |media: &str, bytes: &[u8]| -> R<Value> {
            let hash = format!("{:x}", Sha256::digest(bytes));
            fs::write(blobs.join(&hash), bytes)?;
            Ok(json!({"mediaType":media, "digest":format!("sha256:{hash}"), "size":bytes.len()}))
        };
        let layer = put("application/vnd.oci.image.layer.v1.tar", &[0; 1024])?;
        let config = put(
            "application/vnd.oci.image.config.v1+json",
            &serde_json::to_vec(&json!({
                "os":"linux", "architecture":arch, "config":settings,
                "rootfs":{"type":"layers","diff_ids":[layer["digest"],layer["digest"]]}
            }))?,
        )?;
        let manifest = put(
            MANIFEST,
            &serde_json::to_vec(&json!({
                "schemaVersion":2, "mediaType":MANIFEST, "config":config, "layers":[layer,layer]
            }))?,
        )?;
        let mut inner = put(
            INDEX,
            &serde_json::to_vec(&json!({"schemaVersion":2,"manifests":[manifest]}))?,
        )?;
        inner["annotations"] = json!({"com.apple.containerization.image.name":"localhost/keep:v1"});
        fs::write(dir.join("oci-layout"), br#"{"imageLayoutVersion":"1.0.0"}"#)?;
        fs::write(
            dir.join("index.json"),
            serde_json::to_vec(&json!({"schemaVersion":2,"manifests":[inner]}))?,
        )?;
        Ok(manifest["digest"].as_str().unwrap().to_owned())
    }

    #[test]
    fn stages_only_the_verified_manifest_with_a_private_tag() -> R<()> {
        let source = tempdir()?;
        let input = source.path();
        let expected = image(input, "arm64", json!({"User":"1000:1000"}))?;
        let original = fs::read(input.join("index.json"))?;
        review(input, &expected)?;
        let mut digests = BTreeSet::new();
        for tag in ["localhost/test:v1", "localhost/test:v2"] {
            let root = tempdir()?;
            #[cfg(target_os = "macos")]
            if tag.ends_with(":v2") {
                crate::dependencies::UNSUPPORTED_CLONE.set(true);
            }
            let index = stage(input, root.path(), &expected, tag)?;
            let loaded = tempdir()?;
            verify::unpack(&root.path().join("image.tar"), loaded.path())?;
            let report = verify::verify(loaded.path(), "linux/arm64")?;
            assert_eq!(report["manifest_digest"], expected);
            assert_eq!(report["root_digest"], index);
            assert_eq!(report["layer_count"], 2);
            let outer: Value =
                serde_json::from_slice(&fs::read(loaded.path().join("index.json"))?)?;
            assert_eq!(
                outer["manifests"][0]["annotations"],
                json!({"org.opencontainers.image.ref.name":tag})
            );
            digests.insert(index);
        }
        assert_eq!(digests.len(), 1);
        assert_eq!(fs::read(input.join("index.json"))?, original);
        Ok(())
    }

    #[test]
    fn invalid_runtime_profiles_fail_before_import() -> R<()> {
        for (arch, settings) in [
            ("amd64", json!({"User":"1000:1000"})),
            ("arm64", json!({"User":"0:0"})),
            ("arm64", json!({"User":"1000:1000", "Volumes":{"/data":{}}})),
        ] {
            let source = tempdir()?;
            let expected = image(source.path(), arch, settings)?;
            let root = tempdir()?;
            assert!(review(source.path(), &expected).is_err());
            assert!(stage(source.path(), root.path(), &expected, "localhost/test:v1").is_err());
            assert!(!root.path().join("image.tar").exists());
        }
        Ok(())
    }

    #[test]
    fn rejects_digest_changes_links_and_corruption_after_review() -> R<()> {
        let source = tempdir()?;
        let input = source.path();
        let expected = image(input, "arm64", json!({"User":"1000:1000"}))?;
        let root = tempdir()?;
        let prepare = |digest: &str| stage(input, root.path(), digest, "localhost/test:v1");
        review(input, &expected)?;
        let wrong = format!("sha256:{}", "0".repeat(64));
        assert!(prepare(&wrong)
            .unwrap_err()
            .to_string()
            .contains("manifest digest mismatch"));
        let blob = input.join("blobs/sha256").join(&expected[7..]);
        let relocated = root.path().join("outside");
        fs::rename(&blob, &relocated)?;
        symlink(&relocated, &blob)?;
        assert!(prepare(&expected).is_err());
        fs::remove_file(&blob)?;
        fs::hard_link(&relocated, &blob)?;
        assert!(prepare(&expected).is_err());
        fs::remove_file(&relocated)?;
        fs::write(blob, b"broken")?;
        assert!(prepare(&expected).is_err());
        assert!(!root.path().join("image.tar").exists());
        Ok(())
    }
}
