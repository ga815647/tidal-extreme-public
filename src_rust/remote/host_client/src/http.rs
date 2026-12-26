//! Blocking HTTP/1.1 to one loopback host. Each request is finished before it returns.

use futures::future::{ready, FutureExt, LocalBoxFuture};
use remote_core::io::{
    Body, Host, Method, Reply, Request, RequestError, Response, Stream, StreamEvent, Timer,
};
use std::cell::{Cell, RefCell};
use std::io::{Read, Write};
use std::net::TcpStream;
use std::rc::Rc;
use std::time::Duration;

pub struct HttpHost {
    authority: String,
    headers: Vec<(String, String)>,
    /// Lose the reply to the next accepted queue jump.
    pub lose_jump: Cell<bool>,
    /// Every write, with the status the host answered.
    pub writes: RefCell<Vec<(String, u16)>>,
    /// Queue reads since the lost reply.
    pub read_back: Cell<bool>,
}

impl HttpHost {
    pub fn new(url: &str, headers: Vec<(String, String)>) -> Rc<Self> {
        let authority = url.trim_start_matches("http://").trim_end_matches('/').to_owned();
        assert!(authority.starts_with("127.0.0.1:"), "only a loopback host is expected");
        Rc::new(Self {
            authority,
            headers,
            lose_jump: Cell::new(false),
            writes: RefCell::default(),
            read_back: Cell::new(false),
        })
    }

    fn exchange(&self, request: &Request) -> std::io::Result<Response> {
        let mut stream = TcpStream::connect(&self.authority)?;
        stream.set_read_timeout(Some(Duration::from_millis(request.timeout_ms.into())))?;
        let method = if request.method == Method::Post { "POST" } else { "GET" };
        let mut head =
            format!("{method} {} HTTP/1.1\r\nHost: {}\r\nConnection: close\r\n", request.url, self.authority);
        for (key, value) in &self.headers {
            head += &format!("{key}: {value}\r\n");
        }
        for (key, value) in &request.headers {
            head += &format!("{key}: {value}\r\n");
        }
        let body = match &request.body {
            Body::Json(body) => body.to_string(),
            _ => String::new(),
        };
        if request.method == Method::Post {
            head += &format!("Content-Type: application/json\r\nContent-Length: {}\r\n", body.len());
        }
        stream.write_all(format!("{head}\r\n{body}").as_bytes())?;
        let mut reply = Vec::new();
        stream.read_to_end(&mut reply)?;
        let broken = || std::io::Error::other("broken reply");
        let reply = String::from_utf8(reply).map_err(|_| broken())?;
        let (head, text) = reply.split_once("\r\n\r\n").ok_or_else(broken)?;
        let mut lines = head.split("\r\n");
        let status = lines.next().and_then(|line| line.split(' ').nth(1)?.parse().ok()).ok_or_else(broken)?;
        let headers =
            lines.filter_map(|line| line.split_once(": ")).map(|(k, v)| (k.into(), v.into())).collect();
        Ok(Response { status, headers, text: text.to_owned() })
    }
}

impl Host for HttpHost {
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
        let jump = request.url.contains("/jump/");
        let reply = self.exchange(&request).map_err(|_| RequestError::Failed);
        if request.url == "/tidal/queue" && !self.lose_jump.get() {
            self.read_back.set(true);
        }
        if let Ok(reply) = &reply {
            if jump || request.method == Method::Post {
                self.writes.borrow_mut().push((request.url.clone(), reply.status));
            }
            if jump && reply.ok() && self.lose_jump.replace(false) {
                return ready(Err(RequestError::Failed)).boxed_local();
            }
        }
        ready(reply).boxed_local()
    }
    fn timer(&self, _: u32, _: bool, _: Rc<dyn Fn()>) -> Timer {
        Box::new(())
    }
    fn spawn(&self, work: LocalBoxFuture<'static, ()>) {
        // Every reply is already here, so the work can finish without waiting.
        let _ = work.now_or_never();
    }
    fn open_events(&self, _: &str, _: Rc<dyn Fn(StreamEvent)>) -> Option<Stream> {
        None
    }
}
