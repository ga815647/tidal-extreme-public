// NUC requests never inherit the browser catalog provider's credentials.
export async function request(url, options = {}, timeoutMs = 8000) {
    const endpoint = new URL(url, location.href);
    if (endpoint.origin !== location.origin || !["http:", "https:"].includes(endpoint.protocol) ||
        endpoint.username || endpoint.password) throw new TypeError("Expected a same-origin NUC route");
    const timeout = AbortSignal.timeout(timeoutMs);
    const signal = options.signal ? AbortSignal.any([options.signal,timeout]) : timeout;
    return fetch(endpoint, {...options, signal, mode:"same-origin", credentials:"same-origin", redirect:"error"});
}
