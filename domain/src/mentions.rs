use crate::{Code, Fault, Result, wire::Kind};
use regex::Regex;
use serde_json::{Value, json};
use std::{
    collections::{HashMap, HashSet},
    sync::LazyLock,
};

static EXPLICIT: LazyLock<Regex> =
    LazyLock::new(|| Regex::new(r"@\[([^\r\n]{1,128}?)\]\((mbr_[1-9][0-9]{0,18})\)").unwrap());
static EVERYONE: LazyLock<Regex> =
    LazyLock::new(|| Regex::new(r"(?i)@(all|everyone|所有人|全体成员)").unwrap());

#[derive(Default)]
pub struct Mentions {
    pub members: HashSet<i64>,
    pub references: Vec<Value>,
    pub all: bool,
}
impl Mentions {
    fn add(&mut self, id: i64, name: &str) {
        if self.members.insert(id) {
            self.references.push(Kind::Member.reference(id, name));
        }
    }
}
fn prefix(s: &str, at: usize) -> bool {
    !s[..at]
        .chars()
        .next_back()
        .is_some_and(|c| c.is_alphanumeric() || matches!(c, '_' | '.' | '-' | '\\'))
}
fn suffix(s: &str, end: usize) -> bool {
    !s[end..]
        .chars()
        .next()
        .is_some_and(|c| c.is_alphanumeric() || matches!(c, '_' | '-'))
}

fn mask(buf: &mut [u8]) {
    for c in buf {
        if *c != b'\n' {
            *c = b' ';
        }
    }
}
fn mask_code(s: &str) -> String {
    let mut bytes = s.as_bytes().to_owned();
    let mut start = 0;
    let mut fence = None;
    for line in s.split_inclusive('\n') {
        let value = line.trim_start_matches([' ', '\t']);
        let indent = line.len() - value.len();
        if indent <= 3 {
            if let Some((pos, boundary)) = fence {
                if value.trim_end_matches(['\n', ' ', '\t']) == boundary {
                    mask(&mut bytes[pos..start + line.len()]);
                    fence = None;
                }
            } else if let Some(first @ (b'`' | b'~')) = value.as_bytes().first() {
                let len = value.as_bytes().iter().take_while(|c| *c == first).count();
                if len >= 3 {
                    fence = Some((start, &value[..len]));
                }
            }
        }
        start += line.len();
    }
    let mut i = 0;
    while i < bytes.len() {
        if bytes[i] == b'\\' && bytes.get(i + 1) == Some(&b'@') {
            mask(&mut bytes[i..i + 2]);
            i += 2;
            continue;
        }
        if bytes[i] != b'`' {
            i += 1;
            continue;
        }
        let begin = i;
        while bytes.get(i) == Some(&b'`') {
            i += 1;
        }
        let width = i - begin;
        if let Some(next) = bytes[i..].iter().position(|b| *b == b'`') {
            let j = i + next;
            if bytes[j..].starts_with(&bytes[begin..i]) {
                i = j + width;
                mask(&mut bytes[begin..i]);
            }
        }
    }
    String::from_utf8(bytes).expect("mask starts and ends at ASCII delimiters")
}

pub fn resolve(text: &str, active: &[(i64, String)]) -> Result<Mentions> {
    let mut out = Mentions::default();
    if !text.contains('@') {
        return Ok(out);
    }
    let masked = mask_code(text);
    let mut buf = masked.clone().into_bytes();
    for cap in EXPLICIT.captures_iter(&masked) {
        let m = cap.get(0).unwrap();
        if !prefix(&masked, m.start()) {
            continue;
        }
        let id = Kind::Member.parse(&cap[2])?;
        if let Some((_, name)) = active.iter().find(|(mid, _)| *mid == id) {
            if name != &cap[1] {
                return Err(Fault::new(
                    Code::NameIdMismatch,
                    format!(
                        "Mention name '{}' does not match active member id '{}' (authoritative name: '{name}').",
                        &cap[1], &cap[2]
                    ),
                ));
            }
            out.add(id, name);
        }
        mask(&mut buf[m.range()]);
    }
    let s = String::from_utf8(buf).expect("mention spans are complete characters");
    let mut buf = s.clone().into_bytes();
    for m in EVERYONE.find_iter(&s) {
        if !prefix(&s, m.start()) || m.as_str().is_ascii() && !suffix(&s, m.end()) {
            continue;
        }
        out.all = true;
        mask(&mut buf[m.range()]);
    }
    let mut names = Vec::new();
    let mut by_name: HashMap<&str, Vec<i64>> = HashMap::new();
    for (id, name) in active {
        let ids = by_name.entry(name).or_default();
        if ids.is_empty() {
            names.push(name);
        }
        ids.push(*id);
    }
    names.sort_by_cached_key(|n| std::cmp::Reverse(n.chars().count()));
    let mut scan = String::from_utf8(buf).expect("broadcast spans are complete characters");
    for name in names {
        let needle = format!("@{name}");
        let matches: Vec<_> = scan
            .match_indices(&needle)
            .map(|(i, _)| i..i + needle.len())
            .filter(|r| prefix(&scan, r.start) && suffix(&scan, r.end))
            .collect();
        if matches.is_empty() {
            continue;
        }
        let ids = &by_name[name.as_str()];
        if ids.len() > 1 {
            let candidates = ids
                .iter()
                .map(|&id| Kind::Member.reference(id, name))
                .collect::<Vec<_>>();
            return Err(Fault::new(Code::AmbiguousMention, format!("Multiple members named '{name}'. Use @[name](mbr_...) with the exact member ID from collab_query(chat_detail)."))
                .with_details(json!({ "candidates": candidates })));
        }
        out.add(ids[0], name);
        let mut buf = scan.into_bytes();
        for span in matches {
            mask(&mut buf[span]);
        }
        scan = String::from_utf8(buf).expect("name spans are complete characters");
    }
    Ok(out)
}
#[cfg(test)]
mod tests {
    use super::*;
    #[test]
    fn masked_and_named() {
        let users = [(1, "研究员".into()), (2, "研究员".into()), (3, "研究员2".into())];
        let out = resolve(
            "`@all` \n~~~rust\n@all\n~~~\n\\@all @研究员2 @[研究员](mbr_1) foo@all.com",
            &users,
        )
        .unwrap();
        assert_eq!(out.members, HashSet::from([1, 3]));
        assert!(!out.all);
        assert!(resolve("@研究员", &users).is_err());
        assert!(resolve("@[别名](mbr_1)", &users).is_err());
        assert!(resolve("@所有人消息", &users).unwrap().all);
    }
}
