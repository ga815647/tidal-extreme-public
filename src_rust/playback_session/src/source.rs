//! Independent keys for one source resolution. Neither a warm file nor a
//! transport choice carries playback credentials or extends a grant's lifetime.

#[derive(Clone, Copy, Debug, Eq, PartialEq, Hash)]
pub struct CatalogKey {
    pub account: u64,
    pub login_generation: u64,
    pub market: [u8; 2],
    pub track_id: u64,
}

#[derive(Clone, Copy, Debug, Eq, PartialEq, Hash)]
pub struct PlaybackKey<'a> {
    pub catalog: CatalogKey,
    pub quality: &'a str,
    pub representation: u64,
}

#[derive(Clone, Copy, Debug, Eq, PartialEq)]
pub struct CacheEvidence {
    pub key: [u8; 32],
    pub identity: [u8; 32],
}

#[derive(Clone, Copy, Debug, Eq, PartialEq)]
pub enum MediaRoute {
    Direct,
    Warp,
}

#[derive(Clone, Copy, Debug, Eq, PartialEq)]
pub struct MediaRequest<'a> {
    pub source: PlaybackKey<'a>,
    pub cache: Option<CacheEvidence>,
    pub route: MediaRoute,
}

impl MediaRequest<'_> {
    /// Compare source identity only. The caller must still check grant expiry
    /// and, before using a cached object, validate its actual contents.
    pub fn matches(&self, current: PlaybackKey<'_>) -> bool {
        self.source == current
    }

    /// The caller supplies the current authenticated scope and the earliest
    /// deadline among the grant and all URLs needed by this representation.
    pub fn reusable(
        &self,
        current: PlaybackKey<'_>,
        cache: Option<CacheEvidence>,
        now: u64,
        expires: Option<u64>,
    ) -> bool {
        self.matches(current) && self.cache == cache && expires.is_some_and(|end| now < end)
    }
}

#[cfg(test)]
mod tests {
    use super::*;

    const CATALOG: CatalogKey = CatalogKey {
        account: 1,
        login_generation: 2,
        market: *b"TW",
        track_id: 123,
    };
    const SOURCE: PlaybackKey = PlaybackKey {
        catalog: CATALOG,
        quality: "HI_RES_LOSSLESS",
        representation: 4,
    };

    #[test]
    fn handoff_requires_live_grant_and_the_same_cached_object() {
        let evidence = CacheEvidence {
            key: [7; 32],
            identity: [9; 32],
        };
        let request = MediaRequest {
            source: SOURCE,
            cache: Some(evidence),
            route: MediaRoute::Direct,
        };
        assert!(request.reusable(SOURCE, Some(evidence), 9, Some(10)));
        assert!(!request.reusable(SOURCE, Some(evidence), 10, Some(10)));
        assert!(!request.reusable(SOURCE, Some(evidence), 9, None));
        assert!(!request.reusable(SOURCE, None, 9, Some(10)));
        let replacement = CacheEvidence {
            identity: [0; 32],
            ..evidence
        };
        assert!(!request.reusable(SOURCE, Some(replacement), 9, Some(10)));
        let changed = PlaybackKey {
            representation: 5,
            ..SOURCE
        };
        assert!(!request.reusable(changed, Some(evidence), 9, Some(10)));
    }

    #[test]
    fn changing_quality_or_representation_only_invalidates_playback() {
        for changed in [
            PlaybackKey {
                quality: "LOSSLESS",
                ..SOURCE
            },
            PlaybackKey {
                representation: 5,
                ..SOURCE
            },
        ] {
            assert_eq!(changed.catalog, SOURCE.catalog);
            assert_ne!(changed, SOURCE);
        }
    }

    #[test]
    fn cache_or_route_never_substitutes_for_current_playback_authorization() {
        let cache = CacheEvidence {
            key: [7; 32],
            identity: [9; 32],
        };
        for route in [MediaRoute::Direct, MediaRoute::Warp] {
            let mut fetch = MediaRequest {
                source: SOURCE,
                cache: Some(cache),
                route,
            };
            assert!(fetch.matches(SOURCE));
            for changed in [
                CatalogKey {
                    account: 2,
                    ..CATALOG
                },
                CatalogKey {
                    login_generation: 3,
                    ..CATALOG
                },
                CatalogKey {
                    market: *b"US",
                    ..CATALOG
                },
                CatalogKey {
                    track_id: 456,
                    ..CATALOG
                },
            ] {
                assert!(!fetch.matches(PlaybackKey {
                    catalog: changed,
                    ..SOURCE
                }));
            }
            fetch.cache = None;
            assert!(fetch.matches(SOURCE));
        }
    }
}
