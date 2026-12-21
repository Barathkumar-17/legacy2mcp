package controllers

import play.api.mvc._

/** Stands in for Silhouette's SecuredAction: an action builder that rejects
  * a request without a signed-in user. */
trait SecuredAction {
  def async(block: Request[AnyContent] => scala.concurrent.Future[Result]): Action[AnyContent]
}
