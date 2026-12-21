package com.shop.service

import com.shop.model.CreateOrderRequest
import com.shop.model.Order
import com.shop.model.PaymentRequest
import com.shop.table.OrderTable
import org.jetbrains.exposed.sql.SqlExpressionBuilder.eq
import org.jetbrains.exposed.sql.deleteWhere
import org.jetbrains.exposed.sql.insert
import org.jetbrains.exposed.sql.selectAll
import org.jetbrains.exposed.sql.transactions.experimental.newSuspendedTransaction
import org.jetbrains.exposed.sql.transactions.transaction
import org.jetbrains.exposed.sql.update

class OrderService(private val payments: PaymentService) {

    fun list(): List<Order> = transaction {
        OrderTable.selectAll().map { row -> Order(row[OrderTable.id], row[OrderTable.status]) }
    }

    fun create(request: CreateOrderRequest, idempotencyKey: String?, session: String?): Int = transaction {
        OrderTable.insert {
            it[status] = "NEW"
            it[OrderTable.idempotencyKey] = idempotencyKey
            it[OrderTable.session] = session
        } get OrderTable.id
    }

    suspend fun pay(id: Int, request: PaymentRequest): String {
        val receipt = payments.charge(id, request)
        newSuspendedTransaction {
            OrderTable.update({ OrderTable.id eq id }) {
                it[status] = "PAID"
            }
        }
        return receipt
    }

    fun update(id: Int, status: String?): Int = transaction {
        OrderTable.update({ OrderTable.id eq id }) {
            it[OrderTable.status] = status ?: "NEW"
        }
    }

    fun cancel(id: Int): Int = transaction {
        OrderTable.deleteWhere { OrderTable.id eq id }
    }
}
