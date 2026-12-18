//! Conversion between Python's flat wire records and the admission model.
use std::collections::{BTreeMap, HashMap};

pub(crate) use aws_sdk_dynamodb::types::AttributeValue as Attr;

pub(crate) use crate::partition::{Shard, ShardCount};
use crate::{Error, Limit, Request, Result, Window, model::MAX_NUMBER};

pub type Item = HashMap<String, Attr>;
pub type Key = (String, String);
pub type Records = HashMap<Key, Item>;

pub fn key((pk, sk): &Key) -> Item {
    Item::from([("PK".into(), s(pk)), ("SK".into(), s(sk))])
}
pub fn s(v: impl Into<String>) -> Attr {
    Attr::S(v.into())
}
pub fn n(v: impl Into<i128>) -> Attr {
    Attr::N(v.into().to_string())
}
pub fn string<'a>(item: &'a Item, field: &str) -> Option<&'a str> {
    item.get(field)?.as_s().ok().map(String::as_str)
}
pub fn number(item: &Item, field: &str) -> Result<i128> {
    item.get(field)
        .and_then(|v| v.as_n().ok())
        .and_then(|v| v.parse::<i128>().ok())
        .filter(|x| (-MAX_NUMBER..=MAX_NUMBER).contains(x))
        .ok_or_else(|| Error::Corrupt(field.into()))
}
pub fn int(item: &Item, field: &str) -> Result<i64> {
    number(item, field)?
        .try_into()
        .map_err(|_| Error::Corrupt(field.into()))
}
pub fn optional(item: &Item, field: &str) -> Result<Option<i64>> {
    item.contains_key(field)
        .then(|| int(item, field))
        .transpose()
}

pub fn bucket_key(ns: &str, entity: &str, resource: &str) -> Key {
    shard_key(ns, entity, resource, 0)
}
pub fn shard_key(ns: &str, entity: &str, resource: &str, id: usize) -> Key {
    (
        format!("{ns}/BUCKET#{entity}#{resource}#{id}"),
        "#STATE".into(),
    )
}
pub fn keys(ns: &str, entity: &str, resource: &str) -> [Key; 6] {
    let pk = format!("{ns}/ENTITY#{entity}");
    [
        (pk.clone(), format!("#CONFIG#{resource}")),
        (pk.clone(), "#CONFIG#_default_".into()),
        (format!("{ns}/RESOURCE#{resource}"), "#CONFIG".into()),
        (format!("{ns}/SYSTEM#"), "#CONFIG".into()),
        (pk, "#META".into()),
        bucket_key(ns, entity, resource),
    ]
}

#[derive(Clone, Debug)]
pub struct Target {
    pub entity: String,
    pub resource: String,
    pub limits: BTreeMap<String, Limit>,
    pub meta: Item,
    pub bypass: bool,
    pub cascade: bool,
    pub permanent: bool,
    pub explicit: bool,
    pub item: Item,
    pub shard: Shard,
    pub generation: i64,
    pub empty_rates: bool,
}

impl Target {
    pub fn resolve(ns: &str, entity: &str, req: &Request, rows: &Records) -> Result<Self> {
        let keys = keys(ns, entity, &req.resource);
        let meta = rows.get(&keys[4]).cloned().unwrap_or_default();
        let item = rows.get(&keys[5]).cloned().unwrap_or_default();
        let flag = |name: &str| keys[..3].iter().find_map(|k| rows.get(k)?.get(name));
        let bypass = match flag("disabled") {
            Some(Attr::Bool(true)) => return Err(Error::Disabled(req.resource.clone())),
            Some(Attr::S(v)) if v == "bypass" => true,
            None | Some(Attr::Bool(false)) => false,
            _ => return Err(Error::Corrupt("disabled".into())),
        };
        let cascade = string(&meta, "parent_id").is_some()
            && flag("cascade").or_else(|| meta.get("cascade")) == Some(&Attr::Bool(true));
        let mut permanent = false;
        let limits = if let Some(explicit) = &req.limits {
            explicit
                .iter()
                .cloned()
                .map(|l| (l.name.clone(), l))
                .collect()
        } else {
            let mut limits = BTreeMap::new();
            for (i, k) in keys[..4].iter().enumerate() {
                if let Some(row) = rows.get(k) {
                    limits = decode_limits(row, false)?;
                    if !limits.is_empty() {
                        permanent = i < 2;
                        break;
                    }
                }
            }
            limits
        };
        if limits.is_empty() {
            return Err(Error::Invalid(format!(
                "no configured limits for {entity}/{}",
                req.resource
            )));
        }
        Ok(Self {
            entity: entity.into(),
            resource: req.resource.clone(),
            limits,
            meta,
            bypass,
            cascade,
            permanent,
            explicit: req.limits.is_some(),
            shard: count(&item)?.root(),
            generation: optional(&item, "sgen")?.unwrap_or(0),
            empty_rates: false,
            item,
        })
    }

    pub fn parent(&self) -> Option<&str> {
        string(&self.meta, "parent_id").filter(|_| self.cascade)
    }

    pub fn key(&self, ns: &str) -> Key {
        shard_key(ns, &self.entity, &self.resource, self.shard.id())
    }
    pub fn create(&self, ns: &str, now: i64) -> Item {
        let (e, r) = (&self.entity, &self.resource);
        let id = self.shard.id();
        let mut item = key(&shard_key(ns, e, r, id));
        item.extend([
            ("entity_id".into(), s(e)),
            ("resource".into(), s(r)),
            ("GSI2PK".into(), s(format!("{ns}/RESOURCE#{r}"))),
            ("GSI2SK".into(), s(format!("BUCKET#{e}#{id}"))),
            ("GSI3PK".into(), s(format!("{ns}/ENTITY#{e}"))),
            ("GSI3SK".into(), s(format!("BUCKET#{r}#{id}"))),
            ("GSI4PK".into(), s(ns)),
            ("GSI4SK".into(), s(format!("BUCKET#{e}#{r}#{id}"))),
            ("shard_count".into(), n(self.shard.count().divisor())),
            (
                "sgen".into(),
                n(if self.shard.count() > ShardCount::ONE {
                    self.generation
                } else {
                    now
                }),
            ),
            ("xi".into(), n(now)),
            ("rf".into(), n(now)),
        ]);
        item
    }

    pub fn stamp_owner(&self, item: &mut Item) -> Result<()> {
        item.insert("cascade".into(), Attr::Bool(self.cascade));
        if let Some(id) = string(&self.meta, "parent_id") {
            item.insert("parent_id".into(), s(id));
        } else {
            item.remove("parent_id");
        }
        // Python interprets either stamp as proof that META exists, and
        // checks that fact during a raise. Implicit entities have no META.
        if self.meta.is_empty() {
            item.remove("pgen");
            item.remove("pinc");
            return Ok(());
        }
        item.insert("pgen".into(), n(optional(&self.meta, "pgen")?.unwrap_or(0)));
        let inc = string(&self.meta, "pinc")
            .or_else(|| string(&self.meta, "created_at"))
            .unwrap_or("-");
        item.insert("pinc".into(), s(inc));
        Ok(())
    }
}

pub fn decode_limits(item: &Item, bucket: bool) -> Result<BTreeMap<String, Limit>> {
    let mut limits = BTreeMap::new();
    for key in item.keys() {
        let Some(stem) = key.strip_suffix("_cp") else {
            continue;
        };
        let Some((kind, name)) = stem.split_once('_') else {
            continue;
        };
        if !(if bucket {
            kind == "b" && name != "wcu"
        } else {
            kind == "l" || kind == "w"
        }) {
            continue;
        }
        let attr = |field: &str| format!("{stem}_{field}");
        let unit = |field: &str| -> Result<i64> {
            let val = number(item, &attr(field))?;
            let scale = if bucket { 1000 } else { 1 };
            if val % scale != 0 {
                return Err(Error::Corrupt(attr(field)));
            }
            (val / scale)
                .try_into()
                .map_err(|_| Error::Corrupt(attr(field)))
        };
        let params = item
            .get(&attr("sched"))
            .or_else(|| if bucket { item.get("sched") } else { None })
            .map(|v| v.as_s().map_err(|_| Error::Corrupt(attr("sched"))))
            .transpose()?
            .filter(|s| *s != "-")
            .map(|s| {
                crate::Schedule::decode(s, string(item, "sched_tz").unwrap_or("UTC"))
                    .map_err(|e| Error::Corrupt(format!("{}: {e}", attr("sched"))))
            })
            .transpose()?;
        let rate = unit("ra")?;
        let seconds = unit("rp")?;
        let after = optional(item, &attr("rsa"))?;
        let schedule = item
            .get(&attr("rsched"))
            .or_else(|| if bucket { item.get("rsched") } else { None });
        let reset = schedule
            .map(|v| v.as_s().map_err(|_| Error::Corrupt(attr("rsched"))))
            .transpose()?
            .filter(|s| *s != "-");
        let window = match (rate, after, reset) {
            (0, Some(seconds), None) => Window::After(seconds),
            (0, None, Some(compact)) if kind != "w" => Window::Calendar {
                compact: compact.clone(),
                timezone: string(item, "sched_tz").unwrap_or("UTC").into(),
            },
            (amount, None, None) if kind != "w" => Window::Rate { amount, seconds },
            _ => return Err(Error::Corrupt(stem.into())),
        };
        let limit = Limit {
            schedule: params,
            name: name.into(),
            capacity: unit("cp")?,
            window,
            soft: !bucket && item.get(&attr("soft")) == Some(&Attr::Bool(true)),
        };
        limit.validate()?;
        if limits.insert(name.into(), limit).is_some() {
            return Err(Error::Corrupt(name.into()));
        }
    }
    Ok(limits)
}

pub fn version_key() -> Key {
    ("_/SYSTEM#".into(), "#VERSION".into())
}

/// Python stores PEP 440 prereleases in these fields. Feature gates compare
/// the numeric release, as do the Python Lambda reader checks.
fn release(version: &str) -> Result<(u64, u64, u64)> {
    let mut parts = version.split('.');
    let mut read = || {
        parts
            .next()
            .and_then(|p| p.split(|c: char| !c.is_ascii_digit()).next()?.parse().ok())
            .ok_or_else(|| Error::Corrupt(format!("invalid version {version}")))
    };
    Ok((read()?, read()?, read()?))
}

pub fn check_version(rows: &Records, requests: &[Request]) -> Result<()> {
    let record = rows
        .get(&version_key())
        .ok_or_else(|| Error::Unsupported("table has no version record".into()))?;
    if string(record, "schema_version") != Some("0.11.0") {
        return Err(Error::Unsupported("expected DynamoDB schema 0.11.0".into()));
    }
    if let Some(minimum) = string(record, "client_min_version")
        && release(minimum)? > release(env!("CARGO_PKG_VERSION"))?
    {
        return Err(Error::Unsupported(format!(
            "table requires client {minimum}"
        )));
    }
    let after = requests
        .iter()
        .filter_map(|r| r.limits.as_ref())
        .flatten()
        .any(|l| matches!(l.window, Window::After(_)));
    // A Lambda deployment label is independent of the table schema.
    // Match the Python reader gate for explicit reset-after quotas.
    if after
        && string(record, "lambda_version")
            .map(release)
            .transpose()?
            .is_none_or(|version| version < (0, 15, 0))
    {
        return Err(Error::Unsupported(
            "cannot verify duration quota readers".into(),
        ));
    }
    Ok(())
}

pub fn count(item: &Item) -> Result<ShardCount> {
    ShardCount::new(optional(item, "shard_count")?.unwrap_or(1))
}

pub fn check_collapse_version(rows: &Records, own: &str) -> Result<()> {
    let version = rows
        .get(&version_key())
        .and_then(|row| string(row, "lambda_version"));
    if version != Some(own)
        && version
            .map(release)
            .transpose()?
            .is_none_or(|v| v < (0, 19, 0))
    {
        return Err(Error::Unsupported(
            "collapse requires generation-aware readers".into(),
        ));
    }
    Ok(())
}

#[cfg(test)]
mod tests {
    use super::*;

    #[test]
    fn bucket_parameters_are_integral_tokens_and_have_one_recovery_mode() {
        let mut bucket = Item::from([
            ("other_cp".into(), n(5)),
            ("b_x_cp".into(), n(1000)),
            ("b_x_ra".into(), n(1000)),
            ("b_x_rp".into(), n(1000)),
        ]);
        assert_eq!(
            decode_limits(&bucket, true).unwrap(),
            BTreeMap::from([("x".into(), Limit::per_second("x", 1))])
        );
        bucket.insert("b_x_cp".into(), n(1001));
        assert!(matches!(
            decode_limits(&bucket, true), Err(Error::Corrupt(field)) if field == "b_x_cp"
        ));
        bucket.insert("b_x_cp".into(), n(1000));
        bucket.insert("b_x_rsa".into(), n(60));
        assert!(matches!(
            decode_limits(&bucket, true), Err(Error::Corrupt(field)) if field == "b_x"
        ));
    }

    #[test]
    fn conflicting_config_names_and_malformed_disable_flags_fail_closed() {
        let config = Item::from([
            ("l_x_cp".into(), n(10)),
            ("l_x_ra".into(), n(1)),
            ("l_x_rp".into(), n(1)),
            ("w_x_cp".into(), n(10)),
            ("w_x_ra".into(), n(0)),
            ("w_x_rp".into(), n(1)),
            ("w_x_rsa".into(), n(5)),
        ]);
        assert!(matches!(
            decode_limits(&config, false), Err(Error::Corrupt(field)) if field == "x"
        ));
        let row = Item::from([("disabled".into(), s("false"))]);
        let rows = Records::from([(keys("ns", "id", "api")[0].clone(), row)]);
        let request = Request::new("api", [("x", 1)]).with_limits([Limit::per_hour("x", 10)]);
        assert!(matches!(
            Target::resolve("ns", "id", &request, &rows),
            Err(Error::Corrupt(field)) if field == "disabled"
        ));
    }

    #[test]
    fn ordinary_rates_use_the_schema_but_newer_operations_gate_their_readers() {
        let mut rows = Records::from([(
            version_key(),
            Item::from([
                ("schema_version".into(), s("0.11.0")),
                ("lambda_version".into(), s("0.1.0")),
            ]),
        )]);
        let rate = Request::new("api", [("rpm", 1)]).with_limits([Limit::per_minute("rpm", 10)]);
        assert!(check_version(&rows, &[rate]).is_ok());
        let other = Item::from([("schema_version".into(), s("0.10.0"))]);
        assert!(matches!(
            check_version(&Records::from([(version_key(), other)]), &[]),
            Err(Error::Unsupported(_))
        ));
        let quota =
            Request::new("api", [("window", 1)]).with_limits([Limit::quota("window", 10, 90)]);
        assert!(check_version(&rows, &[quota]).is_err());
        assert!(check_collapse_version(&rows, "0.19.0").is_err());
        rows.get_mut(&version_key())
            .unwrap()
            .insert("client_min_version".into(), s("99.0.0"));
        assert!(check_version(&rows, &[]).is_err());
    }
}
