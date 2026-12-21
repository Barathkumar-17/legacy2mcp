package com.shop

import com.shop.routing.configureRouting
import com.shop.service.OrderService
import com.shop.service.PaymentService
import io.ktor.server.application.Application
import io.ktor.server.engine.embeddedServer
import io.ktor.server.netty.Netty

fun main() {
    embeddedServer(Netty, port = 8080) {
        module()
    }.start(wait = true)
}

fun Application.module() {
    val paymentService = PaymentService()
    val orderService = OrderService(paymentService)
    configureRouting(orderService)
}
