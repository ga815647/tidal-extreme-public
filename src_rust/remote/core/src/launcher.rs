//! The page that installs the remote on a phone, and how it learns of this player.

/// The scheme and host of an address, as a message event names its sender.
pub fn origin(launcher: &str) -> &str {
    let host = launcher.find("://").map_or(0, |at| at + 3);
    launcher[host..].find('/').map_or(launcher, |path| &launcher[..host + path])
}

fn private(host: &str) -> bool {
    // The browser has already parsed an IPv4 address.
    let octets: Vec<Option<u8>> = host.split('.').map(|part| part.parse().ok()).collect();
    match octets[..] {
        [Some(a), Some(b), Some(_), Some(_)] => {
            a == 10 || (a == 172 && (16..=31).contains(&b)) || (a, b) == (192, 168)
        }
        _ => false,
    }
}

fn local(host: &str) -> bool {
    let word = |c: u8| c.is_ascii_lowercase() || c.is_ascii_digit() || c == b'-';
    host.strip_suffix(".local").is_some_and(|name| {
        (1..=63).contains(&name.len())
            && name.bytes().all(word)
            && !name.starts_with('-')
            && !name.ends_with('-')
    })
}

/// The install page's address, naming only a player on the home network.
pub fn install_url(launcher: &str, host: &str, port: &str) -> String {
    let slash = if origin(launcher) == launcher { "/" } else { "" };
    if port == "0" || !(private(host) || local(host)) {
        return format!("{launcher}{slash}");
    }
    format!("{launcher}{slash}#{host}:{}", if port.is_empty() { "80" } else { port })
}
