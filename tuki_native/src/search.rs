use rayon::prelude::*;
use regex::Regex;
use std::collections::BTreeMap;
use std::path::{Path, PathBuf};
use std::time::Instant;

use crate::{FoundLines, SearchResult};

/// Files read at a time. Results are joined in order, so equal searches give equal answers.
const BATCH: usize = 256;

pub struct Options {
    pub extensions: Vec<String>,
    pub context: usize,
    pub max_matches: usize,
    pub ignored: Vec<String>,
    pub max_line_length: usize,
    pub max_file_size: u64,
    pub deadline: Instant,
}

enum Outcome {
    /// The lines to show and the number of matches among them.
    Found(FoundLines, usize),
    Nothing,
    TooLarge,
}

pub fn search(pattern: &Regex, root: &Path, options: &Options) -> SearchResult {
    let mut results = Vec::new();
    let mut notices = Vec::new();
    let (mut matches, mut large) = (0, 0);
    let mut files: Box<dyn Iterator<Item = PathBuf>> = if root.is_file() {
        Box::new(std::iter::once(root.to_path_buf()))
    } else {
        Box::new(walk(root, options.ignored.clone(), None, true).filter(|path| wanted(path, &options.extensions)))
    };

    'search: loop {
        let batch: Vec<PathBuf> = files.by_ref().take(BATCH).collect();
        if batch.is_empty() {
            break;
        }
        if Instant::now() > options.deadline {
            notices.push("The search was stopped after 20 seconds, so it is incomplete.".to_string());
            break;
        }
        // One match more than allowed reveals that some are left out.
        let limit = options.max_matches - matches + 1;
        let outcomes: Vec<Outcome> = batch.par_iter().map(|path| search_file(pattern, path, limit, options)).collect();
        for (path, outcome) in batch.into_iter().zip(outcomes) {
            match outcome {
                Outcome::Nothing => {}
                Outcome::TooLarge => large += 1,
                Outcome::Found(mut lines, mut count) => {
                    let left = options.max_matches - matches;
                    if count > left {
                        lines = search_again(pattern, &path, left, options);
                        count = left;
                        matches += count + 1;
                    } else {
                        matches += count;
                    }
                    if !lines.is_empty() {
                        results.push((path, lines));
                    }
                    if matches > options.max_matches {
                        notices.push(format!(
                            "Only the first {} matches are shown; there are more.",
                            options.max_matches
                        ));
                        break 'search;
                    }
                }
            }
        }
    }
    if large > 0 {
        notices.push(format!("{large} files larger than 5 MB were not searched."));
    }
    (results, notices)
}

/// The same file with fewer matches, after earlier files used part of the limit.
fn search_again(pattern: &Regex, path: &Path, limit: usize, options: &Options) -> FoundLines {
    if limit == 0 {
        return Vec::new();
    }
    match search_file(pattern, path, limit, options) {
        Outcome::Found(lines, _) => lines,
        _ => Vec::new(),
    }
}

fn search_file(pattern: &Regex, path: &Path, limit: usize, options: &Options) -> Outcome {
    match std::fs::metadata(path) {
        Ok(info) if info.len() > options.max_file_size => return Outcome::TooLarge,
        Ok(_) => {}
        Err(_) => return Outcome::Nothing,
    }
    let Some(text) = std::fs::read(path).ok().and_then(decode) else {
        return Outcome::Nothing;
    };
    let lines: Vec<&str> = text.split('\n').map(|line| line.strip_suffix('\r').unwrap_or(line)).collect();
    let found: BTreeMap<usize, usize> = lines
        .iter()
        .enumerate()
        .filter_map(|(number, line)| pattern.find(line).map(|m| (number, line[..m.start()].chars().count())))
        .take(limit)
        .collect();
    if found.is_empty() {
        return Outcome::Nothing;
    }
    let mut shown: BTreeMap<usize, ()> = BTreeMap::new();
    for &number in found.keys() {
        for near in number.saturating_sub(options.context)..(number + options.context + 1).min(lines.len()) {
            shown.insert(near, ());
        }
    }
    let output = shown
        .keys()
        .map(|&number| {
            let position = found.get(&number);
            let text = cut(lines[number], position.copied().unwrap_or(0), options.max_line_length);
            (number + 1, position.is_some(), text)
        })
        .collect();
    Outcome::Found(output, found.len())
}

/// Keep the part of a long line around the match.
fn cut(line: &str, position: usize, max_length: usize) -> String {
    let length = line.chars().count();
    if length <= max_length {
        return line.to_string();
    }
    let start = position.saturating_sub(max_length / 3).min(length - max_length);
    let kept: String = line.chars().skip(start).take(max_length).collect();
    let before = if start > 0 { "..." } else { "" };
    let after = if start + max_length < length { "..." } else { "" };
    format!("{before}{kept}{after}")
}

/// Text of a file in UTF-8, UTF-16 with a mark, or a Western single-byte encoding. None for binary files.
fn decode(data: Vec<u8>) -> Option<String> {
    let utf16 = |little: bool| {
        let (pairs, rest) = data[2..].as_chunks::<2>();
        if !rest.is_empty() {
            return None;
        }
        let units = pairs.iter().map(|&pair| if little { u16::from_le_bytes(pair) } else { u16::from_be_bytes(pair) });
        char::decode_utf16(units).collect::<Result<String, _>>().ok()
    };
    if data.starts_with(&[0xEF, 0xBB, 0xBF]) {
        return String::from_utf8(data[3..].to_vec()).ok();
    }
    if data.starts_with(&[0xFF, 0xFE]) {
        return utf16(true);
    }
    if data.starts_with(&[0xFE, 0xFF]) {
        return utf16(false);
    }
    if data[..data.len().min(8192)].contains(&0) {
        return None;
    }
    Some(match String::from_utf8(data) {
        Ok(text) => text,
        Err(error) => decode_ansi(&error.into_bytes()),
    })
}

/// Windows-1252 as Python reads it: files with an undefined byte are Latin-1.
fn decode_ansi(data: &[u8]) -> String {
    const HIGH: &str = "€\u{81}‚ƒ„…†‡ˆ‰Š‹Œ\u{8d}Ž\u{8f}\u{90}‘’“”•–—˜™š›œ\u{9d}žŸ";
    let high: Vec<char> = HIGH.chars().collect();
    let latin = data.iter().any(|byte| [0x81, 0x8D, 0x8F, 0x90, 0x9D].contains(byte));
    data.iter()
        .map(|&byte| match byte {
            0x80..=0x9F if !latin => high[usize::from(byte) - 0x80],
            _ => char::from(byte),
        })
        .collect()
}

fn wanted(path: &Path, extensions: &[String]) -> bool {
    let name = path.file_name().map(|name| name.to_string_lossy().to_lowercase()).unwrap_or_default();
    if is_secret(&name) {
        return false;
    }
    extensions.is_empty()
        || path
            .extension()
            .is_some_and(|extension| extensions.contains(&extension.to_string_lossy().to_lowercase()))
}

/// Hidden files are searched, but credentials must not reach a model by accident.
fn is_secret(name: &str) -> bool {
    let template = [".env.example", ".env.sample", ".env.template"].contains(&name);
    (name == ".env" || (name.starts_with(".env.") && !template))
        || [".pem", ".key", ".p12", ".pfx"].iter().any(|ending| name.ends_with(ending))
        || ["id_rsa", "id_dsa", "id_ecdsa", "id_ed25519", ".netrc", ".npmrc", ".pypirc", ".git-credentials"]
            .contains(&name)
}

/// Files below root in a stable order, without entering ignored folders or links.
fn walk(root: &Path, ignored: Vec<String>, max_depth: Option<usize>, use_gitignore: bool) -> impl Iterator<Item = PathBuf> {
    ignore::WalkBuilder::new(root)
        .standard_filters(false)
        .git_ignore(use_gitignore)
        .git_exclude(use_gitignore)
        .git_global(use_gitignore)
        .parents(use_gitignore)
        .follow_links(false)
        .max_depth(max_depth)
        .sort_by_file_name(|a, b| a.cmp(b))
        .filter_entry(move |entry| {
            entry.depth() == 0 || !ignored.iter().any(|name| entry.file_name() == name.as_str())
        })
        .build()
        .filter_map(Result::ok)
        .filter(|entry| entry.file_type().is_some_and(|kind| kind.is_file()))
        .map(ignore::DirEntry::into_path)
}

pub fn find(
    pattern: &Regex,
    root: &Path,
    whole_path: bool,
    max_depth: usize,
    ignored: Vec<String>,
    limit: usize,
) -> Vec<PathBuf> {
    walk(root, ignored, Some(max_depth.max(1)), false)
        .filter(|path| {
            let text = if whole_path {
                path.strip_prefix(root).unwrap_or(path).to_string_lossy().replace('\\', "/")
            } else {
                path.file_name().map(|name| name.to_string_lossy().into_owned()).unwrap_or_default()
            };
            pattern.is_match(&text)
        })
        .take(limit)
        .collect()
}
