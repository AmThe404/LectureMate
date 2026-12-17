const net = require("net");

// 启动前确认端口空闲，避免把已有 LectureMate 或其他服务误当成本次后端。
// 使用连接探测而不是绑定端口：Windows 上两个监听方都可能绑定成功。
function assertPortAvailable(port, host = "127.0.0.1", timeoutMs = 800) {
  return new Promise((resolve, reject) => {
    const socket = net.connect({ port, host });
    const done = (error) => {
      socket.destroy();
      if (error) reject(error);
      else resolve();
    };
    socket.setTimeout(timeoutMs);
    socket.once("connect", () => done(new Error(
      `端口 ${port} 已被占用，可能已有 LectureMate 或其他程序在运行。请关闭占用该端口的程序后重试。`
    )));
    socket.once("timeout", () => done());
    socket.once("error", (error) => {
      if (error.code === "ECONNREFUSED") {
        done();
        return;
      }
      done(new Error(`无法检查端口 ${port}：${error.message}`));
    });
  });
}

module.exports = { assertPortAvailable };
