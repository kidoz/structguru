//! Redaction policy shared by JSON and console rendering.

use crate::value::Value;
use regex::Regex;
use std::borrow::Cow;
use std::collections::HashMap;

pub(super) const REDACTED: &str = "[REDACTED]";

/// Maximum backtracking steps for an opt-in backtracking pattern before the
/// engine gives up on the current string. Exceeding it fails closed (see
/// [`RedactionPattern::replace_all`]), so a pathological value cannot hang the
/// render path. Mirrors fancy-regex's own default.
const BACKTRACK_LIMIT: usize = 1_000_000;

/// A compiled value-redaction pattern.
///
/// `Linear` wraps the default `regex` engine, which guarantees linear-time
/// matching (no ReDoS) but rejects look-around and backreferences.
/// `Backtracking` wraps `fancy-regex` for those constructs; it is only
/// constructed when the caller explicitly opts in
/// (`allow_backtracking_patterns=True` in Python) and carries
/// [`BACKTRACK_LIMIT`] so evaluation is bounded.
pub enum RedactionPattern {
    Linear(Regex),
    Backtracking(Box<fancy_regex::Regex>),
}

impl RedactionPattern {
    /// Compile with the linear-time engine only.
    pub fn linear(pattern: &str) -> Result<Self, String> {
        Regex::new(pattern)
            .map(Self::Linear)
            .map_err(|err| err.to_string())
    }

    /// Compile with the linear-time engine, falling back to the backtracking
    /// engine (look-around, backreferences) when `allow_backtracking` is set.
    pub fn compile(pattern: &str, allow_backtracking: bool) -> Result<Self, String> {
        match Regex::new(pattern) {
            Ok(re) => Ok(Self::Linear(re)),
            Err(_) if allow_backtracking => Self::backtracking_with_limit(pattern, BACKTRACK_LIMIT),
            Err(err) => Err(err.to_string()),
        }
    }

    pub(super) fn backtracking_with_limit(pattern: &str, limit: usize) -> Result<Self, String> {
        fancy_regex::RegexBuilder::new(pattern)
            .backtrack_limit(limit)
            .build()
            .map(|re| Self::Backtracking(Box::new(re)))
            .map_err(|err| err.to_string())
    }

    /// `replace_all` with the regex crate's group expansion in `replacement`
    /// (`$1`, `${name}`; `$$` for a literal `$`). Borrows `text` back when
    /// nothing matched, so scanning clean text does not allocate. The linear
    /// engine checks `is_match` first: on the short field keys and values that
    /// make up most records it costs about a third of an empty `replace_all`.
    ///
    /// A backtracking pattern whose evaluation errors at match time (backtrack
    /// limit exceeded) fails CLOSED: the entire string becomes `[REDACTED]`.
    /// Emitting a value the configured pattern could not check risks leaking
    /// exactly the data redaction exists to mask.
    pub fn replace_all<'t>(&self, text: &'t str, replacement: &str) -> Cow<'t, str> {
        match self {
            Self::Linear(re) if re.is_match(text) => re.replace_all(text, replacement),
            Self::Linear(_) => Cow::Borrowed(text),
            Self::Backtracking(re) => replace_all_backtracking(re, text, replacement)
                .unwrap_or_else(|| Cow::Owned(REDACTED.to_owned())),
        }
    }
}

/// fancy-regex's `replace_all` panics on evaluation errors; iterate matches
/// manually so a backtrack-limit error surfaces as `None` instead.
fn replace_all_backtracking<'t>(
    re: &fancy_regex::Regex,
    text: &'t str,
    replacement: &str,
) -> Option<Cow<'t, str>> {
    let mut out: Option<String> = None;
    let mut last = 0;
    for caps in re.captures_iter(text) {
        let caps = caps.ok()?;
        let matched = caps.get(0).expect("capture group 0 is the whole match");
        let out = out.get_or_insert_with(|| String::with_capacity(text.len()));
        out.push_str(&text[last..matched.start()]);
        fancy_regex::Expander::default().append_expansion(out, replacement, &caps);
        last = matched.end();
    }
    Some(match out {
        None => Cow::Borrowed(text),
        Some(mut out) => {
            out.push_str(&text[last..]);
            Cow::Owned(out)
        }
    })
}

/// Run every pattern over `text` in declaration order, so later patterns see
/// the output of earlier ones. `None` when no pattern matched.
pub(super) fn apply_patterns(
    text: &str,
    patterns: &[RedactionPattern],
    replacement: &str,
) -> Option<String> {
    let mut current = Cow::Borrowed(text);
    for pattern in patterns {
        let replaced = match pattern.replace_all(&current, replacement) {
            Cow::Owned(replaced) => replaced,
            Cow::Borrowed(_) => continue,
        };
        current = Cow::Owned(replaced);
    }
    match current {
        Cow::Borrowed(_) => None,
        Cow::Owned(redacted) => Some(redacted),
    }
}

/// Internal marker set by `RedactingProcessor`. This constant is the single
/// source of truth: `structguru.redaction.REDACTED_MARKER_KEY` is built from
/// it at import. `strip_redaction_marker` removes it before rendering on the
/// standard path; drop it here too so a user field of the same name never
/// reaches the output.
pub const REDACTED_MARKER_KEY: &str = "_structguru_redacted";

/// Default sensitive keys. This constant is the single source of truth:
/// `structguru.redaction.DEFAULT_SENSITIVE_KEYS` is built from it at import.
///
/// Whole names only (`is_sensitive`): compounds such as `password_hash` or
/// `x-usertoken` do not match, so each common spelling is listed by itself.
pub const DEFAULT_SENSITIVE_KEYS: &[&str] = &[
    "password",
    "passwd",
    "passphrase",
    "pwd",
    "secret",
    "secret_key",
    "client_secret",
    "secret_access_key",
    "token",
    "api_key",
    "apikey",
    "api-key",
    "x-api-key",
    "access_token",
    "refresh_token",
    "auth_token",
    "id_token",
    "jwt",
    "authorization",
    "cookie",
    "set-cookie",
    "session_id",
    "session_key",
    "credential",
    "credentials",
    "credit_card",
    "ssn",
    "private_key",
];

fn is_sensitive(key: &str, keys: &[impl AsRef<str>]) -> bool {
    keys.iter().any(|candidate| {
        let candidate = candidate.as_ref();
        if key.is_ascii() && candidate.is_ascii() {
            // Default keys and ordinary fields need no lowercase allocation.
            candidate.eq_ignore_ascii_case(key)
        } else {
            // Match the Unicode lowercasing used by Python locals redaction,
            // including non-ASCII letters that lowercase to ASCII (e.g. K).
            candidate.to_lowercase() == key.to_lowercase()
        }
    })
}

/// Recursively redact sensitive keys in place (key-based, matches the default
/// `RedactingProcessor`: no value-pattern matching).
fn redact(value: &mut Value, keys: &[impl AsRef<str>]) {
    match value {
        Value::Keyed {
            aliases,
            value: child,
        } => {
            let redacted = if aliases.iter().any(|alias| is_sensitive(alias, keys)) {
                Value::String(REDACTED.to_owned())
            } else {
                redact(child, keys);
                std::mem::replace(child.as_mut(), Value::Null)
            };
            *value = redacted;
        }
        Value::Map(entries) => {
            for (key, child) in entries.iter_mut() {
                if is_sensitive(key, keys) {
                    *child = Value::String(REDACTED.to_owned());
                } else {
                    redact(child, keys);
                }
            }
        }
        Value::List(items) => {
            for item in items.iter_mut() {
                redact(item, keys);
            }
        }
        _ => {}
    }
}

/// Recursively apply regex patterns in place to every map key, string value,
/// and integer at any depth.
///
/// Each compiled pattern runs via `replace_all` in declaration order, so later
/// patterns see the output of earlier ones. An integer is matched against its
/// decimal text (`Value::Raw` included: it only ever carries the digits of an
/// integer outside the `i64` range) and becomes the redacted *string* when a
/// pattern matches, so a 16-digit card number cannot pass as a number.
/// Floats, booleans, and null are not pattern-matched.
///
/// Keys are redacted too: a secret used as a key (an email address mapping to
/// a count) must not survive where the same text as a value would not. When
/// redaction makes keys of one map equal, they collapse into one entry (see
/// [`merge_duplicate_keys`]) so JSON output never repeats a key.
///
/// `replacement` supports the regex crate's group expansion (`$1`, `${name}`;
/// `$$` for a literal `$`), so look-behind-style patterns can be rewritten as
/// capture groups that preserve their prefix, e.g. pattern `(password=)\S+`
/// with replacement `$1[REDACTED]`. The group must wrap the prefix, not the
/// secret — `password=(\S+)` with `$1[REDACTED]` would re-emit the secret.
fn redact_patterns(value: &mut Value, patterns: &[RedactionPattern], replacement: &str) {
    match value {
        Value::Keyed { value, .. } => redact_patterns(value, patterns, replacement),
        Value::Map(entries) => {
            let mut renamed = false;
            for (key, child) in entries.iter_mut() {
                if let Some(redacted) = apply_patterns(key, patterns, replacement) {
                    *key = redacted;
                    renamed = true;
                }
                redact_patterns(child, patterns, replacement);
            }
            if renamed {
                merge_duplicate_keys(entries);
            }
        }
        Value::List(items) => {
            for item in items.iter_mut() {
                redact_patterns(item, patterns, replacement);
            }
        }
        Value::String(text) => {
            if let Some(redacted) = apply_patterns(text, patterns, replacement) {
                *text = redacted;
            }
        }
        Value::Int(number) => {
            let mut digits = [0; 20];
            let digits = integer_text(*number, &mut digits);
            if let Some(redacted) = apply_patterns(digits, patterns, replacement) {
                *value = Value::String(redacted);
            }
        }
        Value::Raw(json) if is_integer_literal(json) => {
            if let Some(redacted) = apply_patterns(json, patterns, replacement) {
                *value = Value::String(redacted);
            }
        }
        _ => {}
    }
}

/// Decimal text of `number` in a stack buffer (20 bytes fit `i64::MIN`), so
/// matching integers does not allocate.
pub(super) fn integer_text(number: i64, buffer: &mut [u8; 20]) -> &str {
    let mut rest = number.unsigned_abs();
    let mut start = buffer.len();
    loop {
        start -= 1;
        buffer[start] = b'0' + (rest % 10) as u8;
        rest /= 10;
        if rest == 0 {
            break;
        }
    }
    if number < 0 {
        start -= 1;
        buffer[start] = b'-';
    }
    std::str::from_utf8(&buffer[start..]).expect("ASCII digits are UTF-8")
}

fn is_integer_literal(json: &str) -> bool {
    let digits = json.strip_prefix('-').unwrap_or(json);
    !digits.is_empty() && digits.bytes().all(|byte| byte.is_ascii_digit())
}

/// Collapse entries whose keys became equal into one: the first occurrence
/// keeps its position and takes the last value, as assigning into a dict
/// would.
fn merge_duplicate_keys(entries: &mut Vec<(String, Value)>) {
    let mut positions: HashMap<String, usize> = HashMap::with_capacity(entries.len());
    let mut merged: Vec<(String, Value)> = Vec::with_capacity(entries.len());
    for (key, value) in entries.drain(..) {
        match positions.get(&key) {
            Some(&position) => merged[position].1 = value,
            None => {
                positions.insert(key.clone(), merged.len());
                merged.push((key, value));
            }
        }
    }
    *entries = merged;
}

/// Strip the marker key, then apply key-based and pattern-based redaction to
/// the user fields shared by both renderers.
pub(super) fn redact_fields(
    mut fields: Vec<(String, Value)>,
    sensitive_keys: Option<&[String]>,
    sensitive_patterns: Option<&[RedactionPattern]>,
    pattern_replacement: Option<&str>,
) -> Vec<(String, Value)> {
    // strip_redaction_marker semantics: the marker key never reaches the renderer.
    fields.retain(|(key, _)| key != REDACTED_MARKER_KEY);
    // Redact against the caller's keys, or the static defaults with zero
    // per-record allocation (comparison is case-insensitive in `is_sensitive`).
    let mut root = Value::Map(fields);
    match sensitive_keys {
        Some(custom) => redact(&mut root, custom),
        None => redact(&mut root, DEFAULT_SENSITIVE_KEYS),
    }
    if let Some(patterns) = sensitive_patterns.filter(|patterns| !patterns.is_empty()) {
        redact_patterns(&mut root, patterns, pattern_replacement.unwrap_or(REDACTED));
    }
    let Value::Map(entries) = root else {
        unreachable!("root is constructed as a map");
    };
    entries
}

pub(super) fn redact_text(
    key: &str,
    text: &str,
    sensitive_keys: Option<&[String]>,
    sensitive_patterns: Option<&[RedactionPattern]>,
    pattern_replacement: Option<&str>,
) -> String {
    let key_is_sensitive = match sensitive_keys {
        Some(custom) => is_sensitive(key, custom),
        None => is_sensitive(key, DEFAULT_SENSITIVE_KEYS),
    };
    if key_is_sensitive {
        return REDACTED.to_owned();
    }
    sensitive_patterns
        .and_then(|patterns| {
            apply_patterns(text, patterns, pattern_replacement.unwrap_or(REDACTED))
        })
        .unwrap_or_else(|| text.to_owned())
}
