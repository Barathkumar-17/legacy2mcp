package com.shop.routing

import com.shop.model.CreateOrderRequest
import com.shop.model.PaymentRequest
import com.shop.service.OrderService
import com.shop.table.UserTable
import io.ktor.http.HttpMethod
import io.ktor.http.HttpStatusCode
import io.ktor.server.application.Application
import io.ktor.server.application.call
import io.ktor.server.auth.authenticate
import io.ktor.server.request.receive
import io.ktor.server.request.receiveParameters
import io.ktor.server.response.respondText
import io.ktor.server.routing.Route
import io.ktor.server.routing.delete
import io.ktor.server.routing.get
import io.ktor.server.routing.openapi.describe
import io.ktor.server.routing.post
import io.ktor.server.routing.put
import io.ktor.server.routing.query
import io.ktor.server.routing.route
import io.ktor.server.routing.routing
import io.ktor.util.ExperimentalKtorApi
import org.jetbrains.exposed.sql.selectAll

// A path read from a constant is opaque to static analysis: the analyzer reports it as a dynamic path.
const val LEGACY_ORDERS = "/orders/legacy"

@OptIn(ExperimentalKtorApi::class)
fun Application.configureRouting(orderService: OrderService) {
    routing {
        get("/orders") {
            val status = call.request.queryParameters["status"]
            val orders = if (status == null) {
                orderService.list()
            } else {
                orderService.list().filter { it.status == status }
            }
            call.respondText(orders.toString())
        }.describe {
            parameters {
                query("q") {
                    description = "filter by status"
                }
            }
        }
        authenticate {
            post("/orders") {
                val request = call.receive<CreateOrderRequest>()
                val idempotencyKey = call.request.headers["X-Idempotency-Key"]
                val session = call.request.cookies["session"]
                val id = orderService.create(request, idempotencyKey, session)
                call.respondText(id.toString(), HttpStatusCode.Created)
            }
            post("/orders/{id}/pay") {
                val id = call.parameters["id"]
                val request = call.receive<PaymentRequest>()
                val receipt = orderService.pay(id!!.toInt(), request)
                call.respondText(receipt)
            }
        }
        delete("/orders/{id}") {
            val id = call.parameters["id"]
            val removed = orderService.cancel(id!!.toInt())
            call.respondText(removed.toString())
        }
        put("/orders/{id}") {
            val id = call.parameters["id"]
            val form = call.receiveParameters()
            val updated = orderService.update(id!!.toInt(), form["status"])
            call.respondText(updated.toString())
        }
        route("/admin") {
            adminRoutes()
        }
        route("/health") {
            get {
                call.respondText("ok")
            }
        }
        route("/ping", HttpMethod.Get) {
            handle {
                call.respondText("pong")
            }
        }
        get(LEGACY_ORDERS) {
            call.respondText("legacy orders")
        }
        route("/status/{code}") {
            for (method in listOf(HttpMethod.Get, HttpMethod.Head)) {
                method(method) {
                    handle {
                        val code = call.parameters["code"]
                        call.respondText("status $code")
                    }
                }
            }
        }
        query("/search") {
            val term = call.request.queryParameters["q"]
            call.respondText(term ?: "")
        }
    }
}

fun Route.adminRoutes() {
    get("/users") {
        val users = UserTable.selectAll().count()
        call.respondText(users.toString())
    }
}
