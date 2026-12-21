package com.shop.model

case class Order(id: String, total: BigDecimal, status: String)

case class OrderRequest(id: String, total: BigDecimal)
