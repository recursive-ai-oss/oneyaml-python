//! Switches the tests use to reach paths a healthy machine never takes: a stage that panics, a
//! thread the OS refuses, a signal that arrives mid-load. All are off unless a test sets one.

use std::sync::atomic::{AtomicU8, AtomicUsize, Ordering};

use oneyaml_syntax::event::TagSource;
use pyo3::prelude::*;

pub const OFF: u8 = 0;
pub const PANIC_IN_PARSER: u8 = 1;
pub const PANIC_IN_TRANSLATOR: u8 = 2;
pub const REFUSE_THREADS: u8 = 3;
pub const INTERRUPT: u8 = 4;
/// The parser stage panics and the OS refuses the translator thread that comes after it.
pub const PANIC_THEN_REFUSE_TRANSLATOR: u8 = 5;
/// Run a garbage collection in the middle of a document read, where any allocation could have
/// started one: a free-threaded build collects too rarely to be provoked.
pub const COLLECT_IN_READ: u8 = 6;
/// The look over a stream's tags waits for another Python thread to turn the switch off, which
/// it can only do if the look does not hold the interpreter.
pub const AWAIT_A_THREAD: u8 = 7;
/// Set while the look waits.
pub const AWAITING: u8 = 8;

/// Bytes of node text put together to find the tags of a read, over the life of the process.
static TAG_TEXT: AtomicUsize = AtomicUsize::new(0);

pub fn count_tag_text(bytes: usize) {
    TAG_TEXT.fetch_add(bytes, Ordering::Relaxed);
}

/// `%TAG` prefixes read to be measured, over the life of the process.
static PREFIXES: AtomicUsize = AtomicUsize::new(0);

/// The length of the prefix of a tag that has one.
pub fn prefix_len(src: &TagSource<'_>) -> usize {
    PREFIXES.fetch_add(1, Ordering::Relaxed);
    src.directive_prefix().unwrap_or_default().len()
}

pub fn prefixes_read() -> usize {
    PREFIXES.load(Ordering::Relaxed)
}

pub fn tag_text() -> usize {
    TAG_TEXT.load(Ordering::Relaxed)
}

/// The `AWAIT_A_THREAD` switch: give up after a few seconds, so that a failing test ends.
pub fn await_a_thread() {
    if take(AWAIT_A_THREAD) {
        set(AWAITING);
        for _ in 0..3000 {
            if !is(AWAITING) {
                return;
            }
            std::thread::sleep(std::time::Duration::from_millis(1));
        }
        set(OFF);
    }
}

static HOOK: AtomicU8 = AtomicU8::new(OFF);

pub fn set(what: u8) {
    HOOK.store(what, Ordering::SeqCst);
}

pub fn is(what: u8) -> bool {
    HOOK.load(Ordering::Relaxed) == what
}

/// True once, for the call that finds `what` set; the switch is then off.
pub fn take(what: u8) -> bool {
    // A plain read first: the swap writes the cache line, and with the GIL off every thread
    // that polls would fight over it.
    is(what)
        && HOOK
            .compare_exchange(what, OFF, Ordering::SeqCst, Ordering::SeqCst)
            .is_ok()
}

/// The `COLLECT_IN_READ` switch.
pub fn collect_in_read(py: Python<'_>) -> PyResult<()> {
    if take(COLLECT_IN_READ) {
        py.import("gc")?.call_method0("collect")?;
    }
    Ok(())
}
