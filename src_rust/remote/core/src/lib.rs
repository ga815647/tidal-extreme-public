//! State and protocol rules of the phone remote, without a browser.
//! The host injects its clock, requests and event stream.

pub mod catalog;
pub mod contract;
#[cfg(feature = "collection")]
pub mod edition;
pub mod favorites;
pub mod feed;
pub mod format;
pub mod io;
pub mod json;
pub mod language;
pub mod launcher;
pub mod library;
pub mod listen;
pub mod lyrics;
pub mod nuc_cache;
pub mod playback;
pub mod queue;
pub mod transport;
