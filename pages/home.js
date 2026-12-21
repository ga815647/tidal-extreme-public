'use strict';
const $ = selector => document.querySelector(selector);
const home = $('main'), setup = $('#setup'), cancel = $('#cancel');
const ip = $('#ip'), connect = $('#connect'), install = $('#install');
const scope = new URL('./', location.href);
const storageKey = 'extreme.host.v1:' + scope.pathname, pendingKey = 'extreme.pending.v2:' + scope.pathname;
const standalone = matchMedia('(display-mode: standalone)').matches || navigator.standalone === true;
const ios = /iPhone|iPad|iPod/.test(navigator.userAgent) ||
  (navigator.platform === 'MacIntel' && navigator.maxTouchPoints > 1);
const zh = /^zh/i.test(navigator.language);
const text = (chinese, english) => zh ? chinese : english;
const menu = ios ? text('在 Safari 開啟區網遙控頁，點「分享」→「加入主畫面」。',
  'Open the local remote in Safari. Tap Share → Add to Home Screen.') :
  text('請連上播放器所在的 Wi-Fi。在 Chrome 選單選「加到主畫面」→「安裝」。',
    'Join the player’s Wi-Fi. In Chrome, tap Add to Home screen → Install.');
const permission = text('手機若詢問是否允許存取區域網路，請選「允許」。',
  'Allow local network access if prompted.');
const unsaved = text('無法儲存位址。下次開啟時請重新輸入。',
  'Can’t save the address. Enter it again next time.');
let promptEvent, installed = standalone, active = null, pending = null;

if (!zh) {
  document.documentElement.lang = 'en';
  document.title = 'Extreme · Music remote';
  $('#intro').textContent = 'Install the mobile music remote';
  $('label').textContent = 'Player’s local address';
  ip.placeholder = 'Local IP or hostname.local';
  install.textContent = 'Install Extreme';
  cancel.textContent = 'Cancel';
  $('.local span').textContent = 'This phone saves the address and connects directly to your player.';
  $('#player').content.firstElementChild.title = 'Extreme music remote';
}

function address(value) {
  const m = /^(http:\/\/)?([a-z0-9.-]+)(?::([1-9]\d{0,4}))?(?:\/(?:ui_web\/next\/(?:index\.html)?)?)?$/i.exec(value.trim());
  if (!m) return '';
  const host = m[2].toLowerCase(), port = Number(m[3] || (m[1] ? 80 : 8081));
  if (port > 65535) return '';
  if (!/^[a-z0-9](?:[a-z0-9-]{0,61}[a-z0-9])?\.local$/.test(host)) {
    if (!/^(?:\d{1,3}\.){3}\d{1,3}$/.test(host)) return '';
    const a = host.split('.').map(Number);
    if (a.some(n => n > 255) || a.join('.') !== host) return '';
    if (!(a[0] === 10 || a[0] === 172 && a[1] >= 16 && a[1] <= 31 ||
          a[0] === 192 && a[1] === 168)) return '';
  }
  return host + ':' + port;
}
function stored(key) {
  try { return address(localStorage.getItem(key) || ''); } catch { return ''; }
}
function save(key,value) {
  try { localStorage.setItem(key,value); return true; } catch { return false; }
}
function installNotice(host,message) {
  if (host && !stored(storageKey) && stored(pendingKey) !== host && !save(pendingKey,host)) {
    return report(unsaved,true);
  }
  report(message);
}
function report(message, error = false) {
  $('#notice').textContent = message;
  $('#notice').classList.toggle('error', error);
}
function buttons() {
  const ready = Boolean(promptEvent) && !installed && !active && !pending;
  install.hidden = !ready;
  ip.disabled = Boolean(pending);
  connect.disabled = Boolean(pending && !pending.once);
  cancel.hidden = !active && !pending;
  connect.classList.toggle('secondary', ready);
  connect.textContent = ios ? text('開啟區網遙控頁','Open local remote') :
    pending?.once ? text('僅本次連線','Connect just this once') :
    pending ? text('正在連線…','Connecting…') : active ? text('連線並儲存','Connect and save') :
    ready ? text('先試連線','Try connecting first') : text('連線到播放器','Connect to player');
}
function current() {
  const value = address(ip.value);
  ip.setAttribute('aria-invalid', String(!value));
  if (!value) {
    report(text('請填區網 IPv4 或 .local 主機名稱，預設連接埠為 8081。',
      'Enter a private IPv4 address or .local name. The default port is 8081.'), true);
    ip.focus();
  } else ip.value = value;
  return value;
}
function resetPending() {
  if (!pending) return;
  clearTimeout(pending.timer);
  pending.frame.remove();
  pending = null;
}
function edit() {
  if (active) {
    active.frame.hidden = true;
    ip.value = active.host;
  }
  home.hidden = false;
  $('#intro').textContent = text('更換播放器','Change player');
  report(text('連線成功後才會更新位址。取消可返回原播放器。',
    'The address changes once connected. Cancel to return to your player.'));
  buttons();
}
function show() {
  if (!history.state?.player) history.pushState({ player:true }, '', scope);
  home.hidden = true;
  active.frame.hidden = false;
  active.frame.focus();
}
function openPlayer(host) {
  if (pending) return;
  if (active?.host === host) return show();
  const origin = new URL('http://' + host).origin;
  const frame = $('#player').content.firstElementChild.cloneNode();
  const next = {frame,host,origin};
  pending = next;
  report(permission);
  buttons();
  const fail = () => {
    if (pending !== next) return;
    resetPending();
    buttons();
    report(text('連不上 Extreme。請檢查 Wi-Fi、位址和區域網路權限，再試一次。',
      'Can’t connect. Check Wi-Fi, the address and local network access, then try again.'), true);
  };
  next.timer = setTimeout(fail, 20000);
  // A single small request gives the browser a chance to ask for LAN access.
  const probe = new Image();
  probe.referrerPolicy = 'no-referrer';
  probe.onload = () => {
    if (pending !== next) return;
    if (probe.naturalWidth !== 64 || probe.naturalHeight !== 64) return fail();
    frame.src = origin + '/ui_web/next/index.html';
    document.body.append(frame);
  };
  probe.onerror = fail;
  probe.src = origin + '/ui_web/next/extreme-64.png?open=' + Date.now();
}
function from(event, session) {
  return session && session.frame.isConnected && event.source === session.frame.contentWindow &&
    event.origin === session.origin;
}
function usePending() {
  active?.frame.remove();
  active = pending;
  pending = null;
  buttons();
  show();
  active.frame.contentWindow.postMessage('extreme:launcher', active.origin);
}
window.addEventListener('message', event => {
  if (event.data === 'extreme:ready') {
    if (from(event,pending) && !pending.once) {
      clearTimeout(pending.timer);
      const previous = stored(storageKey);
      if (previous !== pending.host && !save(storageKey,pending.host)) {
        if (active || previous) {
          resetPending();
          if (!active) ip.value = previous;
          report(text('無法儲存新位址，已保留原播放器。','Can’t save this address. Your previous player is unchanged.'),true);
        } else {
          pending.once = true;
          report(unsaved,true);
        }
        return buttons();
      }
      try { localStorage.removeItem(pendingKey); } catch {}
      return usePending();
    }
    if (from(event,active)) event.source.postMessage('extreme:launcher', active.origin);
  } else if (event.data === 'extreme:change-player' && from(event,active) && home.hidden) {
    edit();
  }
});
cancel.addEventListener('click', () => {
  resetPending();
  if (active) show();
  else { buttons(); report(text('已取消連線，可重新嘗試。','Connection canceled. You can try again.')); }
});
setup.addEventListener('submit', event => {
  event.preventDefault();
  if (pending?.once) return usePending();
  const host = current();
  if (!host) return;
  if (ios) location.assign('http://' + host + '/ui_web/next/index.html');
  else openPlayer(host);
});
window.addEventListener('popstate', () => {
  resetPending();
  if (active) edit();
  else buttons();
});
window.addEventListener('beforeinstallprompt', event => {
  if (ios) return;
  event.preventDefault();
  promptEvent = event;
  buttons();
  if (!active && !pending && !$('#notice').classList.contains('error')) {
    report(text('安裝後，請從主畫面開啟 Extreme。','After installation, open Extreme from your Home screen.'));
  }
});
install.addEventListener('click', async () => {
  const host = current();
  if (!host || !promptEvent || pending) return;
  const event = promptEvent;
  promptEvent = null;
  buttons();
  try {
    await event.prompt();
    const result = await event.userChoice;
    if (result.outcome === 'accepted') {
      if (!installed) installNotice(host,text('正在安裝，請稍候再查看主畫面。','Installing. Look for Extreme on your Home screen.'));
    } else report(text('已取消安裝。','Installation canceled. ') + menu);
  } catch { report(text('無法開啟安裝提示。','Install prompt blocked. ') + menu, true); }
});
addEventListener('appinstalled', () => {
  installed = true;
  buttons();
  installNotice(address(ip.value),text('請從主畫面開啟 Extreme。','Open Extreme from your Home screen. ') + permission);
});

async function prepareOffline() {
  const script = new URL('sw.js',scope).href;
  let workers;
  function warn() {
    if (ios || workers?.controller?.scriptURL === script) return;
    $('#offline').textContent = text('此頁重開時仍需連網。','Internet required to reopen this page.');
  }
  try {
    workers = navigator.serviceWorker;
    const registration = await workers.register('./sw.js');
    if (registration.active?.scriptURL === script) return;
    const worker = registration.installing || registration.waiting;
    if (!worker) return warn();
    function check() {
      if (worker.state === 'redundant' && registration.active?.scriptURL !== script) warn();
      if (worker.state === 'redundant' || worker.state === 'activated') worker.removeEventListener('statechange',check);
    }
    worker.addEventListener('statechange',check);
    check();
  } catch { warn(); }
}

for (const side of document.querySelectorAll('.sound span')) {
  [4,10,7,15,23,12,9,28,45,22,10,25,62,36,16,24,49,29,10].forEach((height, i) => {
    const bar = document.createElement('i');
    bar.style.height = height + 'px';
    bar.style.opacity = (i + 1) / 20;
    side.append(bar);
  });
}
const linked = address(location.hash.slice(1));
if (location.hash) history.replaceState(null, '', scope);
const saved = stored(storageKey), suggested = stored(pendingKey);
ip.value = linked || saved || suggested;
prepareOffline();
buttons();
if (standalone && !ios) {
  $('#intro').textContent = text('連接你的音樂播放器','Connect to your music player');
  report(permission);
  if (!linked && ip.value) openPlayer(ip.value);
} else report(menu);
