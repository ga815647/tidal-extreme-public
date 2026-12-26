import("./remote.js?v=c7983a14e3398b90")
    .then(remote => remote.default({module_or_path:new URL("./remote_bg.wasm?v=676937bec7dbd29c",import.meta.url)}))
    .catch(error => {
        console.error(error);
        window.remoteFailed("load");
    });
