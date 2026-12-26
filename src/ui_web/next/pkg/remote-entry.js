import("./remote.js?v=6c885f4686d6bd4b")
    .then(remote => remote.default({module_or_path:new URL("./remote_bg.wasm?v=6fd76a0ac2e6891e",import.meta.url)}))
    .catch(error => {
        console.error(error);
        window.remoteFailed("load");
    });
