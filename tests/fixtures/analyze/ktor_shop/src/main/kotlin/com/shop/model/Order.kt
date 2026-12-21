package com.shop.model

data class Order(val id: Int, val status: String)

data class CreateOrderRequest(val quantity: Int, val currency: String)

data class PaymentRequest(val amount: Int, val currency: String)

data class ChargeRequest(val orderId: Int, val amount: Int, val currency: String)
