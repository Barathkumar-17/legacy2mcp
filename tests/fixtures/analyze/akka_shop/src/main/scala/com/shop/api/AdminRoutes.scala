package com.shop.api

import com.shop.repo.OrderRepository
import com.shop.service.Notifier
import org.apache.pekko.http.scaladsl.server.Directives._
import org.apache.pekko.http.scaladsl.server.Route
import scala.concurrent.ExecutionContext

class AdminRoutes(repo: OrderRepository, notifier: Notifier)(implicit ec: ExecutionContext) {

  val routes: Route =
    pathPrefix("admin") {
      concat(
        path("orders" / Segment) { id =>
          delete {
            complete(repo.purge(id))
          }
        },
        path("digest") {
          post {
            parameter("email") { email =>
              complete(notifier.digest(email))
            }
          }
        }
      )
    }
}
