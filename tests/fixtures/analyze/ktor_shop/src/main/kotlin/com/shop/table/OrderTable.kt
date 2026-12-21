package com.shop.table

import org.jetbrains.exposed.sql.Table

object OrderTable : Table("orders") {
    val id = integer("id").autoIncrement()
    val status = varchar("status", 32)
    val idempotencyKey = varchar("idempotency_key", 64).nullable()
    val session = varchar("session", 64).nullable()
}

object UserTable : Table("users") {
    val id = integer("id").autoIncrement()
    val email = varchar("email", 255)
}
