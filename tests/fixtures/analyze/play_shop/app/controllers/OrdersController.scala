package controllers

import javax.inject._
import play.api.libs.json.Json
import play.api.mvc._
import models.Order
import repositories.OrderRepository
import services.OrderService
import scala.concurrent.ExecutionContext

@Singleton
class OrdersController @Inject()(
    cc: ControllerComponents,
    orders: OrderRepository,
    service: OrderService
)(implicit ec: ExecutionContext) extends AbstractController(cc) {

  def show(id: Long) = Action { implicit request =>
    orders.find(id) match {
      case Some(order) => Ok(Json.toJson(order))
      case None        => NotFound
    }
  }

  def create = Action.async(parse.json) { implicit request =>
    val order = request.body.as[Order]
    service.place(order).map(created => Created(Json.toJson(created)))
  }

  def refund(id: Long) = SecuredAction.async { implicit request =>
    service.refund(id).map(_ => NoContent)
  }
}
