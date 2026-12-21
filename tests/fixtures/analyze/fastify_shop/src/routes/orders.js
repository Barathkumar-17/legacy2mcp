const db = require("../db");

module.exports = async function orders(fastify) {
  fastify.get("/orders/:id", async (request, reply) => {
    return db.findOrder(request.params.id);
  });

  fastify.post("/orders", async (request, reply) => {
    return db.createOrder(request.body);
  });
};
