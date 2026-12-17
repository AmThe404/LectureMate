const http = require("http");

// 轮询 /api/health 直到本次启动的后端就绪。
// 每次探测只允许完成一次：请求超时由 destroy 触发的 error 事件统一重试，
// 成功、失败或后端退出后停止所有待执行的检查。
function waitForBackend({
  healthUrl,
  expectedPid,
  logFile,
  port,
  timeoutMs = 20000,
  intervalMs = 500,
  requestTimeoutMs = 1000,
  isBackendExited = () => null,
}) {
  const startedAt = Date.now();
  let settled = false;
  let timer = null;
  let activeRequest = null;

  return new Promise((resolve, reject) => {
    const finish = (error) => {
      if (settled) return;
      settled = true;
      if (timer) {
        clearTimeout(timer);
        timer = null;
      }
      if (activeRequest) {
        activeRequest.destroy();
        activeRequest = null;
      }
      if (error) reject(error);
      else resolve();
    };

    const retry = () => {
      if (settled) return;
      const exit = isBackendExited();
      if (exit) {
        finish(new Error(`后端服务已退出（退出码 ${exit.code ?? "未知"}）。日志：${logFile}`));
        return;
      }
      if (Date.now() - startedAt > timeoutMs) {
        finish(new Error(`后端服务启动超时。日志：${logFile}`));
        return;
      }
      timer = setTimeout(check, intervalMs);
    };

    const check = () => {
      if (settled) return;
      const req = http.get(healthUrl, (res) => {
        let body = "";
        res.setEncoding("utf8");
        res.on("data", (chunk) => {
          body += chunk;
        });
        res.on("error", () => {
          activeRequest = null;
          retry();
        });
        res.on("end", () => {
          activeRequest = null;
          if (settled) return;
          if (res.statusCode !== 200) {
            retry();
            return;
          }
          let pid = null;
          try {
            pid = JSON.parse(body)?.data?.pid ?? null;
          } catch {
            pid = null;
          }
          if (expectedPid && pid !== expectedPid) {
            // 端口上的响应不是本次启动的后端，不能当作启动成功。
            finish(new Error(
              `端口 ${port} 上已有其他后端在运行（pid ${pid ?? "未知"}），请关闭后重试。日志：${logFile}`
            ));
            return;
          }
          finish();
        });
      });
      activeRequest = req;
      req.on("error", () => {
        activeRequest = null;
        retry();
      });
      req.setTimeout(requestTimeoutMs, () => {
        req.destroy();
      });
    };

    check();
  });
}

module.exports = { waitForBackend };
