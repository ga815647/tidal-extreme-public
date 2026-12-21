"use strict";

// The installed remote uses the NUC's existing account. A browser route needs
// its own verified authorization and an equivalent catalog contract.
const tidalCatalogNucRoutes = Object.freeze({
    shelf: /^\/tidal\/(?:home|hires|featured|myalbums|mysongs|myplaylists)\?/,
    categories: /^\/tidal\/explore\/categories(?:\?|$)/,
    category: /^\/tidal\/explore\/category\?/,
    explorePlaylists: /^\/tidal\/explore\/playlists(?:\?|$)/,
    search: /^\/tidal\/search\?/,
    albumTracks: /^\/tidal\/album\/\d+(?:\?|$)/,
    playlistTracks: /^(?:\/tidal\/playlist\/[\w%-]+(?:\?|$)|\/api\/playlists\/complete\?provider=tidal&)/,
    mixTracks: /^\/tidal\/mix\/[\w%-]+(?:\?|$)/,
    artist: /^\/tidal\/artist\/\d+(?:\/albums)?(?:\?|$)/,
    trackRadio: /^\/tidal\/radio\/track\/\d+(?:\?|$)/,
    artistRadio: /^\/tidal\/radio\/artist\/\d+(?:\?|$)/
});

function fetchTidalCatalog(feature, route, options, timeoutMs) {
    if (!Object.hasOwn(tidalCatalogNucRoutes, feature) || !tidalCatalogNucRoutes[feature].test(route)) {
        return Promise.reject(new Error("Unknown TIDAL catalog route"));
    }
    return fetchWithTimeout(route, {...options, method: "GET", cache: "no-store"}, timeoutMs);
}
