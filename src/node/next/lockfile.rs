//! Keep the root declarations and locked versions of direct dependencies.
//! The complete lockfile still participates in source approval.
use serde_core::de::{DeserializeSeed, Deserializer, MapAccess, SeqAccess, Visitor};
use serde_json::{Map, Value};

pub(super) fn read(bytes: &[u8], manifest: &Value) -> serde_json::Result<Value> {
    let mut json = serde_json::Deserializer::from_slice(bytes);
    let lock = Fields::Lock(manifest).deserialize(&mut json)?;
    json.end()?;
    Ok(lock)
}

#[derive(Clone, Copy)]
enum Fields<'a> {
    Lock(&'a Value),
    Packages(&'a Value),
    Project,
    Installed,
    Discard,
}

impl<'de> DeserializeSeed<'de> for Fields<'_> {
    type Value = Value;

    fn deserialize<D: Deserializer<'de>>(self, d: D) -> Result<Value, D::Error> {
        // IgnoredAny would skip UTF-8, surrogate, numeric range and depth checks.
        d.deserialize_any(self)
    }
}

impl<'de> Visitor<'de> for Fields<'_> {
    type Value = Value;

    fn expecting(&self, f: &mut std::fmt::Formatter) -> std::fmt::Result {
        f.write_str("any valid JSON value")
    }

    fn visit_map<M: MapAccess<'de>>(self, mut map: M) -> Result<Value, M::Error> {
        if matches!(self, Self::Discard) {
            while map.next_entry_seed(Self::Discard, Self::Discard)?.is_some() {}
            return Ok(Value::Null);
        }

        let mut kept = Map::new();
        while let Some(key) = map.next_key::<String>()? {
            let value = match (self, key.as_str()) {
                (Self::Lock(manifest), "packages") => {
                    map.next_value_seed(Self::Packages(manifest))?
                }
                (Self::Packages(_), "") => map.next_value_seed(Self::Project)?,
                (Self::Packages(manifest), path)
                    if path
                        .strip_prefix("node_modules/")
                        .is_some_and(|name| super::declaration(manifest, name).is_some()) =>
                {
                    map.next_value_seed(Self::Installed)?
                }
                (Self::Project, "dependencies" | "devDependencies")
                | (Self::Installed, "version") => map.next_value()?,
                _ => {
                    map.next_value_seed(Self::Discard)?;
                    continue;
                }
            };
            // Match serde_json::Value for duplicate keys, including escaped spellings.
            kept.insert(key, value);
        }
        Ok(Value::Object(kept))
    }

    fn visit_seq<S: SeqAccess<'de>>(self, mut seq: S) -> Result<Value, S::Error> {
        while seq.next_element_seed(Self::Discard)?.is_some() {}
        Ok(Value::Null)
    }

    // Scalars in place of a package map have no fields for local_tool to read.
    fn visit_bool<E>(self, _: bool) -> Result<Value, E> {
        Ok(Value::Null)
    }
    fn visit_str<E>(self, _: &str) -> Result<Value, E> {
        Ok(Value::Null)
    }
    fn visit_i64<E>(self, _: i64) -> Result<Value, E> {
        Ok(Value::Null)
    }
    fn visit_u64<E>(self, _: u64) -> Result<Value, E> {
        Ok(Value::Null)
    }
    fn visit_f64<E>(self, _: f64) -> Result<Value, E> {
        Ok(Value::Null)
    }
    fn visit_unit<E>(self) -> Result<Value, E> {
        Ok(Value::Null)
    }
}

#[cfg(test)]
mod tests {
    use super::*;
    use serde_json::json;

    #[test]
    fn escaped_and_repeated_lock_entries_use_the_last_value() {
        let manifest = json!({"dependencies":{"next":"1"},"devDependencies":{"eslint":"2"}});
        let bytes = br#"{
            "packages":{"node_modules/next":{"version":"stale"}},
            "packag\u0065s":{
                "":{"dependencies":{"next":"1"},"devDependencies":{"eslint":"2"}},
                "node_modules/next":{"version":"0","vers\u0069on":"1","license":"ISC"},
                "node_modules/eslint":{"version":"2"},
                "node_modules/esl\u0069nt":false,
                "node_modules/unrelated":{"version":"3","extra":[0,-1,1.2,null,false]}
            }
        }"#;
        let lock = read(bytes, &manifest).unwrap();
        assert_eq!(lock["packages"][""], manifest);
        assert_eq!(
            lock["packages"]["node_modules/next"],
            json!({"version":"1"})
        );
        assert!(lock["packages"]["node_modules/eslint"]["version"].is_null());
        assert!(lock["packages"].get("node_modules/unrelated").is_none());
    }

    #[test]
    fn discarded_records_must_be_valid_json() {
        let deep = format!("{}0{}", "[".repeat(128), "]".repeat(128));
        for data in [
            b"\x22\xff\x22".as_slice(),
            br#"{"\uD800":1}"#,
            br#""\uDC00""#,
            b"1e500",
            b"[1,]",
            deep.as_bytes(),
        ] {
            let bytes = [br#"{"packages":{"unrelated":"#.as_slice(), data, b"}}"].concat();
            let original = serde_json::from_slice::<Value>(&bytes).unwrap_err();
            assert_eq!(
                read(&bytes, &Value::Null).unwrap_err().to_string(),
                original.to_string()
            );
        }
        assert!(read(b"{} trailing", &Value::Null).is_err());
    }
}
