// 大o狗分发版的内置窗口，只有一个平台页面。
// 抖音不接受在程序打开的 Chrome 里扫码，在这种软件自带的窗口里能登录。登录状态只存在这个账号自己的文件夹里。
// 由 app/shellwin.py 启动和控制；主程序放一个「关闭」文件，或主程序自己没了，就跟着关。
const {app, BrowserWindow, Menu, dialog, session, shell} = require("electron");
const fs = require("fs");
const path = require("path");
const {Worker} = require("worker_threads");

const PROFILE = process.env.DAGOU_PROFILE;
if (!PROFILE) app.exit(2);
const proxy = JSON.parse(process.env.DAGOU_PROXY || "null");
const mode = process.env.DAGOU_MODE || ""; // hidden（测试用）/ min / 空

app.setName("dagou-publisher");
fs.mkdirSync(PROFILE, {recursive: true});
app.setPath("userData", PROFILE);
app.setAppUserModelId("dagou.publisher.window");
// 供本机的填写程序连接，端口随机，只监听 127.0.0.1。平台能看到这是由程序控制的浏览器，这里不隐藏
app.commandLine.appendSwitch("remote-debugging-port", "0");
app.commandLine.appendSwitch("remote-debugging-address", "127.0.0.1");
// 窗口被别的窗口挡住时页面照常刷新（Playwright 开 Chrome 时也用这几个参数）
app.commandLine.appendSwitch("disable-backgrounding-occluded-windows");
app.commandLine.appendSwitch("disable-renderer-backgrounding");
app.commandLine.appendSwitch("disable-features", "CalculateNativeWinOcclusion");

let win, quitting = false;
const quit = () => { quitting = true; app.quit(); };

async function start() {
  Menu.setApplicationMenu(null);
  await session.defaultSession.setProxy(proxy ? {proxyRules: proxy.server} : {mode: "direct"}); // 国内平台，不走系统代理
  session.defaultSession.setPermissionRequestHandler((_, what, done) => done(["clipboard-sanitized-write", "fullscreen"].includes(what)));
  const dock = mode === "dock"; // 由主程序放进大o狗的主窗口里显示
  win = new BrowserWindow({...(dock ? {x: -32000, y: -32000, frame: false, skipTaskbar: true} : {}), width: 1360, height: 860, minWidth: mode === "dock" ? 0 : 900, minHeight: mode === "dock" ? 0 : 600, show: false, title: process.env.DAGOU_TITLE || "大o狗分发版",
    icon: process.env.DAGOU_ICON || undefined, backgroundColor: "#ffffff",
    webPreferences: {sandbox: true, contextIsolation: true, nodeIntegration: false, backgroundThrottling: false}});
  const wc = win.webContents;
  win.on("page-title-updated", e => e.preventDefault());
  wc.setWindowOpenHandler(({url}) => { // 平台弹出的新页面在同一个窗口里打开
    if (/^https:\/\//.test(url)) wc.loadURL(url).catch(() => {});
    return {action: "deny"};
  });
  wc.on("will-navigate", e => { if (!/^https?:/.test(e.url)) e.preventDefault(); });
  wc.on("will-prevent-unload", e => {
    if (quitting || dialog.showMessageBoxSync(win, {type: "question", message: "关掉或离开这个页面，已填的内容可能会丢，确定吗？", buttons: ["留下", "离开"], defaultId: 0, cancelId: 0, noLink: true}) === 1) e.preventDefault();
  });
  wc.on("context-menu", (_, p) => {
    if (p.isEditable || p.selectionText) Menu.buildFromTemplate([{label: "剪切", role: "cut", enabled: p.isEditable}, {label: "复制", role: "copy"}, {label: "粘贴", role: "paste", enabled: p.isEditable}]).popup();
  });
  wc.on("before-input-event", (e, k) => { if (k.type === "keyDown" && k.key === "F5") wc.reload(); });
  await wc.loadURL("about:blank");
  // 最小化或不显示的窗口每秒只刷新 1 次，点一下要等 2 秒。测试时用透明窗口，不挡用户
  if (mode === "hidden") { win.setOpacity(0); win.setSkipTaskbar(true); win.setIgnoreMouseEvents(true); win.showInactive(); }
  else if (dock) win.showInactive();
  else if (mode === "min") win.minimize();
  else { win.maximize(); win.show(); }
}

app.on("login", (e, _wc, _d, info, done) => { if (info.isProxy && proxy && proxy.username) { e.preventDefault(); done(proxy.username, proxy.password || ""); } });
app.on("window-all-closed", quit);
if (!app.requestSingleInstanceLock()) app.exit(3); // 这个账号的窗口已经开着
else {
  fs.rmSync(path.join(PROFILE, "DevToolsActivePort"), {force: true});
  app.on("second-instance", () => { if (win) { if (win.isMinimized()) win.restore(); win.focus(); } });
  const ask = path.join(PROFILE, "关闭"), parent = Number(process.env.DAGOU_PARENT);
  setInterval(() => {
    if (fs.existsSync(ask)) return quit();
    try { process.kill(parent, 0); } catch { quit(); }
  }, 300);
  // 弹「确定离开吗」时主线程是停住的，上面的定时器不会走（2026-12-24 真实遇到：软件关了，这个窗口还占着登录）。
  // 所以另开一个线程看着：该关的时候 5 秒还没关掉，就直接结束自己
  new Worker(`const {workerData: w} = require("worker_threads"), fs = require("fs"); let since = 0;
    setInterval(() => {
      let go = fs.existsSync(w.ask);
      if (!go) try { process.kill(w.parent, 0); } catch { go = true; }
      since = go ? since || Date.now() : 0;
      if (since && Date.now() - since > 5000) process.kill(w.me);
    }, 500);`, {eval: true, workerData: {ask, parent, me: process.pid}}).on("error", () => {});
  app.whenReady().then(start);
}
