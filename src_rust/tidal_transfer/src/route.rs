use super::{Duration, Error};
use reqwest::{Client, ClientBuilder, Proxy, Url};

fn loopback(proxy: &str) -> Result<Url, Error> {
    let port = proxy
        .strip_prefix("socks5h://127.0.0.1:")
        .or_else(|| proxy.strip_prefix("socks5h://[::1]:"))
        .ok_or(Error::Route)?;
    if port.starts_with('0')
        || !port.bytes().all(|b| b.is_ascii_digit())
        || port.parse::<u16>().is_err()
    {
        return Err(Error::Route);
    }
    Url::parse(proxy).map_err(|_| Error::Route)
}

pub(super) fn client(
    builder: ClientBuilder,
    route: &str,
    proxy: Option<&str>,
) -> Result<Client, Error> {
    let builder = builder
        .use_rustls_tls()
        .no_proxy()
        .https_only(true)
        .redirect(reqwest::redirect::Policy::none())
        .referer(false)
        .retry(reqwest::retry::never())
        .no_gzip()
        .no_brotli()
        .no_deflate()
        .no_zstd()
        .connect_timeout(Duration::from_secs(8))
        .read_timeout(Duration::from_secs(8));
    let builder = match route {
        "direct" | "direct_fallback" => builder,
        "warp_preferred" | "warp_fixed" => {
            let address = loopback(proxy.ok_or(Error::Route)?)?;
            builder
                .connect_timeout(Duration::from_secs(4))
                .proxy(Proxy::custom(move |url| {
                    url.host_str()
                        .is_some_and(|host| host.ends_with(".audio.tidal.com"))
                        .then(|| address.clone())
                }))
        }
        _ => return Err(Error::Route),
    };
    builder.build().map_err(|_| Error::Network)
}

/// Apply provider_url to every hop, with no credentials or unusual ports.
pub(super) fn provider(url: Url) -> Result<Url, Error> {
    let host = url.host_str().ok_or(Error::Source)?;
    if url.scheme() != "https"
        || url.port_or_known_default() != Some(443)
        || !url.username().is_empty()
        || url.password().is_some()
        || !(host == "tidal.com" || host.ends_with(".tidal.com"))
        || host.split('.').any(str::is_empty)
    {
        return Err(Error::Source);
    }
    Ok(url)
}
