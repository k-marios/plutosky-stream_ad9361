//! In-memory `CsrBus` for tests and `--fake`: records writes and lets a
//! hook script what reads return.

use std::collections::{HashMap, VecDeque};

use parking_lot::Mutex;

use super::CsrBus;

/// Called before each read with the address and the backing store. A
/// `Some` return overrides the stored value.
pub type ReadHook = Box<dyn FnMut(u64, &mut HashMap<u64, u32>) -> Option<u32> + Send>;
/// Called after each write with the address, value and the backing store.
pub type WriteHook = Box<dyn FnMut(u64, u32, &mut HashMap<u64, u32>) + Send>;

#[derive(Default)]
struct Inner {
    mem: HashMap<u64, u32>,
    writes: VecDeque<(u64, u32)>,
    read_hook: Option<ReadHook>,
    write_hook: Option<WriteHook>,
}

/// How many writes the fake keeps for inspection. A long `--fake` run writes
/// registers for every stream, so the log is a ring: older writes fall off the
/// front while the most recent ones stay available to tests.
const MAX_RECORDED_WRITES: usize = 4096;

#[derive(Default)]
pub struct FakeBus {
    inner: Mutex<Inner>,
}

impl FakeBus {
    pub fn new() -> Self {
        Self::default()
    }

    /// Stores a value without recording it as a write.
    pub fn set(&self, addr: u64, value: u32) {
        self.inner.lock().mem.insert(addr, value);
    }

    /// Stored value, bypassing the read hook.
    pub fn get(&self, addr: u64) -> u32 {
        self.inner.lock().mem.get(&addr).copied().unwrap_or(0)
    }

    /// Every write so far, in order. Clears the log.
    pub fn take_writes(&self) -> Vec<(u64, u32)> {
        std::mem::take(&mut self.inner.lock().writes)
            .into_iter()
            .collect()
    }

    /// Values written to `addr` so far, in order (log left intact).
    pub fn writes_to(&self, addr: u64) -> Vec<u32> {
        self.inner
            .lock()
            .writes
            .iter()
            .filter(|(a, _)| *a == addr)
            .map(|(_, v)| *v)
            .collect()
    }

    pub fn set_read_hook(&self, hook: ReadHook) {
        self.inner.lock().read_hook = Some(hook);
    }

    pub fn set_write_hook(&self, hook: WriteHook) {
        self.inner.lock().write_hook = Some(hook);
    }
}

impl CsrBus for FakeBus {
    fn read32(&self, addr: u64) -> u32 {
        let mut inner = self.inner.lock();
        let inner = &mut *inner;
        if let Some(hook) = inner.read_hook.as_mut()
            && let Some(value) = hook(addr, &mut inner.mem)
        {
            return value;
        }
        inner.mem.get(&addr).copied().unwrap_or(0)
    }

    fn write32(&self, addr: u64, value: u32) {
        let mut inner = self.inner.lock();
        let inner = &mut *inner;
        inner.mem.insert(addr, value);
        if inner.writes.len() == MAX_RECORDED_WRITES {
            inner.writes.pop_front();
        }
        inner.writes.push_back((addr, value));
        if let Some(hook) = inner.write_hook.as_mut() {
            hook(addr, value, &mut inner.mem);
        }
    }
}

#[cfg(test)]
mod tests {
    use super::*;

    #[test]
    fn the_write_log_is_bounded_and_keeps_the_newest_writes() {
        let bus = FakeBus::new();
        let total = MAX_RECORDED_WRITES + 10;
        for value in 0..total {
            bus.write32(0x10, value as u32);
        }
        let writes = bus.take_writes();
        assert_eq!(writes.len(), MAX_RECORDED_WRITES);
        assert_eq!(writes.first().copied(), Some((0x10, 10)));
        assert_eq!(
            writes.last().copied(),
            Some((0x10, (total - 1) as u32)),
            "the newest write is kept"
        );
        assert!(bus.take_writes().is_empty(), "taking clears the log");

        bus.write32(0x20, 1);
        bus.write32(0x20, 2);
        assert_eq!(bus.writes_to(0x20), vec![1, 2]);
    }
}
