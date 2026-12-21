package repositories

import javax.inject._
import models.{Order, Orders}
import slick.jdbc.PostgresProfile.api._
import scala.concurrent.{ExecutionContext, Future}

@Singleton
class OrderRepository @Inject()(db: Database)(implicit ec: ExecutionContext) {

  private val orders = TableQuery[Orders]

  def find(id: Long): Future[Option[Order]] =
    db.run(orders.filter(_.id === id).result.headOption)

  def all(): Future[Seq[Order]] =
    db.run(orders.sortBy(_.id).result)

  def insert(order: Order): Future[Int] =
    db.run(orders += order)

  def markShipped(id: Long): Future[Int] =
    db.run(orders.filter(_.id === id).map(_.status).update("shipped"))

  def delete(id: Long): Future[Int] =
    db.run(orders.filter(_.id === id).delete)
}
