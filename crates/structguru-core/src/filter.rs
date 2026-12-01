//! Pre-render record filters: sampling and rate limiting.
//!
//! These run *before* `render_line`, so a dropped record costs zero rendering.
//! A [`Pipeline`] composes filters and keeps distinct drop counters (sampled vs
//! rate-limited), separate from the writer's transport-level `dropped` counter.

use std::collections::{HashMap, VecDeque};
use std::hash::{DefaultHasher, Hash, Hasher};
use std::sync::Mutex;
use std::time::{Duration, Instant};

/// Outcome of a pre-render filter check.
#[derive(Debug, Clone, Copy, PartialEq, Eq)]
pub enum Decision {
    Keep,
    Drop,
}

/// A pre-render filter deciding whether a record should be rendered.
pub trait RecordFilter: Send + Sync {
    /// Inspect `key` (the rate-limit grouping key, usually the formatted message)
    /// and `level` (the record's numeric level, as in `logging`) and return
    /// `Keep` or `Drop`.
    fn allow(&self, key: &str, level: u32) -> Decision;
}

/// Numeric level for a method name; unknown names rank as `info`.
pub fn method_level_number(method: &str) -> u32 {
    u32::from(crate::level_number(method).unwrap_or(20))
}

/// Probabilistic sampler: keeps a record with probability `rate`.
///
/// With `max_level_num` set, only records at or below that level are sampled;
/// more severe records always pass — the native analog of wrapping
/// `SamplingProcessor` in `ConditionalProcessor(max_level=...)`. Levels
/// compare by number, so a custom stdlib level between two named ones ranks
/// by its own value.
pub struct Sampler {
    rate: f64,
    max_level_num: Option<u32>,
}

impl Sampler {
    /// `rate` is the fraction of records to keep (`0.0`–`1.0`); `1.0` keeps all.
    /// `max_level` is the method name of the highest level that is sampled.
    pub fn new(rate: f64, max_level: Option<&str>) -> Self {
        Self {
            rate: rate.clamp(0.0, 1.0),
            max_level_num: max_level.map(method_level_number),
        }
    }
}

impl RecordFilter for Sampler {
    fn allow(&self, _key: &str, level: u32) -> Decision {
        if let Some(max) = self.max_level_num
            && level > max
        {
            return Decision::Keep;
        }
        if self.rate >= 1.0 {
            return Decision::Keep;
        }
        if self.rate <= 0.0 {
            return Decision::Drop;
        }
        if fastrand::f64() < self.rate {
            Decision::Keep
        } else {
            Decision::Drop
        }
    }
}

/// Keys the limiter tracks at most; beyond this the least recently seen are
/// evicted so a stream of unique messages cannot grow memory for a period.
pub const RATE_LIMIT_MAX_KEYS: usize = 8192;

/// Fixed-size identity of one rate-limit key (the formatted message).
///
/// The table holds at most `max_keys` entries, but a message of any length
/// used to be its own key, so a stream of large unique messages grew memory
/// with their size and eviction copied every one of them. A 128-bit digest
/// keeps both independent of the message; two messages sharing a digest is a
/// 2^-128 coincidence that could only group them under one limit.
fn key_id(key: &str) -> u128 {
    let mut low = DefaultHasher::new();
    key.hash(&mut low);
    // A salted second pass: the halves share no prefix.
    let mut high = DefaultHasher::new();
    high.write_u64(0x5374_7275_6374_6775);
    key.hash(&mut high);
    u128::from(low.finish()) | (u128::from(high.finish()) << 64)
}

/// Sliding-window rate limiter keyed by the formatted message.
///
/// Allows at most `max_count` records per key within `period`. Stale buckets are
/// pruned lazily on access and periodically garbage-collected, mirroring the
/// Python `RateLimitingProcessor` semantics. The key table is capped at
/// `max_keys` entries; when a new key would exceed it, stale buckets are swept
/// and then the least recently seen tenth of the table is evicted. Each entry
/// stores a [`key_id`] digest, never the message, so the table's memory does
/// not depend on how long the messages are.
pub struct RateLimiter {
    max_count: usize,
    period: Duration,
    max_keys: usize,
    buckets: Mutex<RateLimiterState>,
}

/// One key's sliding window plus when the key was last offered a record,
/// dropped or kept, so eviction spares keys that are actively being limited.
#[derive(Default)]
struct Bucket {
    hits: VecDeque<Instant>,
    last_seen: Option<Instant>,
}

struct RateLimiterState {
    /// Per-key sliding-window timestamps, by message digest.
    timestamps: HashMap<u128, Bucket>,
    /// Bounded GC frequency so sweeping does not dominate the hot path.
    cleanup_counter: u64,
    cleanup_interval: u64,
}

impl RateLimiter {
    /// `max_count` records per `period`; both must be positive.
    pub fn new(max_count: usize, period: Duration) -> Self {
        Self::with_max_keys(max_count, period, RATE_LIMIT_MAX_KEYS)
    }

    /// Like [`RateLimiter::new`] with an explicit key-table cap (at least 1).
    pub fn with_max_keys(max_count: usize, period: Duration, max_keys: usize) -> Self {
        Self {
            max_count,
            period,
            max_keys: max_keys.max(1),
            buckets: Mutex::new(RateLimiterState {
                timestamps: HashMap::new(),
                cleanup_counter: 0,
                cleanup_interval: 1000,
            }),
        }
    }

    fn allow_key(&self, key: &str, now: Instant) -> Decision {
        let id = key_id(key);
        let mut state = self
            .buckets
            .lock()
            .unwrap_or_else(|poisoned| poisoned.into_inner());
        let cutoff = now.checked_sub(self.period);

        // Prune the candidate bucket up to the window edge.
        if let Some(cutoff) = cutoff
            && let Some(bucket) = state.timestamps.get_mut(&id)
        {
            while bucket.hits.front().is_some_and(|&t| t <= cutoff) {
                bucket.hits.pop_front();
            }
        }

        if !state.timestamps.contains_key(&id) && state.timestamps.len() >= self.max_keys {
            if let Some(cutoff) = cutoff {
                sweep_stale(&mut state, cutoff);
            }
            if state.timestamps.len() >= self.max_keys {
                evict_least_recent(&mut state, self.max_keys - self.max_keys / 10);
            }
        }
        let bucket = state.timestamps.entry(id).or_default();
        bucket.last_seen = Some(now);
        if bucket.hits.len() >= self.max_count {
            return Decision::Drop;
        }
        bucket.hits.push_back(now);

        // Periodic GC of all stale buckets, mirroring the Python processor.
        state.cleanup_counter += 1;
        if state.cleanup_counter >= state.cleanup_interval {
            state.cleanup_counter = 0;
            if let Some(cutoff) = cutoff {
                sweep_stale(&mut state, cutoff);
            }
        }

        Decision::Keep
    }

    #[cfg(test)]
    fn tracked_keys(&self) -> usize {
        self.buckets
            .lock()
            .unwrap_or_else(|poisoned| poisoned.into_inner())
            .timestamps
            .len()
    }
}

/// Drop timestamps at or before `cutoff` from every bucket and remove empty buckets.
fn sweep_stale(state: &mut RateLimiterState, cutoff: Instant) {
    state.timestamps.retain(|_, bucket| {
        while bucket.hits.front().is_some_and(|&t| t <= cutoff) {
            bucket.hits.pop_front();
        }
        !bucket.hits.is_empty()
    });
}

/// Shrink the key table to `keep` entries, dropping those seen least recently.
/// Keys are digests, so selecting them allocates one small vector and copies
/// no message text.
fn evict_least_recent(state: &mut RateLimiterState, keep: usize) {
    let excess = state.timestamps.len().saturating_sub(keep);
    if excess == 0 {
        return;
    }
    let mut by_age: Vec<(Option<Instant>, u128)> = state
        .timestamps
        .iter()
        .map(|(key, bucket)| (bucket.last_seen, *key))
        .collect();
    by_age.sort_unstable_by_key(|(last, _)| *last);
    for (_, key) in by_age.into_iter().take(excess) {
        state.timestamps.remove(&key);
    }
}

impl RecordFilter for RateLimiter {
    fn allow(&self, key: &str, _level: u32) -> Decision {
        self.allow_key(key, Instant::now())
    }
}

/// Drop accounting for a [`Pipeline`], distinct from the writer's counters.
#[derive(Debug, Clone, Copy, Default, PartialEq, Eq)]
pub struct FilterStats {
    pub sampled: u64,
    pub rate_limited: u64,
}

/// A filter stage in a [`Pipeline`]. Carries the kind so the pipeline can
/// increment the right counter without dynamic dispatch on the accounting path.
enum Stage {
    Sampler(Sampler),
    RateLimiter(RateLimiter),
}

/// Composed pre-render filter chain.
///
/// Filters run in declaration order; the first `Drop` wins and is attributed to
/// that filter's counter. When no filter drops, rendering proceeds.
pub struct Pipeline {
    stages: Vec<Stage>,
    stats: Mutex<FilterStats>,
}

impl Pipeline {
    /// Build from config. `sample_rate < 1.0` adds a sampler stage (level-gated
    /// when `sample_max_level` is set); `rate_limit_max` adds a rate limiter stage.
    pub fn new(
        sample_rate: f64,
        sample_max_level: Option<&str>,
        rate_limit_max: Option<usize>,
        rate_limit_period: Duration,
    ) -> Self {
        let mut stages = Vec::new();
        if sample_rate < 1.0 {
            stages.push(Stage::Sampler(Sampler::new(sample_rate, sample_max_level)));
        }
        if let Some(max_count) = rate_limit_max {
            stages.push(Stage::RateLimiter(RateLimiter::new(
                max_count,
                rate_limit_period,
            )));
        }
        Self {
            stages,
            stats: Mutex::new(FilterStats::default()),
        }
    }

    /// Returns `false` when any stage drops the record. `level` is the
    /// record's numeric level; see [`method_level_number`] for method names.
    pub fn allow(&self, key: &str, level: u32) -> bool {
        for stage in &self.stages {
            let (decision, sampled, rate_limited) = match stage {
                Stage::Sampler(f) => {
                    let d = f.allow(key, level);
                    (d, d == Decision::Drop, false)
                }
                Stage::RateLimiter(f) => {
                    let d = f.allow(key, level);
                    (d, false, d == Decision::Drop)
                }
            };
            if decision == Decision::Drop {
                let mut stats = self
                    .stats
                    .lock()
                    .unwrap_or_else(|poisoned| poisoned.into_inner());
                if sampled {
                    stats.sampled += 1;
                }
                if rate_limited {
                    stats.rate_limited += 1;
                }
                return false;
            }
        }
        true
    }

    /// Whether any filter stage is configured.
    pub fn is_empty(&self) -> bool {
        self.stages.is_empty()
    }

    /// Snapshot of drop counters.
    pub fn stats(&self) -> FilterStats {
        *self
            .stats
            .lock()
            .unwrap_or_else(|poisoned| poisoned.into_inner())
    }
}

#[cfg(test)]
mod tests {
    use super::*;

    #[test]
    fn poisoned_rate_state_keeps_enforcing_the_existing_window() {
        let limiter = RateLimiter::new(1, Duration::from_secs(60));
        assert_eq!(limiter.allow("same", 20), Decision::Keep);
        let poisoned = std::panic::catch_unwind(std::panic::AssertUnwindSafe(|| {
            let _guard = limiter.buckets.lock().unwrap();
            panic!("injected rate state poison");
        }));
        assert!(poisoned.is_err());
        assert_eq!(limiter.allow("same", 20), Decision::Drop);
        assert_eq!(limiter.allow("other", 20), Decision::Keep);
        assert_eq!(limiter.tracked_keys(), 2);
    }

    #[test]
    fn poisoned_filter_stats_remain_readable_and_incrementable() {
        let pipeline = Pipeline::new(0.0, None, None, Duration::from_secs(1));
        let poisoned = std::panic::catch_unwind(std::panic::AssertUnwindSafe(|| {
            let _guard = pipeline.stats.lock().unwrap();
            panic!("injected filter statistics poison");
        }));
        assert!(poisoned.is_err());
        assert!(!pipeline.allow("record", 20));
        assert_eq!(pipeline.stats().sampled, 1);
    }

    #[test]
    fn sampler_rate_zero_drops_all() {
        let s = Sampler::new(0.0, None);
        for _ in 0..100 {
            assert_eq!(s.allow("k", 20), Decision::Drop);
        }
    }

    #[test]
    fn sampler_rate_one_keeps_all() {
        let s = Sampler::new(1.0, None);
        for _ in 0..100 {
            assert_eq!(s.allow("k", 20), Decision::Keep);
        }
    }

    #[test]
    fn sampler_rate_half_is_statistically_bounded() {
        // Mirror the Python test/test_sampling.py statistical bound.
        let s = Sampler::new(0.5, None);
        let mut kept = 0;
        for _ in 0..1000 {
            if s.allow("k", 20) == Decision::Keep {
                kept += 1;
            }
        }
        assert!(kept > 300 && kept < 700, "kept={kept}");
    }

    #[test]
    fn sampler_max_level_gates_sampling_to_low_levels() {
        // rate=0 would drop everything, but only records <= INFO are sampled.
        let s = Sampler::new(0.0, Some("info"));
        for (method, expected) in [
            ("debug", Decision::Drop),
            ("info", Decision::Drop),
            ("success", Decision::Drop),
            ("warning", Decision::Keep),
            ("error", Decision::Keep),
            ("critical", Decision::Keep),
        ] {
            assert_eq!(
                s.allow("k", method_level_number(method)),
                expected,
                "{method}"
            );
        }
    }

    #[test]
    fn sampler_max_level_ranks_custom_levels_by_number() {
        // A stdlib level between INFO (20) and WARNING (30) is more severe
        // than INFO, so it is never sampled.
        let s = Sampler::new(0.0, Some("info"));
        assert_eq!(s.allow("k", 19), Decision::Drop);
        assert_eq!(s.allow("k", 20), Decision::Drop);
        assert_eq!(s.allow("k", 21), Decision::Keep);
        assert_eq!(s.allow("k", 25), Decision::Keep);
    }

    #[test]
    fn unknown_method_names_rank_as_info() {
        assert_eq!(method_level_number("notice"), 20);
        assert_eq!(method_level_number("WARN"), 30);
    }

    #[test]
    fn pipeline_level_gated_sampler_counts_only_gated_drops() {
        let p = Pipeline::new(0.0, Some("debug"), None, Duration::from_secs(60));
        assert!(!p.allow("k", 10));
        assert!(p.allow("k", 20));
        assert!(p.allow("k", 40));
        let stats = p.stats();
        assert_eq!(stats.sampled, 1);
    }

    #[test]
    fn rate_limiter_allows_under_limit_then_drops() {
        let r = RateLimiter::new(3, Duration::from_secs(60));
        let now = Instant::now();
        assert_eq!(r.allow_key("alpha", now), Decision::Keep);
        assert_eq!(r.allow_key("alpha", now), Decision::Keep);
        assert_eq!(r.allow_key("alpha", now), Decision::Keep);
        assert_eq!(r.allow_key("alpha", now), Decision::Drop);
    }

    #[test]
    fn rate_limiter_keys_are_independent() {
        let r = RateLimiter::new(1, Duration::from_secs(60));
        let now = Instant::now();
        assert_eq!(r.allow_key("alpha", now), Decision::Keep);
        assert_eq!(r.allow_key("beta", now), Decision::Keep);
        // alpha is exhausted; beta is independent.
        assert_eq!(r.allow_key("alpha", now), Decision::Drop);
        assert_eq!(r.allow_key("beta", now), Decision::Drop);
    }

    #[test]
    fn rate_limiter_digests_group_identical_messages_only() {
        let id = key_id("request id=1");
        assert_eq!(id, key_id("request id=1"));
        assert_ne!(id, key_id("request id=2"));
        assert_ne!(id, key_id("request id=1 "));
        assert_ne!(key_id("a"), key_id("b"));
        // The table key is a fixed-size digest, never the message text.
        assert_eq!(std::mem::size_of_val(&id), 16);
    }

    #[test]
    fn rate_limiter_key_table_is_capped_and_keeps_hot_keys() {
        let limiter = RateLimiter::with_max_keys(2, Duration::from_secs(60), 100);
        let start = Instant::now();
        // A hot key seen throughout must survive eviction and stay limited.
        assert_eq!(limiter.allow_key("hot", start), Decision::Keep);
        for i in 0..1_000 {
            let now = start + Duration::from_millis(i);
            assert_eq!(
                limiter.allow_key(&format!("unique {i}"), now),
                Decision::Keep
            );
            if i % 50 == 0 {
                limiter.allow_key("hot", now);
            }
        }
        assert!(
            limiter.tracked_keys() <= 100,
            "table grew to {}",
            limiter.tracked_keys()
        );
        assert_eq!(
            limiter.allow_key("hot", start + Duration::from_secs(1)),
            Decision::Drop
        );
    }

    #[test]
    fn rate_limiter_window_expires() {
        // Use a tiny period so we can sleep past it without slowing the suite.
        let r = RateLimiter::new(1, Duration::from_millis(40));
        let now = Instant::now();
        assert_eq!(r.allow_key("k", now), Decision::Keep);
        assert_eq!(r.allow_key("k", now), Decision::Drop);
        std::thread::sleep(Duration::from_millis(50));
        assert_eq!(r.allow_key("k", Instant::now()), Decision::Keep);
    }

    #[test]
    fn pipeline_with_no_filters_keeps_all() {
        let p = Pipeline::new(1.0, None, None, Duration::from_secs(60));
        assert!(p.is_empty());
        for _ in 0..10 {
            assert!(p.allow("k", 20));
        }
        let stats = p.stats();
        assert_eq!(stats.sampled, 0);
        assert_eq!(stats.rate_limited, 0);
    }

    #[test]
    fn pipeline_sampler_only_counts_sampled() {
        let p = Pipeline::new(0.0, None, None, Duration::from_secs(60));
        for _ in 0..5 {
            assert!(!p.allow("k", 20));
        }
        let stats = p.stats();
        assert_eq!(stats.sampled, 5);
        assert_eq!(stats.rate_limited, 0);
    }

    #[test]
    fn pipeline_rate_limiter_only_counts_rate_limited() {
        let p = Pipeline::new(1.0, None, Some(2), Duration::from_secs(60));
        assert!(p.allow("k", 20));
        assert!(p.allow("k", 20));
        assert!(!p.allow("k", 20));
        let stats = p.stats();
        assert_eq!(stats.sampled, 0);
        assert_eq!(stats.rate_limited, 1);
    }

    #[test]
    fn pipeline_sampler_short_circuits_before_rate_limiter() {
        // rate=0 drops everything; the rate limiter never runs, so its counter stays 0.
        let p = Pipeline::new(0.0, None, Some(2), Duration::from_secs(60));
        for _ in 0..10 {
            assert!(!p.allow("k", 20));
        }
        let stats = p.stats();
        assert_eq!(stats.sampled, 10);
        assert_eq!(stats.rate_limited, 0);
    }

    #[test]
    fn pipeline_sampler_then_rate_limiter_both_count() {
        // rate=1 so the sampler always keeps; the rate limiter governs drops.
        let p = Pipeline::new(1.0, None, Some(1), Duration::from_secs(60));
        assert!(p.allow("alpha", 20));
        assert!(!p.allow("alpha", 20));
        assert!(p.allow("beta", 20));
        let stats = p.stats();
        assert_eq!(stats.sampled, 0);
        assert_eq!(stats.rate_limited, 1);
    }
}
