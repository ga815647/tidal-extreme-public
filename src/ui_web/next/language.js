// Choose once per page so static templates and subsequent updates use the same language.
const key = "extreme.remote.language";
const supported = value => value === "en" || value === "zh-Hant";

function preferredLanguage() {
    const override = new URLSearchParams(globalThis.location?.search).get("lang");
    if (supported(override)) return override;
    try {
        const saved = localStorage.getItem(key);
        if (supported(saved)) return saved;
    } catch {}
    return /^zh(?:-|$)/i.test(globalThis.navigator?.language || "zh") ? "zh-Hant" : "en";
}

export const language = preferredLanguage();
export const tr = (zh, en) => language === "en" ? en : zh;
if (globalThis.document) document.documentElement.lang = language;

export function changeLanguage(value) {
    if (!supported(value) || value === language) return;
    const url = new URL(location.href);
    try {
        localStorage.setItem(key, value);
        url.searchParams.delete("lang");
    } catch {
        // A private browser may refuse storage. Keep the choice in this URL.
        url.searchParams.set("lang", value);
    }
    location.replace(url);
}
