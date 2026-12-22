const pool = require("./pool");

async function findOrder(id) {
  return pool.query("SELECT * FROM orders WHERE id = $1", [id]);
}

async function createOrder(order) {
  return pool.query("INSERT INTO orders (id, total) VALUES ($1, $2)", [order.id, order.total]);
}

module.exports = { findOrder, createOrder };
