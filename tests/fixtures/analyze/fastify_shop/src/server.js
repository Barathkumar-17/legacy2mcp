const Fastify = require("fastify");
const orders = require("./routes/orders");

const app = Fastify({ logger: true });

app.register(orders, { prefix: "/api" });

app.get("/health", async () => ({ ok: true }));

module.exports = app;
