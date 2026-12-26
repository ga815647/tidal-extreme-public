//! The remote's own logic, driven by the Python integration tests over real HTTP.

mod http;

use futures::executor::block_on;
use futures::future::{ready, FutureExt, LocalBoxFuture};
use http::HttpHost;
use remote_core::catalog::{Catalog, Image, Page, Route, Shelves};
use remote_core::contract::{IntentError, PendingTarget, Phase, Repeat, Version};
use remote_core::feed::{Feed, Sink};
use remote_core::io::{AbortSignal, Host, Method, Reply, Request, Response, Stream, StreamEvent, Timer};
use remote_core::nuc_cache::{NucCatalog, Shelf};
use remote_core::playback::Playback;
use remote_core::queue::{Context, ContextKind, Intent, Queue};
use remote_core::transport::{conditional, read_version, Action, TransportError};
use serde_json::{json, Value};
use std::io::BufRead;
use std::rc::Rc;

fn line() -> String {
    let mut line = String::new();
    std::io::stdin().lock().read_line(&mut line).expect("a line from the test");
    line.trim().to_owned()
}

fn queue(host: Rc<dyn Host>) -> Queue {
    Queue::new(host, Rc::new(|| None), Rc::new(|| ready(()).boxed_local()))
}

fn act(queue: &Queue, intent: Intent) -> Result<Value, IntentError> {
    block_on(queue.act(intent, Rc::new(|| true)))
}

struct Nothing;
impl Sink for Nothing {
    fn refresh(&mut self) {}
    fn refresh_queue(&mut self, _: Option<String>) {}
    fn apply_repeat(&mut self, _: Repeat) -> bool {
        false
    }
    fn apply_commit(&mut self, _: &Value, _: &Version) {}
    fn invalidate_dac(&mut self) {}
    fn apply_dac(&mut self, _: &Value) -> bool {
        false
    }
    fn open_stream(&mut self, _: usize) -> bool {
        false
    }
    fn close_stream(&mut self) {}
}

/// A second phone, with its own idea of what is playing.
struct Other(Feed);
impl Other {
    fn read(&mut self, host: &HttpHost) -> Option<String> {
        let token = self.0.begin_request();
        let reply = block_on(host.request(Request::get("/status", 6500, AbortSignal::default()))).unwrap();
        assert!(reply.ok());
        let (version, body) = (read_version(&reply), reply.json().unwrap());
        assert!(self.0.accept_snapshot(&token, version.as_ref(), true, 0.0, &mut Nothing));
        self.0.observe_status(&token, version.as_ref(), &body, 0.0, &mut Nothing);
        let track = body["current_track_id"].to_string();
        self.0.transport_target(Some(track.trim_matches('"')))
    }
}

/// Two phones share a player, one reply is lost, and nothing is sent twice.
fn contracts() {
    let config: Value = serde_json::from_str(&line()).unwrap();
    let headers = config["headers"].as_object().unwrap().iter();
    let headers = headers.map(|(key, value)| (key.clone(), value.as_str().unwrap().to_owned())).collect();
    let host = HttpHost::new(config["url"].as_str().unwrap(), headers);
    host.lose_jump.set(true);
    let queue = queue(host.clone());
    let playback = Playback::new(host.clone(), Rc::new(|_| {}), Rc::new(|_| {}));
    let refresh = || block_on(playback.refresh());
    let mut other = Other(Feed::new());
    playback.start();
    other.0.start();
    let original = other.read(&host).unwrap();
    let a = playback.get();
    assert_eq!(a.target.as_ref(), Some(&original));
    assert_eq!((a.phase, a.track_id.as_deref()), (Phase::Playing, Some("31")));
    assert_eq!(a.output.unwrap().completed_frames, Some(321));
    let shown = block_on(queue.read()).unwrap().unwrap();
    let ids: Vec<String> = shown.tracks.iter().map(|t| t["id"].to_string().replace('"', "")).collect();
    assert_eq!((ids, shown.cursor), (vec!["31".into(), "32".into(), "33".into()], 0));
    let jump = Intent::Jump { index: 1, cursor: 0, version: shown.version.clone() };
    assert_eq!(act(&queue, jump), Err(IntentError::Unconfirmed));
    assert!(host.read_back.get());
    let jumped = ("/tidal/queue/jump/1".to_owned(), 200);
    assert_eq!(*host.writes.borrow(), std::slice::from_ref(&jumped));
    // The other phone still names the first song.
    let late = block_on(conditional(&*host, Action::Pause, &original, &PendingTarget::Unsupported));
    assert_eq!(late.unwrap_err(), TransportError { conflict: true });
    assert!(refresh());
    assert_ne!(playback.get().phase, Phase::Playing);
    println!("waiting for frames");
    assert_eq!(line(), "loaded");
    assert!(refresh());
    assert_eq!(playback.get().track_id.as_deref(), Some("32"));
    assert_ne!(playback.get().phase, Phase::Playing);
    let after = other.read(&host).unwrap();
    assert_ne!(after, original);
    assert_eq!(other.0.transport_target(Some("31")), None);
    println!("loaded");
    assert_eq!(line(), "ready");
    assert!(refresh());
    let b = playback.get();
    assert_eq!((b.track_id.as_deref(), b.target.as_ref()), (Some("32"), Some(&after)));
    assert_ne!(b.target, a.target);
    assert_eq!(b.phase, Phase::Playing);
    assert_eq!(b.output.unwrap().completed_frames, Some(123));
    assert_eq!(block_on(queue.read()).unwrap().unwrap().cursor, 1);
    block_on(playback.send(Action::Pause, &after)).unwrap();
    assert_eq!(playback.get().phase, Phase::Paused);
    let transport = |status| ("/api/playback/transport".to_owned(), status);
    assert_eq!(*host.writes.borrow(), [jumped, transport(409), transport(200)]);
    playback.stop();
    queue.dispose();
}

/// Play the third row of an album whose second row cannot play.
fn select(url: &str) {
    let queue = queue(HttpHost::new(url, Vec::new()));
    let row = |(index, id): (usize, &i32)| {
        json!({"id": id, "originalIndex": index, "name": format!("Row {index}"), "album_id": 9,
               "playable": index != 1})
    };
    let tracks = [31, 32, 31].iter().enumerate().map(row).collect();
    let context = Context { kind: ContextKind::Album, id: "9".into(), title: "Album".into() };
    println!("{}", act(&queue, Intent::Collection { tracks, index: 2, context }).unwrap());
}

struct Shown(Image);
impl Shelves for Shown {
    fn enabled(&self) -> bool {
        true
    }
    fn snapshot(&self) -> LocalBoxFuture<'static, Result<Image, String>> {
        ready(Ok(self.0.clone())).boxed_local()
    }
}

/// Prints each queue it is asked to play.
struct Printer;
impl Host for Printer {
    fn now(&self) -> f64 {
        0.0
    }
    fn wall_clock(&self) -> f64 {
        0.0
    }
    fn hidden(&self) -> bool {
        false
    }
    fn request(&self, request: Request) -> LocalBoxFuture<'static, Reply> {
        let body = match request.body {
            remote_core::io::Body::Json(body) if request.method == Method::Post => {
                println!("{body}");
                json!({"result": "ok"})
            }
            _ => json!({"tracks": [], "queue_index": 0, "queue_version": "v1"}),
        };
        ready(Ok(Response { status: 200, headers: Vec::new(), text: body.to_string() })).boxed_local()
    }
    fn timer(&self, _: u32, _: bool, _: Rc<dyn Fn()>) -> Timer {
        Box::new(())
    }
    fn spawn(&self, work: LocalBoxFuture<'static, ()>) {
        let _ = work.now_or_never();
    }
    fn open_events(&self, _: &str, _: Rc<dyn Fn(StreamEvent)>) -> Option<Stream> {
        None
    }
}

/// Play the favorite songs and a playlist from a collection the host sent.
fn library() {
    let data: Value = serde_json::from_reader(std::io::stdin()).unwrap();
    let host: Rc<dyn Host> = Rc::new(Printer);
    let shelves = Rc::new(Shown(Image::new(Rc::new(data))));
    let catalog = Catalog::new(NucCatalog::new(host.clone(), Rc::new(|| {})), Some(shelves));
    let read =
        |route| -> Page { block_on(catalog.read(&route, None, false, AbortSignal::default())).unwrap() };
    let queue = queue(host);
    let songs = read(Route::Collection { shelf: Shelf::Songs });
    let list = read(Route::Playlist { id: "list".into(), library: true });
    let title = list.playlist.unwrap()["name"].as_str().unwrap().to_owned();
    let favorites =
        Context { kind: ContextKind::MySongs, id: "mysongs".into(), title: "收藏歌曲".into() };
    act(&queue, Intent::Collection { tracks: songs.items, index: 0, context: favorites }).unwrap();
    let playlist = Context { kind: ContextKind::Playlist, id: "list".into(), title };
    act(&queue, Intent::Collection { tracks: list.items, index: 2, context: playlist }).unwrap();
}

fn main() {
    let args: Vec<String> = std::env::args().skip(1).collect();
    match args.iter().map(String::as_str).collect::<Vec<_>>()[..] {
        ["contracts"] => contracts(),
        ["select", url] => select(url),
        ["library"] => library(),
        _ => panic!("Usage: remote-host-client contracts | select URL | library"),
    }
}
