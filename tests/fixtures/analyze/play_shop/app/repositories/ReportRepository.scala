package repositories

import anorm._
import javax.inject._
import play.api.db.Database

@Singleton
class ReportRepository @Inject()(db: Database) {

  def totals(): List[(String, BigDecimal)] =
    db.withConnection { implicit connection =>
      SQL"select status, sum(total) from orders group by status".as(
        SqlParser.str("status") ~ SqlParser.bigDecimal("sum") map { case s ~ t => (s, t) } *
      )
    }

  def archive(orderId: Long): Unit =
    db.withConnection { implicit connection =>
      SQL("insert into archived_orders(id, total) select id, total from orders where id = {id}")
        .on("id" -> orderId)
        .executeInsert()
    }
}
