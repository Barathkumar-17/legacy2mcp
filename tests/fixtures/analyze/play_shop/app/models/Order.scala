package models

import play.api.libs.json._
import slick.jdbc.PostgresProfile.api._

case class Order(id: Long, customerId: Long, total: BigDecimal, status: String)

object Order {
  implicit val format: OFormat[Order] = Json.format[Order]
}

class Orders(tag: Tag) extends Table[Order](tag, "orders") {
  def id = column[Long]("id", O.PrimaryKey)
  def customerId = column[Long]("customer_id")
  def total = column[BigDecimal]("total")
  def status = column[String]("status")
  def * = (id, customerId, total, status) <> (Order.tupled, Order.unapply)
}
