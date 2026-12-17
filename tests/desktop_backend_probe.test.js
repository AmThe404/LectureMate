const test = require("node:test");
const assert = require("node:assert");
const http = require("http");

const { waitForBackend } = require("../desktop/backend_probe");

function startServer(handler) {
  return new Promise((resolve) => {
    const requests = { count: 0 };
    const server = http.createServer((req, res) => {
      requests.count += 1;
      handler(req, res, requests.count);
    });
    server.listen(0, "127.0.0.1", () => resolve({ server, requests, port: server.address().port }));
  });
}

function closeServer(server) {
  server.closeAllConnections?.();
  return new Promise((resolve) => server.close(resolve));
}

function health(pid) {
  return (_req, res) => {
    res.writeHead(200, { "content-type": "application/json" });
    res.end(JSON.stringify({ success: true, data: { status: "ok", pid } }));
  };
}

function probe(port, overrides = {}) {
  return waitForBackend({
    healthUrl: `http://127.0.0.1:${port}/api/health`,
    logFile: "backend.log",
    port,
    intervalMs: 10,
    ...overrides,
  });
}

test("resolves once the spawned backend reports its own pid", async () => {
  const { server, requests, port } = await startServer(health(4242));
  try {
    await probe(port, { expectedPid: 4242 });
    assert.equal(requests.count, 1);
  } finally {
    await closeServer(server);
  }
});

test("rejects when the health response belongs to another backend", async () => {
  const { server, port } = await startServer(health(1));
  try {
    await assert.rejects(probe(port, { expectedPid: 2 }), /已有其他后端在运行/);
  } finally {
    await closeServer(server);
  }
});

test("retries through a not-ready backend and then resolves", async () => {
  const { server, requests, port } = await startServer((req, res, count) => {
    if (count === 1) {
      res.writeHead(503);
      res.end("starting");
      return;
    }
    health(4242)(req, res);
  });
  try {
    await probe(port, { expectedPid: 4242 });
    assert.equal(requests.count, 2);
  } finally {
    await closeServer(server);
  }
});

test("rejects immediately when the backend process already exited", async () => {
  await assert.rejects(
    probe(9, { expectedPid: 1, isBackendExited: () => ({ code: 3 }) }),
    /后端服务已退出（退出码 3）/
  );
});

test("a hanging health response times out without runaway retries", async () => {
  const { server, requests, port } = await startServer(() => {
    /* 永不响应，模拟后端卡在启动阶段 */
  });
  try {
    await assert.rejects(
      probe(port, { expectedPid: 1, timeoutMs: 250, requestTimeoutMs: 40 }),
      /启动超时/
    );
    assert.ok(requests.count <= 30, `unexpected retries: ${requests.count}`);
  } finally {
    await closeServer(server);
  }
});
