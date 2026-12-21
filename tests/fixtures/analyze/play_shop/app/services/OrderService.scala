package services

import com.stripe.model.Refund
import javax.inject._
import models.Order
import play.api.libs.mailer.{Email, MailerClient}
import play.api.libs.ws.WSClient
import repositories.OrderRepository
import scala.concurrent.{ExecutionContext, Future}

@Singleton
class OrderService @Inject()(
    orders: OrderRepository,
    mailer: MailerClient,
    ws: WSClient
)(implicit ec: ExecutionContext) {

  def place(order: Order): Future[Order] =
    orders.insert(order).map(_ => order)

  def refund(id: Long): Future[Unit] = {
    val params = new java.util.HashMap[String, Object]()
    params.put("charge", id.toString)
    Refund.create(params)
    mailer.send(Email("refund", "shop@example.com", Seq("customer@example.com"), body = "refunded"))
    ws.url("https://hooks.example.com/refunds").post("{}")
    Future.successful(())
  }
}
