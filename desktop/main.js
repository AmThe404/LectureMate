const { app, BrowserWindow, dialog } = require("electron");
const fs = require("fs");
const path = require("path");
const { spawn, spawnSync } = require("child_process");
const { createLookWindow, LOOK_ORIGIN } = require("./look_window");
const { assertPortAvailable } = require("./startup_guard");
const { waitForBackend: waitForBackendProbe } = require("./backend_probe");

const PORT = Number(process.env.APP_PORT || 5123);
const HEALTH_URL = `http://127.0.0.1:${PORT}/api/health`;
const APP_URL = `http://127.0.0.1:${PORT}`;
// 桌面进程的可写工作目录。默认是 Electron 的 userData 目录，也可用
// --user-data-dir 覆盖；后端数据目录仍由 utils/config.py 决定，避免把
// Chromium 缓存和业务数据混在一起，也避免安装目录只读导致启动失败。
const APP_DATA_DIR = app.getPath("userData");
const BACKEND_LOG_FILE = path.join(APP_DATA_DIR, "logs", "backend.log");
const MAX_BACKEND_LOG_BYTES = 2 * 1024 * 1024;

let mainWindow = null;
let lookWindow = null;
let backendProcess = null;
let backendLogStream = null;
let backendExit = null;
let stoppingBackend = false;


function resourcePath(...segments) {
  if (app.isPackaged) {
    return path.join(process.resourcesPath, ...segments);
  }
  return path.join(__dirname, "..", ...segments);
}

function backendPath() {
  return resourcePath("build", "backend", "backend.exe");
}

function packagedBackendPath() {
  return path.join(process.resourcesPath, "backend", "backend.exe");
}

function resolveBackendPath() {
  return app.isPackaged ? packagedBackendPath() : backendPath();
}

function resolveFfmpegPath() {
  return app.isPackaged
    ? path.join(process.resourcesPath, "ffmpeg", "ffmpeg.exe")
    : resourcePath("runtime", "ffmpeg", "ffmpeg.exe");
}

function waitForBackend() {
  return waitForBackendProbe({
    healthUrl: HEALTH_URL,
    expectedPid: backendProcess ? backendProcess.pid : null,
    logFile: BACKEND_LOG_FILE,
    port: PORT,
    isBackendExited: () => backendExit,
  });
}

function openBackendLog() {
  try {
    fs.mkdirSync(path.dirname(BACKEND_LOG_FILE), { recursive: true });
    if (fs.existsSync(BACKEND_LOG_FILE) && fs.statSync(BACKEND_LOG_FILE).size > MAX_BACKEND_LOG_BYTES) {
      fs.truncateSync(BACKEND_LOG_FILE, 0);
    }
    backendLogStream = fs.createWriteStream(BACKEND_LOG_FILE, { flags: "a" });
    backendLogStream.on("error", () => {
      backendLogStream = null;
    });
  } catch {
    backendLogStream = null;
  }
}

function recordStartupFailure(reason) {
  try {
    fs.mkdirSync(path.dirname(BACKEND_LOG_FILE), { recursive: true });
    fs.appendFileSync(BACKEND_LOG_FILE, `[${new Date().toISOString()}] 启动失败：${reason}\n`, "utf8");
  } catch {
    /* 日志不可写时只依赖错误对话框 */
  }
}

async function startBackend() {
  const exePath = resolveBackendPath();
  if (!fs.existsSync(exePath)) {
    throw new Error(`未找到后端程序：${exePath}`);
  }

  // 端口被占用时立即失败，不能把已有后端的健康响应当成本次启动成功。
  await assertPortAvailable(PORT);

  const ffmpegPath = resolveFfmpegPath();
  const env = {
    ...process.env,
    APP_PORT: String(PORT),
  };
  if (fs.existsSync(ffmpegPath)) {
    env.FFMPEG_BINARY = ffmpegPath;
  }

  openBackendLog();
  backendExit = null;
  stoppingBackend = false;
  const child = spawn(exePath, [], {
    cwd: APP_DATA_DIR,
    env,
    windowsHide: true,
    stdio: ["ignore", backendLogStream ? "pipe" : "ignore", backendLogStream ? "pipe" : "ignore"],
  });
  backendProcess = child;

  if (backendLogStream) {
    child.stdout.pipe(backendLogStream, { end: false });
    child.stderr.pipe(backendLogStream, { end: false });
  }

  child.on("error", (error) => {
    backendExit = { code: null, signal: null, message: error.message };
  });
  child.on("exit", (code, signal) => {
    if (backendProcess === child) backendProcess = null;
    if (stoppingBackend) return;
    backendExit = { code, signal };
    // 窗口已打开说明启动阶段成功；此后退出属于运行期故障，需要明确告知用户。
    if (mainWindow && !mainWindow.isDestroyed()) {
      dialog.showErrorBox("后端服务已退出", `后端服务意外退出（退出码 ${code ?? "未知"}），请重新启动应用。\n\n后端日志：${BACKEND_LOG_FILE}`);
      app.quit();
    }
  });
}


function createWindow() {
  mainWindow = new BrowserWindow({
    width: 1200,
    height: 800,
    minWidth: 1000,
    minHeight: 650,
    title: "LectureMate",
    webPreferences: {
      preload: path.join(__dirname, "preload.js"),
      nodeIntegration: false,
      contextIsolation: true,
    },
  });

  mainWindow.webContents.setWindowOpenHandler(({ url }) => {
    if (url.startsWith(`${LOOK_ORIGIN}/`)) {
      setImmediate(() => {
        if (lookWindow && !lookWindow.isDestroyed()) {
          lookWindow.loadURL(url).catch(() => {});
          lookWindow.focus();
        } else {
          lookWindow = createLookWindow(url);
        }
      });
      return { action: "deny" };
    }
    return { action: "allow" };
  });
  mainWindow.loadURL(APP_URL);
  mainWindow.on("closed", () => {
    mainWindow = null;
    if (lookWindow && !lookWindow.isDestroyed()) lookWindow.close();
  });
}

function stopBackend() {
  stoppingBackend = true;
  const child = backendProcess;
  backendProcess = null;
  if (child && child.pid) {
    if (process.platform === "win32") {
      // backend.exe 会派生 FFmpeg 等子进程；只结束父进程会留下后台进程。
      const result = spawnSync("taskkill", ["/PID", String(child.pid), "/T", "/F"], {
        windowsHide: true,
        stdio: "ignore",
        timeout: 5000,
      });
      if (result.error || result.status !== 0) {
        try {
          child.kill();
        } catch {
          /* 进程可能已退出 */
        }
      }
    } else {
      try {
        child.kill();
      } catch {
        /* 进程可能已退出 */
      }
    }
  }
  if (backendLogStream) {
    if (child) {
      if (child.stdout) child.stdout.unpipe(backendLogStream);
      if (child.stderr) child.stderr.unpipe(backendLogStream);
    }
    try {
      backendLogStream.end();
    } catch {
      /* 忽略关闭日志失败 */
    }
    backendLogStream = null;
  }
}

const hasSingleInstanceLock = app.requestSingleInstanceLock();

if (!hasSingleInstanceLock) {
  // 已有实例持有后端与数据目录，第二个窗口只应唤醒已有实例。
  app.quit();
} else {
  app.on("second-instance", () => {
    if (!mainWindow || mainWindow.isDestroyed()) return;
    if (mainWindow.isMinimized()) mainWindow.restore();
    mainWindow.show();
    mainWindow.focus();
  });

  app.whenReady().then(async () => {
    try {
      await startBackend();
      await waitForBackend();
      createWindow();
    } catch (error) {
      const reason = error.message || "桌面程序启动失败";
      recordStartupFailure(reason);
      dialog.showErrorBox("启动失败", `${reason}\n\n后端日志：${BACKEND_LOG_FILE}`);
      app.quit();
    }
  });

  app.on("before-quit", stopBackend);

  app.on("window-all-closed", () => {
    app.quit();
  });
}
