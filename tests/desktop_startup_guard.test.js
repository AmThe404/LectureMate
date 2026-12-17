const test = require("node:test");
const assert = require("node:assert");
const net = require("net");

const { assertPortAvailable } = require("../desktop/startup_guard");

function listen(port = 0) {
  return new Promise((resolve, reject) => {
    const server = net.createServer();
    server.once("error", reject);
    server.listen(port, "127.0.0.1", () => resolve(server));
  });
}

test("an occupied port is rejected with an actionable message", async () => {
  const server = await listen();
  try {
    const { port } = server.address();
    await assert.rejects(assertPortAvailable(port), /端口 \d+ 已被占用/);
  } finally {
    await new Promise((resolve) => server.close(resolve));
  }
});

test("a free port resolves so the desktop can start its own backend", async () => {
  const server = await listen();
  const { port } = server.address();
  await new Promise((resolve) => server.close(resolve));

  await assert.doesNotReject(assertPortAvailable(port));
});
