use std::{
    collections::{HashMap, HashSet},
    sync::Arc,
};

#[derive(Clone, Copy, Debug, PartialEq, Eq, Hash)]
pub struct TrackId(pub u64);
#[derive(Clone, Copy, Debug, PartialEq, Eq)]
pub struct QueueVersion(pub u64);

#[derive(Clone, Copy, Debug, PartialEq, Eq)]
pub struct QueueKey {
    pub version: QueueVersion,
    pub cursor: usize,
}

#[derive(Clone, Copy, Debug, PartialEq, Eq, Hash)]
pub struct Row {
    pub track_id: TrackId,
    /// One-based rank among equal IDs in original order, even while shuffled.
    pub occurrence: usize,
}

#[derive(Clone, Copy, Debug, Default, PartialEq, Eq)]
pub enum Repeat {
    #[default]
    Off,
    One,
    All,
}

#[derive(Clone, Debug, PartialEq, Eq)]
pub struct Queue {
    key: QueueKey,
    original: Arc<[Row]>,
    /// Visible indices into original. None is unshuffled, even if a shuffle
    /// happens to produce the identity permutation.
    order: Option<Arc<[usize]>>,
    rows: Arc<[Row]>,
    /// Availability is shared across duplicate occurrences and survives edits.
    disabled: Arc<HashSet<TrackId>>,
}

impl Queue {
    pub fn key(&self) -> QueueKey {
        self.key
    }
    pub fn rows(&self) -> &[Row] {
        &self.rows
    }
    pub fn current(&self) -> Row {
        self.rows[self.key.cursor]
    }
    pub fn playable(&self, track: TrackId) -> bool {
        !self.disabled.contains(&track)
    }
    pub fn shuffled(&self) -> bool {
        self.order.is_some()
    }

    pub fn visible_order(&self) -> impl Iterator<Item = usize> + '_ {
        (0..self.rows.len()).map(|i| self.order.as_ref().map_or(i, |indices| indices[i]))
    }

    pub(crate) fn new(tracks: Vec<TrackId>, cursor: usize, version: QueueVersion) -> Option<Self> {
        if cursor >= tracks.len() || tracks.contains(&TrackId(0)) {
            return None;
        }
        let mut ranks = HashMap::new();
        let rows: Arc<[Row]> = tracks
            .into_iter()
            .map(|track_id| {
                let rank = ranks.entry(track_id).or_insert(0);
                *rank += 1;
                Row {
                    track_id,
                    occurrence: *rank,
                }
            })
            .collect();
        Some(Self {
            key: QueueKey { cursor, version },
            original: rows.clone(),
            order: None,
            rows,
            disabled: Arc::default(),
        })
    }

    fn permute(original: &[Row], indices: &[usize]) -> Option<Vec<Row>> {
        if indices.len() != original.len() {
            return None;
        }
        let mut seen = vec![false; original.len()];
        let mut rows = Vec::with_capacity(original.len());
        for &i in indices {
            if std::mem::replace(seen.get_mut(i)?, true) {
                return None;
            }
            rows.push(original[i]);
        }
        Some(rows)
    }

    pub(crate) fn restore(
        tracks: Vec<TrackId>,
        cursor: usize,
        version: QueueVersion,
        shuffled: bool,
        indices: Vec<usize>,
        playable: Option<Vec<bool>>,
    ) -> Option<Self> {
        let mut queue = Self::new(tracks, cursor, version)?;
        if let Some(flags) = playable {
            if flags.len() != queue.original.len() {
                return None;
            }
            let disabled = Arc::make_mut(&mut queue.disabled);
            for (row, &flag) in queue.original.iter().zip(&flags) {
                if !flag {
                    disabled.insert(row.track_id);
                }
            }
            if queue
                .original
                .iter()
                .zip(flags)
                .any(|(row, flag)| flag && disabled.contains(&row.track_id))
            {
                return None;
            }
        }
        if shuffled {
            queue.rows = Self::permute(&queue.original, &indices)?.into();
            queue.order = Some(indices.into());
        } else if !indices.into_iter().eq(0..queue.original.len()) {
            return None;
        }
        queue.playable(queue.current().track_id).then_some(queue)
    }

    pub(crate) fn at(&self, cursor: usize) -> Option<Self> {
        if !self.playable(self.rows.get(cursor)?.track_id) {
            return None;
        }
        let mut next = self.clone();
        next.key.cursor = cursor;
        Some(next)
    }

    pub(crate) fn next(&self, repeat: Repeat) -> Option<Self> {
        if repeat == Repeat::One {
            return self.at(self.key.cursor);
        }
        let start = self.key.cursor + 1;
        let wrap = if repeat == Repeat::All { start } else { 0 };
        (start..self.rows.len())
            .chain(0..wrap)
            .find_map(|i| self.at(i))
    }

    pub(crate) fn previous(&self) -> Option<Self> {
        // As before, previous at the first playable row restarts it.
        (0..self.key.cursor)
            .rev()
            .find_map(|i| self.at(i))
            .or_else(|| self.at(self.key.cursor))
    }

    pub(crate) fn revise(&mut self, version: QueueVersion) {
        self.key.version = version;
    }

    // Compare the audible path using the old row identities. A manual move
    // can renumber duplicates, including ones that did not move. A deferred
    // spare is reusable only if both the next and the spare are unchanged.
    fn remap_prefetch(
        &self,
        edited: &Self,
        visible: &[Row],
        row: Row,
        repeat: Repeat,
    ) -> Option<Row> {
        let before = self.next(repeat)?;
        let after = edited.next(repeat)?;
        if visible[after.key.cursor] != before.current() {
            return None;
        }
        if row == before.current() {
            return Some(after.current());
        }
        let spare = after.next(repeat)?;
        (before.next(repeat)?.current() == row && visible[spare.key.cursor] == row)
            .then(|| spare.current())
    }

    // Preserve old identity until both cursors have been remapped. Removing or
    // moving a duplicate can change its rank in the new canonical order.
    pub(crate) fn edit(
        &self,
        edit: Edit,
        version: QueueVersion,
        pending: Option<Row>,
        prefetch: Option<(Row, Repeat)>,
        visited: Option<&mut HashSet<Row>>,
    ) -> Option<Edited> {
        let mut visible = self.rows.to_vec();
        let mut canonical = self.original.to_vec();
        let mut disabled = Arc::clone(&self.disabled);
        let mut shuffled = self.shuffled();
        let mut removed_current = false;
        match edit {
            Edit::Add(tracks, flags, placement) => {
                if tracks.is_empty()
                    || flags
                        .as_ref()
                        .is_some_and(|f| f.len() != tracks.len() || !f.contains(&true))
                {
                    return None;
                }
                let mut counts = HashMap::new();
                for row in &canonical {
                    counts.insert(row.track_id, row.occurrence);
                }
                let mut added = Vec::with_capacity(tracks.len());
                for (i, track_id) in tracks.into_iter().enumerate() {
                    let playable = flags.as_ref().map_or(true, |f| f[i]);
                    let blocked = disabled.contains(&track_id);
                    if track_id == TrackId(0) || (playable && blocked) {
                        return None;
                    }
                    let rank = counts.entry(track_id).or_insert(0);
                    // A new ban must not change any earlier occurrence.
                    if !playable && !blocked {
                        if *rank != 0 {
                            return None;
                        }
                        Arc::make_mut(&mut disabled).insert(track_id);
                    }
                    *rank += 1;
                    added.push(Row {
                        track_id,
                        occurrence: *rank,
                    });
                }
                match placement {
                    Placement::End => {
                        canonical.extend_from_slice(&added);
                        visible.extend(added);
                    }
                    Placement::Next => {
                        let at = self.key.cursor + 1;
                        visible.splice(at..at, added);
                        // Like a manual move, commit the visible order even
                        // when shuffled. Renumber only after comparing rows.
                        canonical.clone_from(&visible);
                    }
                }
            }
            Edit::Move(src, dst) => {
                if src <= self.key.cursor
                    || dst <= self.key.cursor
                    || src >= visible.len()
                    || dst >= visible.len()
                {
                    return None;
                }
                let moved = visible.remove(src);
                visible.insert(dst, moved);
                // Manual order becomes canonical even with shuffle enabled.
                canonical.clone_from(&visible);
            }
            Edit::Remove(index) => {
                let removed = *visible.get(index)?;
                visible.remove(index);
                canonical.retain(|&r| r != removed);
                removed_current = index == self.key.cursor;
                if visible.is_empty() {
                    return Some(Edited {
                        queue: None,
                        pending: None,
                        prefetch: None,
                        removed_current,
                    });
                }
            }
            Edit::Shuffle(order) => {
                shuffled = order.is_some();
                visible = if let Some(indices) = order {
                    Self::permute(&canonical, &indices)?
                } else {
                    canonical.clone()
                };
            }
        }
        let cursor = if removed_current {
            // Keep a restorable cursor. Reject leaving only disabled rows.
            (self.key.cursor..visible.len())
                .chain((0..self.key.cursor).rev())
                .find(|&i| self.playable(visible[i].track_id))?
        } else {
            visible.iter().position(|&r| r == self.current())?
        };
        let pending_index = pending.and_then(|row| visible.iter().position(|&r| r == row));
        let mut queue = Self::new(
            canonical.iter().map(|r| r.track_id).collect(),
            cursor,
            version,
        )?;
        queue.disabled = disabled;
        // visible retains old occurrences even when canonical ranks change.
        // Remap only surviving rows. A later append can reuse a removed rank.
        if let Some(seen) = visited {
            *seen = canonical
                .iter()
                .zip(queue.original.iter())
                .filter_map(|(old, new)| seen.contains(old).then_some(*new))
                .collect();
        }
        if shuffled {
            let positions: HashMap<_, _> = canonical
                .into_iter()
                .enumerate()
                .map(|(i, r)| (r, i))
                .collect();
            let order: Arc<[usize]> = visible.iter().map(|row| positions[row]).collect();
            queue.rows = order.iter().map(|&i| queue.original[i]).collect();
            queue.order = Some(order);
        }
        Some(Edited {
            pending: pending_index.and_then(|i| queue.at(i)),
            prefetch: prefetch.and_then(|(row, repeat)| {
                self.remap_prefetch(&queue, &visible, row, repeat)
            }),
            queue: Some(queue),
            removed_current,
        })
    }
}

pub(crate) enum Placement {
    End,
    Next,
}

pub(crate) enum Edit {
    Add(Vec<TrackId>, Option<Vec<bool>>, Placement),
    Move(usize, usize),
    Remove(usize),
    Shuffle(Option<Vec<usize>>),
}

pub(crate) struct Edited {
    pub queue: Option<Queue>,
    pub pending: Option<Queue>,
    pub prefetch: Option<Row>,
    pub removed_current: bool,
}
