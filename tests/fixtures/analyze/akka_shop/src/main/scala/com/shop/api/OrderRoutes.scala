package com.shop.api

import akka.http.scaladsl.server.Directives._
import akka.http.scaladsl.server.Route
import akka.http.scaladsl.server.directives.Credentials
import com.shop.model.OrderRequest
import com.shop.repo.OrderRepository
import com.shop.service.Notifier
import java.util.UUID
import scala.concurrent.ExecutionContext

class OrderRoutes(repo: OrderRepository, notifier: Notifier)(implicit ec: ExecutionContext) {

  private def authenticator(credentials: Credentials): Option[String] =
    credentials match {
      case Credentials.Provided(token) if token == "s3cret" => Some("admin")
      case _                                                => None
    }

  private def tokenAuthenticator(token: String): Option[String] =
    if (token == "s3cret") Some("customer") else None

  val routes: Route =
    pathPrefix("orders") {
      concat(
        path(JavaUUID) { id =>
          get {
            complete(repo.find(id.toString))
          }
        },
        pathEnd {
          post {
            entity(as[OrderRequest]) { request =>
              complete(repo.create(request))
            }
          }
        },
        path(JavaUUID / "cancel") { id =>
          authenticateOAuth2("shop", tokenAuthenticator) { _ =>
            delete {
              complete(repo.cancel(id.toString))
            }
          }
        }
      )
    } ~
    path("admin" / "orders") {
      authenticateBasic("shop", authenticator) { _ =>
        get {
          complete(repo.all())
        }
      }
    } ~
    path("notifications" / Segment) { channel =>
      post {
        entity(as[OrderRequest]) { request =>
          complete(notifier.notify(channel, request))
        }
      }
    }
}
