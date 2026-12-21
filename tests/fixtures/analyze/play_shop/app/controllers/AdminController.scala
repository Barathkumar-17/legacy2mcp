package controllers

import javax.inject._
import play.api.libs.json.Json
import play.api.mvc._
import repositories.OrderRepository
import repositories.ReportRepository
import scala.concurrent.ExecutionContext

@Singleton
class AdminController @Inject()(
    cc: ControllerComponents,
    orders: OrderRepository,
    reports: ReportRepository
)(implicit ec: ExecutionContext) extends AbstractController(cc) {

  def list = Action { implicit request =>
    Ok(Json.toJson(orders.all()))
  }

  def destroy(id: Long) = Action { implicit request =>
    reports.archive(id)
    orders.delete(id)
    NoContent
  }

  def totals = Action { implicit request =>
    Ok(Json.toJson(reports.totals()))
  }
}
