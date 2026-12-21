package com.shop.service

import com.shop.model.ChargeRequest
import com.shop.model.PaymentRequest
import io.ktor.client.HttpClient
import io.ktor.client.engine.cio.CIO
import io.ktor.client.request.post
import io.ktor.client.request.setBody
import io.ktor.http.ContentType
import io.ktor.http.contentType

class PaymentService {
    private val client = HttpClient(CIO)

    suspend fun charge(orderId: Int, request: PaymentRequest): String {
        val response = client.post("https://payments.example.com/charge") {
            contentType(ContentType.Application.Json)
            setBody(ChargeRequest(orderId, request.amount, request.currency))
        }
        return response.status.value.toString()
    }
}
