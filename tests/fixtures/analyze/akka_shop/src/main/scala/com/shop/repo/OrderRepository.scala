package com.shop.repo

import com.shop.model.{Order, OrderRequest}
import doobie._
import doobie.implicits._
import io.getquill._
import scala.concurrent.{ExecutionContext, Future}

class OrderRepository(xa: Transactor[IO], ctx: H2Context)(implicit ec: ExecutionContext) {

  def find(id: String): Future[Option[Order]] =
    sql"select id, total, status from orders where id = $id".query[Order].option.transact(xa)

  def all(): Future[List[Order]] =
    sql"select id, total, status from orders".query[Order].to[List].transact(xa)

  def create(request: OrderRequest): Future[Int] =
    sql"insert into orders (id, total, status) values (${request.id}, ${request.total}, 'new')"
      .update.run.transact(xa)

  def cancel(id: String): Future[Int] =
    sql"update orders set status = 'cancelled' where id = $id".update.run.transact(xa)

  def purge(id: String): Future[Long] =
    ctx.run(quote(query[Order].filter(_.id == lift(id)).delete))
}
